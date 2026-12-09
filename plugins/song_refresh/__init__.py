"""song_refresh：曲库自动更新

游戏版本更新出新歌/改定数后，自动从 PRP 聚合 API 拉取并重写 data/paradigm_songs.json，
查歌 / 今日运势 / 别名系统无需重启即用上新数据。

设计要点：
- 每小时检查一次曲库文件年龄，超过 max_age_hours（默认 24h）就刷新。
  为什么不用"每天 04:00 定时"：本机是 S0 现代待机，凌晨多半在睡眠，
  asyncio.sleep 的定时器在休眠期间不推进，定时永远等不到 —— 这正是历史上
  曲库 47 天没更新的真正原因（2026-10 到 2026-12）。
  改成"惰性过期检查"后，只要机器醒着，最迟一小时就会补刷。
- 启动时若曲库已过期，延迟 30s 先刷一次（避开开机网络未就绪）
- 聚合逻辑与既有曲库快照一致：API 扁平难度行 → 按 song_id 聚合 → 消费格式
- 内容无变化不重写文件（保留 mtime，也方便人工核对 diff）
- 原子写入（临时文件 + os.replace），杜绝写一半被读坏
- 曲绘不在这里预下载：查歌/运势按需下载即可；要批量补图用 parafix 工具
"""
import asyncio
import json
import os
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import nonebot
from nonebot.log import logger

from .config import config

# 路径锚定到项目根（plugins/song_refresh/__init__.py → 上三级）
# 不用 Path.cwd()：在 pythonw + 计划任务场景下 cwd 不一定是项目根
_BOT_ROOT = Path(__file__).resolve().parent.parent.parent
SONGS_FILE = _BOT_ROOT / config.songs_file

DIFF_ORDER = {"detected": 0, "invaded": 1, "massive": 2, "reboot": 3}


def _songs_age_hours() -> float:
    """曲库文件距今多少小时；文件不存在返回一个很大的数"""
    try:
        return (time.time() - SONGS_FILE.stat().st_mtime) / 3600
    except OSError:
        return 1e9


def _read_current() -> list:
    try:
        with open(SONGS_FILE, encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except FileNotFoundError:
        return []
    except Exception as e:
        logger.warning(f"song_refresh 读曲库失败: {e!r}")
        return []


def _write_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _fetch_and_aggregate() -> list[dict]:
    """拉 API → 按 song_id 聚合成消费格式。失败抛异常由调用方兜底。"""
    req = urllib.request.Request(
        config.api_url,
        headers={"User-Agent": "nymphea-bot", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=config.request_timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"API 返回结构异常：{type(raw).__name__}")

    songs: dict[int, dict] = {}
    for row in raw:
        sid = row.get("song_id")
        if sid is None:
            continue
        s = songs.setdefault(
            sid,
            {
                "title": row.get("title") or "",
                "artist": row.get("artist") or "",
                "cover": row.get("cover") or "",
                "wiki_id": row.get("wiki_id") or "",
                "levels": {},
            },
        )
        diff = row.get("difficulty")
        lvl = row.get("level")
        if diff in DIFF_ORDER and isinstance(lvl, (int, float)):
            s["levels"][diff] = lvl

    result = []
    for sid in sorted(songs):
        s = songs[sid]
        if not s["levels"]:
            continue  # 没有任何有效难度的脏数据行，不入库
        s["levels"] = {
            d: s["levels"][d]
            for d in DIFF_ORDER
            if d in s["levels"]
        }
        result.append(s)
    return result


def refresh_songs() -> dict:
    """拉取并按需更新曲库文件。返回 {ok, changed, old, new, added, message}"""
    try:
        fresh = _fetch_and_aggregate()
    except Exception as e:
        return {"ok": False, "changed": False, "message": f"拉取曲库失败：{e!r}"}

    if not fresh:
        return {"ok": False, "changed": False, "message": "API 返回空数据，跳过更新"}

    old = _read_current()

    def _key(s: dict):
        return json.dumps(s, ensure_ascii=False, sort_keys=True)

    old_map = {s.get("wiki_id"): s for s in old if isinstance(s, dict)}
    new_map = {s.get("wiki_id"): s for s in fresh}
    added = sorted(set(new_map) - set(old_map))
    removed = sorted(set(old_map) - set(new_map))
    changed_consts = sorted(
        w for w in (set(old_map) & set(new_map))
        if old_map[w].get("levels") != new_map[w].get("levels")
    )
    changed_meta = sorted(
        w for w in (set(old_map) & set(new_map))
        if any(old_map[w].get(k) != new_map[w].get(k) for k in ("title", "artist", "cover"))
    )

    is_same = [_key(s) for s in old] == [_key(s) for s in fresh]
    if is_same:
        return {
            "ok": True,
            "changed": False,
            "old": len(old),
            "new": len(fresh),
            "added": [],
            "message": f"曲库无变化（{len(fresh)} 首）",
        }

    _write_atomic(SONGS_FILE, fresh)
    parts = [f"{len(old)} → {len(fresh)} 首"]
    if added:
        parts.append(f"新增 {len(added)}")
    if removed:
        parts.append(f"移除 {len(removed)}")
    if changed_consts:
        parts.append(f"定数变动 {len(changed_consts)}")
    if changed_meta:
        parts.append(f"信息变动 {len(changed_meta)}")
    return {
        "ok": True,
        "changed": True,
        "old": len(old),
        "new": len(fresh),
        "added": added,
        "message": "，".join(parts),
    }


# ---------- 调度 ----------


async def _do_refresh(tag: str) -> None:
    """执行一次刷新并记录结果"""
    try:
        r = await asyncio.to_thread(refresh_songs)
    except Exception:
        logger.exception(f"song_refresh {tag}刷新异常")
        return
    if not r.get("ok"):
        logger.warning(f"song_refresh {tag}: {str(r.get('message', ''))[:200]}")
    elif r.get("changed"):
        added = r.get("added") or []
        extra = ""
        if added:
            extra = "，新曲目：" + ("、".join(added[:8]) + ("…" if len(added) > 8 else ""))
        logger.info(f"song_refresh 曲库已更新（{tag}）: {r['message']}{extra}")
    else:
        logger.debug(f"song_refresh {tag}: {r['message']}")


async def _stale_check_loop():
    """每小时检查曲库是否过期，过期才刷。

    不用固定时刻定时：本机 S0 待机，凌晨定时器常被休眠吞掉，
    历史上因此 47 天没更新过曲库。惰性过期检查只要机器醒着就会补上。
    """
    interval_h = max(1, config.check_interval_hours)
    logger.info(
        f"song_refresh 已启动：每 {interval_h} 小时检查一次，"
        f"曲库超过 {config.max_age_hours} 小时未更新则自动刷新"
    )
    while True:
        await asyncio.sleep(interval_h * 3600)
        age = _songs_age_hours()
        if age > config.max_age_hours:
            logger.info(f"song_refresh 曲库已 {age:.1f} 小时未更新，开始刷新")
            await _do_refresh("定时")
        else:
            logger.debug(f"song_refresh 曲库 {age:.1f} 小时，仍新鲜，跳过")


driver = nonebot.get_driver()


@driver.on_startup
async def _start_daily_refresh():
    if config.refresh_on_start:
        asyncio.create_task(_startup_refresh())
    if config.check_interval_hours > 0:
        asyncio.create_task(_stale_check_loop())
    else:
        logger.info("song_refresh 自动检查未启用（SONG_REFRESH_CHECK_INTERVAL_HOURS=0）")


async def _startup_refresh():
    """启动刷新：只在曲库确实过期时才拉，避免每次重启都打 API"""
    await asyncio.sleep(30)  # 启动缓冲，避开开机网络未就绪
    age = _songs_age_hours()
    if age <= config.max_age_hours:
        logger.debug(f"song_refresh 启动时曲库 {age:.1f} 小时，新鲜，跳过")
        return
    logger.info(f"song_refresh 启动时曲库已 {age:.1f} 小时，刷新一次")
    await _do_refresh("启动")
