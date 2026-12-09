"""song_refresh 配置项

.env.prod 中以 SONG_REFRESH_ 前缀书写（driver 会将额外键小写化，alias 全用小写）：

    SONG_REFRESH_CHECK_INTERVAL_HOURS=1   # 每隔几小时检查一次曲库是否过期（0 = 关闭自动检查）
    SONG_REFRESH_MAX_AGE_HOURS=24         # 曲库超过多少小时未更新就刷新
    SONG_REFRESH_ON_START=true            # 启动时若已过期则立即刷一次
    SONG_REFRESH_TIMEOUT=30               # HTTP 超时秒数

为什么不用固定时刻（如每天 04:00）：
    本机使用 S0 现代待机，凌晨多半处于睡眠状态，asyncio 的 sleep 定时器
    在休眠期间不会推进，导致定时刷新长期等不到触发（实测出现过曲库 47 天未更新）。
    改为「每小时检查文件年龄、过期才刷」后，只要机器醒着就能自动补上。
"""
from nonebot import get_plugin_config
from pydantic import BaseModel, Field


class Config(BaseModel):
    """曲库自动更新配置"""

    # 曲库文件（song_query / daily_fortune / alias_manager 共用）
    songs_file: str = Field(default="data/paradigm_songs.json", validation_alias="song_refresh_songs_file")
    # PRP 聚合 API
    api_url: str = Field(default="https://api.prp.icel.site/api/v2/songs", validation_alias="song_refresh_api_url")
    # 每隔几小时检查一次曲库年龄；0 = 关闭自动检查
    check_interval_hours: int = Field(default=1, validation_alias="song_refresh_check_interval_hours")
    # 曲库超过多少小时未更新即刷新
    max_age_hours: int = Field(default=24, validation_alias="song_refresh_max_age_hours")
    # 启动时若曲库已过期则立即刷新
    refresh_on_start: bool = Field(default=True, validation_alias="song_refresh_on_start")
    # HTTP 超时（秒）
    request_timeout: int = Field(default=30, validation_alias="song_refresh_timeout")


config = get_plugin_config(Config)
