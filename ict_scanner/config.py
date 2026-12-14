"""应用配置：环境变量加载 + 自解析 .env（不依赖 python-dotenv）。

环境变量一览（详见 .env.example）：
  SYMBOLS              可选白名单，逗号分隔（如 xyz:TSLA,bn:TSLA，可省略前缀——
                       裸名默认 xyz 域；"bn:" 前缀路由 Binance 域）；设置后跳过全宇宙拉取
  MIN_VOLUME_USDC      流动性硬门槛：24h 名义成交额下限，低于者剔除；HL/BN 各自独立
                       门槛+TopN 后合并去重（默认 10,000,000，keyshotvv 选标的纪律：
                       低量小众品种波动失控不交易）
  TOP_N                白名单为空时按 24h 成交额取 Top N（HL/BN 独立截断）；0 = 不过滤
  TIMEFRAMES           检测周期列表，逗号分隔（默认 "1h,4h"）；非法项丢弃，
                       全非法回退默认；每周期独立游标/窗口/检测
  EQ_TOLERANCE         EQH/EQL 近似容差（占价比），默认 0.001 = 0.1%
  MAX_POOL_AGE         流动性池最大存活 K 线数，默认 96（bar 语义，按周期换算：
                       1h≈4 天 / 4h≈16 天）
  MA_CLUSTER_TOLERANCE 均线簇聚拢容差（占价比），默认 0.003 = 0.3%
  TELEGRAM_BOT_TOKEN   Telegram Bot Token
  TELEGRAM_CHAT_ID     Telegram Chat ID
  TIMEZONE             推送显示时区（IANA 名，默认 Asia/Shanghai）；
                       仅影响展示层——CI runner 系统时区恒为 UTC，必须显式指定
  DRY_RUN              1/true 时不推送、不落盘，仅打印
  STATE_PATH           state.json 路径，默认 ./state.json
  KLINE_LIMIT_COLD     冷启动拉取 K 线根数，默认 1500（1h≈62 天 / 4h≈250 天）
  HL_API_URL           Hyperliquid API 地址（默认官方域名，一般无需反代——
                       Hyperliquid 不按地区封锁）
  HIP3_DEX             HIP-3 dex 名，默认 xyz（Trade[XYZ]：美股代币/商品/外汇）
  BN_API_URL           Binance fapi 地址（默认官方域名；TradFi 永续公开行情无需 Key）
  HTTPS_PROXY / HTTP_PROXY 代理（大陆本地调试用；Requests 原生识别，此处仅透传）
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .models import interval_to_ms

_ENV_FILE_NAME = ".env"
_DEFAULT_TIMEFRAMES = ("1h", "4h")


def _parse_env_file(path: Path) -> dict[str, str]:
    """极简 .env 解析：KEY=VALUE，支持注释行与两侧引号剥离。存在同名真实环境变量时以环境变量优先。"""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            result[key] = value
    return result


def _load_env() -> dict[str, str]:
    """先读 CWD 下 .env（CI 无此文件，直接跳过），真实环境变量优先。"""
    file_env = _parse_env_file(Path.cwd() / _ENV_FILE_NAME)
    merged = dict(file_env)
    merged.update({k: v for k, v in os.environ.items() if v != ""})
    return merged


def _get_bool(env: dict[str, str], key: str) -> bool:
    return env.get(key, "").strip().lower() in ("1", "true", "yes", "on")


def _get_int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _get_float(env: dict[str, str], key: str, default: float) -> float:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _parse_timeframes(raw: str) -> list[str]:
    """"1h,4h" → ["1h", "4h"]：逗号拆分、strip、去重保序；interval_to_ms 校验，
    非法项丢弃；为空/全非法回退默认（防配置笔误瘫满轮扫描）。"""
    if not raw.strip():
        return list(_DEFAULT_TIMEFRAMES)
    out: list[str] = []
    for item in raw.split(","):
        tf = item.strip().lower()
        if not tf or tf in out:
            continue
        try:
            interval_to_ms(tf)
        except ValueError:
            continue  # 非法项静默丢弃（警示由 DRY_RUN 冒烟观察 timeframes 打印）
        out.append(tf)
    return out or list(_DEFAULT_TIMEFRAMES)


@dataclass(slots=True)
class AppConfig:
    """全局配置（一次构建，处处只读）。"""

    symbols: list[str] = field(default_factory=list)  # 为空 = 使用门槛 + Top N / 全宇宙
    min_volume_usdc: float = 10_000_000  # 24h 成交额硬门槛；0 = 不过滤（HL/BN 独立适用）
    top_n: int = 0                    # 成交额降序取前 N（HL/BN 独立截断）；0 = 不过滤
    timeframes: list[str] = field(default_factory=lambda: list(_DEFAULT_TIMEFRAMES))
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    timezone: str = "Asia/Shanghai"   # 推送显示时区（IANA 名）；CI runner 为 UTC，必须显式配置
    dry_run: bool = False
    state_path: Path = Path("state.json")
    kline_limit_cold: int = 1500
    hl_api_url: str = "https://api.hyperliquid.xyz"
    hip3_dex: str = "xyz"             # Trade[XYZ]：美股代币/商品/外汇
    bn_api_url: str = "https://fapi.binance.com"

    # FVG 检测器参数（与 Pine 脚本 input 一致）
    max_boxes: int = 3          # 盒子数组容量，超出先进先出挤出
    displacement_ratio: float = 0.6  # 位移过滤：body > range * 0.6（严格大于）

    # 流动性扫荡检测器参数（keyshotvv 策略）
    eq_tolerance: float = 0.001         # EQH/EQL 近似容差：|Δp|/p ≤ 0.1%
    max_pool_age: int = 96              # 池最大存活 K 线数（bar 语义，按周期换算）
    ma_cluster_tolerance: float = 0.003  # 均线簇聚拢容差：|MA20−MA60|/MA60 ≤ 0.3%


def load_config(env_file_dir: Path | None = None) -> AppConfig:
    """从环境变量（含 .env 文件）构建配置。env_file_dir 仅供测试注入。"""
    if env_file_dir is not None:
        file_env = _parse_env_file(env_file_dir / _ENV_FILE_NAME)
        env = dict(file_env)
        env.update({k: v for k, v in os.environ.items() if v != ""})
    else:
        env = _load_env()

    symbols_raw = env.get("SYMBOLS", "").strip()
    symbols = [s.strip().upper() for s in symbols_raw.split(",") if s.strip()] if symbols_raw else []

    return AppConfig(
        symbols=symbols,
        min_volume_usdc=_get_float(env, "MIN_VOLUME_USDC", 10_000_000),
        top_n=_get_int(env, "TOP_N", 0),
        timeframes=_parse_timeframes(env.get("TIMEFRAMES", "")),
        telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=env.get("TELEGRAM_CHAT_ID", "").strip(),
        timezone=env.get("TIMEZONE", "").strip() or "Asia/Shanghai",
        dry_run=_get_bool(env, "DRY_RUN"),
        state_path=Path(env.get("STATE_PATH", "state.json").strip() or "state.json"),
        kline_limit_cold=_get_int(env, "KLINE_LIMIT_COLD", 1500),
        hl_api_url=env.get("HL_API_URL", "").strip() or "https://api.hyperliquid.xyz",
        hip3_dex=env.get("HIP3_DEX", "").strip().lower() or "xyz",
        bn_api_url=env.get("BN_API_URL", "").strip() or "https://fapi.binance.com",
        eq_tolerance=_get_float(env, "EQ_TOLERANCE", 0.001),
        max_pool_age=_get_int(env, "MAX_POOL_AGE", 96),
        ma_cluster_tolerance=_get_float(env, "MA_CLUSTER_TOLERANCE", 0.003),
    )
