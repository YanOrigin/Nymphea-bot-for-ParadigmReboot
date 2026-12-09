# NapCat 守护启动器
# 作用：启动 NapCatWinBootMain.exe（自动登录指定 QQ 号，见下方 QQ_ACCOUNT）；进程退出后 15 秒重启
# 用法：python napcat_daemon.py   （由任务计划程序在开机时调用）
# 无窗口：CREATE_NO_WINDOW 防止子进程弹出控制台（守护本身由 pythonw 运行）
#
# 同时兼任「连接看门狗」：主循环每 60s 检查一次 NapCat 是否与 bot 建立连接，
# 连续 3 次异常就重启 NapCat（解决系统睡眠唤醒后 NapCat 僵死、永不重连的问题）。
# 之所以放在这里而不是独立任务：本机 UAC 未提权，无法注册新的计划任务；
# 而本守护本来就随 NapCatDaemon 任务开机自启，挂在这里同样能长期常驻。
import os
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

NAPCAT_DIR = Path(r"D:\Developed\NapCat\NapCat.52230.Shell")
EXE = NAPCAT_DIR / "NapCatWinBootMain.exe"
QQ_ACCOUNT = ""  # 你的 bot QQ 号（NapCat 快速登录 / 扫码提示用）
LOG = NAPCAT_DIR / "daemon.log"
CREATE_NO_WINDOW = 0x08000000

# ---- 看门狗参数 ----
BOT_PORT = 7999
CHECK_INTERVAL = 60      # 检查间隔（秒）
FAIL_THRESHOLD = 5       # 连续几次异常才动手（5 × 60s = 5 分钟，给足重连时间）
WAKE_GRACE = 180         # 检测到刚睡醒 / 刚重启时的额外宽限
SLEEP_DRIFT = 90         # 墙钟间隔超过 检查间隔+此值 → 认为经历了睡眠
MAX_AUTO_RESTARTS = 3    # 连续自动重启上限；超过则熔断，停止杀进程
GIVE_UP_COOLDOWN = 3600  # 熔断冷却（秒）；期间只观察不干预

# ⚠️ 自动重启默认【关闭】：置 1 才允许看门狗杀进程重启 NapCat。
#
# 关闭原因（2026-11-21 事故）：NapCat 的 QQ 客户端与用户个人 QQ 是同一个
# 可执行文件（都在 NapCat 目录下）。当用户登录的不是 bot 账号时，NapCat
# 连不上 bot → 看门狗误判为"进程僵死"→ 杀掉 QQ → 用户 QQ 莫名关闭。
# 现在默认只告警不干预；确实需要睡眠唤醒后自动修复时，设环境变量
# NAPCAT_WATCHDOG_RESTART=1 开启（并确保不与该 QQ 客户端的日常使用冲突）。
AUTO_RESTART_ENABLED = os.getenv("NAPCAT_WATCHDOG_RESTART", "0").strip() in ("1", "true", "yes", "on")

_proc: subprocess.Popen | None = None
_proc_lock = threading.Lock()


def log(msg: str) -> None:
    """写日志；utf-8 编码。文件超过 20MB 时轮转为 .old（避免无限膨胀）。"""
    try:
        if LOG.exists() and LOG.stat().st_size > 20 * 1024 * 1024:
            old = LOG.with_suffix(".log.old")
            try:
                if old.exists():
                    old.unlink()
                LOG.rename(old)
            except OSError:
                pass
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except OSError:
        pass


# ---------- 连接探测（纯标准库） ----------

def _bot_listening(port: int = BOT_PORT, timeout: float = 2.0) -> bool:
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _napcat_connected(port: int = BOT_PORT) -> bool:
    """是否有客户端与 bot 建立了 ESTABLISHED 连接。

    中文 Windows 的 netstat 输出是 GBK，必须取 bytes 再容错解码
    （text=True 默认 UTF-8 会抛 UnicodeDecodeError，stdout 变 None）。
    """
    try:
        raw = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, timeout=15,
            creationflags=CREATE_NO_WINDOW,
        ).stdout or b""
    except Exception:
        return True  # 探测失败保守当正常，绝不因探测失败去杀进程

    out = raw.decode("utf-8", "replace")
    if "ESTABLISHED" not in out:
        out = raw.decode("gbk", "replace")

    needle = f":{port}"
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0].upper() != "TCP":
            continue
        local, remote, state = parts[1], parts[2], parts[3].upper()
        if state != "ESTABLISHED":
            continue
        if local.endswith(needle) or local.rsplit(":", 1)[-1] == str(port):
            return True
        if remote.endswith(needle):
            return True
    return False


# ---------- 重启 NapCat ----------

def _kill_napcat_owned() -> None:
    """只杀掉【属于 NapCat 目录的】QQ / NapCatWinBootMain 进程。

    ⚠️ 历史教训：早期版本用 `Get-Process QQ | Stop-Process` 按进程名杀，
    会把用户正在使用的个人 QQ 一起杀掉（表现为"QQ 用着用着自动关闭"）。
    这里改为按 ExecutablePath 精确匹配，只动 D:\\Developed\\NapCat 下的进程。
    """
    napcat_dir = str(NAPCAT_DIR).replace("'", "''")
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        f"$root='{napcat_dir}';"
        "Get-CimInstance Win32_Process -Filter \"Name='QQ.exe' OR Name='NapCatWinBootMain.exe'\" |"
        "  Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($root, 'OrdinalIgnoreCase') } |"
        "  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue };"
        "Start-Sleep -Seconds 3"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=60, creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        log(f"kill_napcat_owned 失败: {e!r}")


def _restart_napcat(reason: str) -> None:
    global _proc
    log(f"看门狗触发重启 NapCat —— {reason}")
    with _proc_lock:
        _kill_napcat_owned()
        try:
            if _proc is not None and _proc.poll() is None:
                _proc.terminate()
                try:
                    _proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    _proc.kill()
        except Exception as e:
            log(f"终止旧 NapCat 失败: {e!r}")
        _proc = None   # 主循环发现为 None 会重新拉起


# ---------- 看门狗线程 ----------

def _watchdog_loop() -> None:
    log(f"看门狗已启动（检查 NapCat ↔ bot 连接；自动重启={'开启' if AUTO_RESTART_ENABLED else '关闭（仅告警）'}）")
    conn_fail = 0
    listen_fail = 0
    last_wall = time.time()
    grace_until = 0.0
    auto_restarts = 0        # 连续自动重启次数（熔断计数）
    gave_up = False          # 熔断标记：True 时只观察，直到连接恢复才解除
    warned_once = False      # 默认模式下只告警一次，避免刷屏
    time.sleep(CHECK_INTERVAL)   # 启动宽限，避免与主循环抢启动

    while True:
        now = time.time()
        # 睡眠检测
        if now - last_wall > CHECK_INTERVAL + SLEEP_DRIFT:
            gap = int(now - last_wall)
            log(f"检测到睡眠/挂起（墙钟间隔 {gap}s），给 {WAKE_GRACE}s 宽限期")
            grace_until = now + WAKE_GRACE
            conn_fail = listen_fail = 0
        last_wall = now

        if now < grace_until:
            time.sleep(CHECK_INTERVAL)
            continue

        # 宽限期结束的瞬间，重新开始计数（避免宽限前的失败次数被沿用）
        if grace_until and now >= grace_until:
            grace_until = 0.0
            listen_fail = conn_fail = 0

        # 熔断中：只观察，不再杀进程；直到连接恢复才解除（不按时间自动解除，
        # 否则持续性故障会变成"每小时杀一次 QQ"的慢性伤害）
        if gave_up:
            if _bot_listening() and _napcat_connected():
                gave_up = False
                auto_restarts = 0
                log("NapCat 连接已恢复，熔断解除")
            time.sleep(CHECK_INTERVAL)
            continue

        if not _bot_listening():
            listen_fail += 1
            conn_fail = 0
            log(f"bot 未监听 {BOT_PORT}（{listen_fail}/{FAIL_THRESHOLD}）")
            if listen_fail >= FAIL_THRESHOLD:
                # bot 没起来时重启 NapCat 没意义；这里只记日志，等 bot 侧自愈
                log("bot 长时间未监听：等待 NympheaBot 任务自行拉起（看门狗不介入）")
                listen_fail = 0
                grace_until = time.time() + WAKE_GRACE
        else:
            listen_fail = 0
            if not _napcat_connected():
                conn_fail += 1
                log(f"NapCat 未连接（{conn_fail}/{FAIL_THRESHOLD}）")
                if conn_fail >= FAIL_THRESHOLD:
                    conn_fail = 0
                    if not AUTO_RESTART_ENABLED:
                        # 默认行为：只告警，绝不杀进程（避免误杀用户正在用的 QQ）
                        if not warned_once:
                            log(
                                "⚠️ NapCat 长时间未连接 bot（不自动重启，仅告警）。"
                                "请检查：① QQ 是否登录的是 bot 账号 你的botQQ号；"
                                "② NapCat 控制台是否报错；③ 7999 端口是否被占用。"
                                "如需自动修复，设环境变量 NAPCAT_WATCHDOG_RESTART=1 后重启本任务。"
                            )
                            warned_once = True
                        gave_up = True
                    else:
                        auto_restarts += 1
                        if auto_restarts > MAX_AUTO_RESTARTS:
                            # 熔断：反复重启都连不上，说明不是"进程僵死"能解决的
                            # 继续杀只会伤害正在使用 QQ 的用户 → 停止动手，只告警
                            gave_up = True
                            log(
                                f"⚠️ 已连续自动重启 {auto_restarts - 1} 次仍无法连接，"
                                f"熔断（不再杀进程，直到连接恢复）。"
                                f"请检查：QQ 是否已登录、NapCat 是否报错、7999 端口是否被占用。"
                            )
                        else:
                            _restart_napcat(
                                f"连续 {FAIL_THRESHOLD} 次未连接（第 {auto_restarts}/{MAX_AUTO_RESTARTS} 次自动重启）"
                            )
                            grace_until = time.time() + WAKE_GRACE
            else:
                if conn_fail or auto_restarts or warned_once:
                    log("NapCat 连接已恢复，计数与告警状态清零")
                conn_fail = 0
                auto_restarts = 0
                warned_once = False

        time.sleep(CHECK_INTERVAL)


def main() -> None:
    global _proc
    log("napcat daemon start")
    threading.Thread(target=_watchdog_loop, daemon=True, name="conn-watchdog").start()

    fast_exits = 0        # 连续"启动后很快退出"的次数（用于退避）
    launches_this_hour = 0
    hour_window = time.time()

    while True:
        now = time.time()
        # 每小时拉起重置窗口
        if now - hour_window >= 3600:
            hour_window, launches_this_hour = now, 0

        # 硬上限：一小时内启动超过 8 次 → 视为持续性故障，停止拉起
        # 原因：频繁拉起 QQ = 频繁登录尝试，会触发腾讯风控（2026-11-19~21 事故教训：
        #       看门狗无上限重启，单日拉起 140 次，直接导致 bot 号被风控）
        if launches_this_hour >= 8:
            log(
                f"⚠️ 本小时已拉起 NapCat {launches_this_hour} 次（上限 8），"
                f"停止自动拉起 10 分钟，避免触发风控。请手动排查。"
            )
            time.sleep(600)
            hour_window = time.time() - 3600 + 1   # 下轮立即重置窗口
            continue

        log(f"launching {EXE.name} {QQ_ACCOUNT}")
        started = time.time()
        launches_this_hour += 1
        try:
            with _proc_lock:
                _proc = subprocess.Popen(
                    [str(EXE), QQ_ACCOUNT],
                    cwd=str(NAPCAT_DIR),
                    creationflags=CREATE_NO_WINDOW,
                )
            proc = _proc
            rc = proc.wait()          # 阻塞直到 NapCat 退出（或被看门狗 terminate）
            lived = time.time() - started
            log(f"NapCatWinBootMain exited with code {rc}（存活 {lived:.0f}s）")
            # 存活不足 5 分钟 → 视为异常崩溃，累加退避
            fast_exits = fast_exits + 1 if lived < 300 else 0
        except Exception as e:
            log(f"launch error: {e!r}")
            fast_exits += 1

        # 指数退避：15s → 30s → 60s → 120s → 300s（封顶）
        delay = min(15 * (2 ** min(fast_exits, 5)), 300) if fast_exits else 15
        if fast_exits:
            log(f"连续异常退出 {fast_exits} 次，退避 {delay}s 后再拉起")
        time.sleep(delay)


if __name__ == "__main__":
    main()
