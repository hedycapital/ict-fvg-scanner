"""标的解析：双数据源（Hyperliquid HIP-3 + Binance TradFi 永续）按 base 去重合并。

白名单（env SYMBOLS）非空时直接使用（用户显式指定，可省略前缀——
"TSLA" 自动补为 "xyz:TSLA"；"bn:TSLA" 透传进 Binance 域；拉 K 线失败会被
单标的捕获；不受流动性门槛限制）。

全宇宙模式（白名单为空）：
  HL：metaAndAssetCtxs {dex} → 过滤 isDelisted → dayNtlVlm 降序 → 门槛 → Top N
  BN：fapi exchangeInfo(TradFi 永续) × ticker/24hr → quoteVolume 降序 → 门槛 → Top N
  合并：base 名匹配去重（"bn:TSLA" 剥前缀 = "xyz:TSLA" 的 asset → HL 优先保留）。
  不做别名映射：GOLD（HL）≠ XAU（BN）语义不同，各自保留。

降级纪律：BN 宇宙拉取失败 → warn + 降级 HL-only（第二源不瘫痪主链路）；
HL 失败维持抛异常（主数据源不可用无降级意义）。

标的完整名：HL = f"{dex}:{asset}"（candleSnapshot coin 要求带 dex 前缀）；
BN = "bn:{baseAsset}"（scanner 按 bn: 前缀路由 client）。
"""

from __future__ import annotations

from .binance_client import BinanceClient, BinanceError
from .config import AppConfig
from .hyperliquid_client import HyperliquidClient

BN_PREFIX = "bn:"  # Binance 域 canonical 前缀（notifier/verify/scanner 共用）


def is_binance(symbol: str) -> bool:
    """canonical 名是否 Binance 域（"bn:TSLA" → True；链接/路由/周期口径共用）。"""
    return symbol.startswith(BN_PREFIX)


def normalize_symbol(raw: str, dex: str) -> str:
    """规范标的完整名："TSLA" → "xyz:TSLA"；已带前缀的统一前缀小写 + asset 大写
    （"bn:TSLA" 原样保域透传）。"""
    s = raw.strip()
    if ":" in s:
        prefix, _, asset = s.partition(":")
        return f"{prefix.lower()}:{asset.upper()}"
    return f"{dex.lower()}:{s.upper()}"


def _resolve_hl(config: AppConfig, client: HyperliquidClient) -> list[str]:
    """HL HIP-3 dex 宇宙解析（门槛 + Top N；白名单为空时才调用）。"""
    markets = client.get_dex_markets(config.hip3_dex)
    listed = [(name, vlm) for name, vlm, delisted in markets if not delisted]
    ranked = sorted(listed, key=lambda m: m[1], reverse=True)
    # 流动性硬门槛：剔除 24h 成交额过低的标的（低流动性易出噪声缺口）
    ranked = [(name, vlm) for name, vlm in ranked if vlm >= config.min_volume_usdc]
    if config.top_n > 0:
        ranked = ranked[: config.top_n]
    # universe[].name 自带 dex 前缀（如 "xyz:TSLA"），normalize 兜底去重
    return [normalize_symbol(name, config.hip3_dex) for name, _ in ranked]


def _resolve_bn(config: AppConfig, client: BinanceClient) -> list[str]:
    """BN TradFi 永续宇宙解析：量降序 → 门槛 → Top N → base 不在 HL 集合的留下。"""
    markets = client.get_tradfi_markets()
    ranked = sorted(markets, key=lambda m: m[2], reverse=True)
    ranked = [(base, sym, v) for base, sym, v in ranked if v >= config.min_volume_usdc]
    if config.top_n > 0:
        ranked = ranked[: config.top_n]
    return [f"{BN_PREFIX}{base}" for base, _, _ in ranked]


def resolve_symbols(config: AppConfig, hl: HyperliquidClient, bn: BinanceClient) -> list[str]:
    """双源合并解析。白名单短路（bn: 前缀透传，裸名默认 xyz 域）；
    全宇宙模式 HL 全集优先 + BN 按 base 去重补集。"""
    if config.symbols:
        return [normalize_symbol(s, config.hip3_dex) for s in config.symbols]

    hl_syms = _resolve_hl(config, hl)
    hl_bases = {s.partition(":")[2] for s in hl_syms}

    try:
        bn_syms = _resolve_bn(config, bn)
    except BinanceError as exc:
        # 降级 HL-only：第二源故障不瘫痪主链路（宁可少扫 BN 不可全停）
        print(f"[warn] Binance 宇宙拉取失败，降级 HL-only: {exc}")
        return hl_syms

    return hl_syms + [s for s in bn_syms if s.partition(":")[2] not in hl_bases]
