# -*- coding: utf-8 -*-
"""QQ 扫码登录助手（手动触发，用完即关）

用途：当你【知道】bot 被风控掉线了，双击打开这个工具，
      它当场把 NapCat 的登录二维码抓出来放大显示，你扫码即可。扫完关掉就行。

它不是后台服务、不做定时轮询、不常驻。窗口关掉后什么都不运行。

打开后你会看到三种情况之一：
  ① 已登录    —— 不用扫码，直接把窗口关掉
  ② 等待扫码  —— 直接显示当前有效二维码（NapCat 约每 2 分钟自动换码，界面会跟着刷新）
  ③ 需要重启  —— QQ 未在登录流程中，点「重启 NapCat 并取新码」即可

安全：只操作 D:\\Developed\\NapCat 目录下的进程，绝不动你个人 QQ（D:\\QQ.exe）
"""
import os
import shutil
import socket
import subprocess
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import messagebox

from PIL import Image, ImageTk

# ---------- 常量 ----------

NAPCAT_DIR = Path(r"D:\Developed\NapCat\NapCat.52230.Shell")
QR_FILE = (NAPCAT_DIR / "versions" / "9.9.33-52230" / "resources" / "app"
           / "napcat" / "cache" / "qrcode.png")
QQ_ACCOUNT = ""  # 你的 bot QQ 号（NapCat 快速登录 / 扫码提示用）
BOT_PORT = 7999
CREATE_NO_WINDOW = 0x08000000

QR_VALID_SEC = 150        # 二维码有效期估算（NapCat 约 2 分钟换一次，留点余量）
UI_TICK_MS = 2000         # 仅为同步"剩余时间"和换码后的图片，不是后台监控

BG = "#12141c"
CARD = "#262c3c"
TEXT = "#e8ecf4"
DIM = "#969eb0"
OK = "#4ade80"
WARN = "#fbbf24"
BAD = "#f87171"


# ---------- 探测 ----------

def bot_connected() -> bool:
    """bot 的 7999 端口上是否有 Established 连接（= NapCat 已登录并连上）"""
    try:
        raw = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, timeout=15, creationflags=CREATE_NO_WINDOW,
        ).stdout or b""
    except Exception:
        return False
    out = raw.decode("utf-8", "replace")
    if "ESTABLISHED" not in out:
        out = raw.decode("gbk", "replace")
    needle = f":{BOT_PORT}"
    for line in out.splitlines():
        p = line.split()
        if len(p) < 4 or p[0].upper() != "TCP" or p[3].upper() != "ESTABLISHED":
            continue
        if p[1].endswith(needle) or p[2].endswith(needle):
            return True
    return False


def bot_listening() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", BOT_PORT), timeout=2):
            return True
    except OSError:
        return False


def qr_state() -> tuple[float, int] | None:
    """二维码 -> (距生成秒数, 字节数)；文件不存在返回 None"""
    if not QR_FILE.exists():
        return None
    try:
        st = QR_FILE.stat()
    except OSError:
        return None
    return (datetime.now().timestamp() - st.st_mtime), st.st_size


# ---------- 动作 ----------

def restart_napcat() -> str:
    """重启 NapCat：只结束 NapCat 目录下的进程，然后由计划任务重新拉起"""
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Stop-ScheduledTask -TaskName 'NapCatDaemon';"
        "Start-Sleep -Seconds 2;"
        "Get-CimInstance Win32_Process -Filter \"Name='QQ.exe' OR Name='NapCatWinBootMain.exe'\" |"
        "  Where-Object { $_.ExecutablePath -like '*NapCat*' } |"
        "  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue };"
        "Start-Sleep -Seconds 4;"
        "Start-ScheduledTask -TaskName 'NapCatDaemon'"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=120, creationflags=CREATE_NO_WINDOW,
        )
        return "已重启 NapCat" if r.returncode == 0 else f"返回码 {r.returncode}"
    except Exception as e:
        return f"失败：{e!r}"


def save_qr_to_desktop() -> Path | None:
    """把当前二维码复制到桌面，方便用手机扫（原图 + 4 倍放大图）"""
    if not QR_FILE.exists():
        return None
    for cand in (Path(os.path.expanduser("~")) / "Desktop",
                 Path(os.path.expanduser("~")) / "OneDrive" / "Desktop"):
        if cand.exists():
            desktop = cand
            break
    else:
        return None
    stamp = datetime.now().strftime("%H%M%S")
    dst = desktop / f"QQ扫码登录_{stamp}.png"
    try:
        shutil.copy2(QR_FILE, dst)
        try:
            im = Image.open(dst).convert("RGB")
            im.resize((im.width * 4, im.height * 4), Image.NEAREST).save(
                desktop / f"QQ扫码登录_{stamp}_放大.png"
            )
        except Exception:
            pass
        return dst
    except Exception:
        return None


# ---------- 界面 ----------

class QrLoginApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("QQ 扫码登录助手")
        self.root.configure(bg=BG)
        self.root.geometry("520x660")
        self.root.minsize(460, 580)

        self._photo = None
        self._shown_mtime = None
        self._busy = False

        self._build()
        self.tick()

    def _build(self):
        pad = {"padx": 16}

        tk.Label(self.root, text="QQ 扫码登录助手", bg=BG, fg=TEXT,
                 font=("Microsoft YaHei UI", 14, "bold")).pack(pady=(14, 2), **pad)

        self.lbl_status = tk.Label(self.root, text="检测中…", bg=BG, fg=TEXT,
                                   font=("Microsoft YaHei UI", 12, "bold"))
        self.lbl_status.pack(pady=(4, 2), **pad)

        self.lbl_sub = tk.Label(self.root, text="", bg=BG, fg=DIM,
                                font=("Microsoft YaHei UI", 9), justify="center")
        self.lbl_sub.pack(pady=(0, 8), **pad)

        # 二维码承载区
        self.qr_box = tk.Frame(self.root, bg=CARD, bd=0)
        self.qr_box.pack(padx=16, pady=6, fill="both", expand=True)

        self.lbl_qr = tk.Label(self.qr_box, bg=CARD, bd=0, text="",
                               fg=DIM, font=("Microsoft YaHei UI", 10))
        self.lbl_qr.pack(expand=True, padx=12, pady=12)

        self.lbl_timer = tk.Label(self.root, text="", bg=BG, fg=DIM,
                                  font=("Consolas", 10))
        self.lbl_timer.pack(pady=(2, 6))

        # 按钮
        btns = tk.Frame(self.root, bg=BG)
        btns.pack(pady=(2, 16), **pad)

        self.btn_save = self._btn(btns, "存到桌面", self.on_save, OK)
        self.btn_save.pack(side="left", padx=4)

        self.btn_restart = self._btn(btns, "重启 NapCat 并取新码", self.on_restart, WARN)
        self.btn_restart.pack(side="left", padx=4)

        self.btn_close = self._btn(btns, "关闭", self.root.destroy, DIM)
        self.btn_close.pack(side="left", padx=4)

    def _btn(self, parent, text, cmd, color):
        return tk.Button(
            parent, text=text, command=cmd,
            bg=CARD, fg=color, activebackground="#333a4d", activeforeground=color,
            relief="flat", bd=0, padx=12, pady=7, cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
        )

    # ---- 按钮动作 ----
    def on_save(self):
        p = save_qr_to_desktop()
        if p:
            messagebox.showinfo("已保存", f"二维码已存到桌面：\n{p.name}\n\n用手机 QQ 扫码即可。")
        else:
            messagebox.showwarning("没有二维码",
                                   "当前没有可用的二维码文件。\n"
                                   "如果 QQ 未在登录流程中，请先点「重启 NapCat 并取新码」。")

    def on_restart(self):
        if self._busy:
            return
        if not messagebox.askyesno(
            "确认",
            "将重启 NapCat 并生成新的登录二维码。\n\n"
            "只会结束 NapCat 目录下的 QQ 进程，\n"
            "不影响你在用的个人 QQ。\n\n继续？"
        ):
            return
        self._busy = True
        self.btn_restart.config(state="disabled", text="重启中…")
        self.lbl_status.config(text="正在重启 NapCat…", fg=WARN)
        self.lbl_sub.config(text="约需 15–30 秒，之后会自动显示新二维码")

        import threading

        def work():
            msg = restart_napcat()
            self.root.after(0, lambda: self._after_restart(msg))

        threading.Thread(target=work, daemon=True).start()

    def _after_restart(self, msg: str):
        self._busy = False
        self.btn_restart.config(state="normal", text="重启 NapCat 并取新码")
        self.lbl_sub.config(text=f"{msg}；等待二维码生成…")
        self._shown_mtime = None

    # ---- 刷新（只在窗口打开期间，用于跟随 NapCat 换码）----
    def tick(self):
        if not self._busy:
            self._refresh()
        self.root.after(UI_TICK_MS, self.tick)

    def _refresh(self):
        connected = bot_connected()
        qr = qr_state()

        if connected:
            self.lbl_status.config(text="✅ 已登录，无需扫码", fg=OK)
            self.lbl_sub.config(text="bot 已连上。扫完码的话可以直接关掉这个窗口了。")
            self._clear_qr("已登录")
            self.lbl_timer.config(text="")
            return

        if not bot_listening():
            self.lbl_status.config(text="❌ Bot 进程没在运行", fg=BAD)
            self.lbl_sub.config(text="请先确认 NympheaBot 计划任务在运行")
            self._clear_qr("Bot 未启动")
            self.lbl_timer.config(text="")
            return

        if not qr:
            self.lbl_status.config(text="⚠️ 需要重启 NapCat", fg=WARN)
            self.lbl_sub.config(text="当前没有二维码文件，点下方按钮生成")
            self._clear_qr("无二维码")
            self.lbl_timer.config(text="")
            return

        age, size = qr
        remaining = QR_VALID_SEC - age

        if remaining <= 0:
            # 过期但文件还在：QQ 很可能已经掉出登录流程
            self.lbl_status.config(text="⚠️ 二维码已过期，建议重启 NapCat", fg=WARN)
            self.lbl_sub.config(text=f"上次生成于 {int(age)} 秒前，可能已失效")
            self._show_qr()
            self.lbl_timer.config(text="已过期", fg=BAD)
            return

        self.lbl_status.config(text="📱 请扫码登录", fg=WARN)
        self.lbl_sub.config(
            text=f"手机 QQ 登录 {QQ_ACCOUNT} 后扫描，并在手机上点「确认登录」")
        self._show_qr()
        self.lbl_timer.config(text=f"二维码剩余约 {int(remaining)} 秒", fg=DIM)

    def _clear_qr(self, msg: str):
        self.lbl_qr.config(image="", text=msg)
        self._photo = None
        self._shown_mtime = None

    def _show_qr(self):
        try:
            mtime = QR_FILE.stat().st_mtime
        except OSError:
            return
        if mtime == self._shown_mtime:
            return      # 文件没变，不重复解码
        try:
            im = Image.open(QR_FILE).convert("RGB")
            target = 360
            scale = max(2, target // im.width)
            im = im.resize((im.width * scale, im.height * scale), Image.NEAREST)
            self._photo = ImageTk.PhotoImage(im)
            self.lbl_qr.config(image=self._photo, text="")
            self._shown_mtime = mtime
        except Exception:
            pass


def main():
    root = tk.Tk()
    QrLoginApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
