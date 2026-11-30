"""展示层评分与分组（纯函数，无 I/O 无渲染）。

notifier 消费本模块输出渲染 Telegram 消息；检测器 / scanner 数据流零感知——
评分、折叠、时效过滤只影响"怎么展示"，不影响"是否检测与补账"。
阈值均为模块常量（YAGNI：有调参需求再暴露 env）。

100 分共振评分框架（keyshotvv 选标的方法论 1:1 量化）：
  基础信号质量 ≤40
    +20 ✅顺日线（daily_trend is box.direction，仅 SWEEP 可得；
         MITIGATION 无日线语义 → 0）
    +10 ⚡均线簇（ma_cluster）
    +10 事件为 SWEEP
  跨标的共振 ≤40（SectorContext = 板块内全部新鲜 SWEEP；
                方向基准 = 当前标的 daily_trend，板块环境对板块内全部事件共享）
    +20 同板块顺向 SWEEP 标的数 ≥2（按 symbol 去重，含自己 → 其他标的 ≥1）
    +10 板块顺向 SWEEP 触发时间极差 ≤30min（仅 1 个 → 0 分；31~60min → +5）
    +10 板块广度：顺向 SWEEP 标的数 / 板块内有新鲜事件标的数 ≥50%
  位置与风控 ≤20（可负）
    zone_status：IN_ZONE +12 / NEAR +8 / AWAY −10 / BREAK −10
    距参考位 ≤1%（含 0）→ +8；|dev| > 5% → 额外 −10（防极端行情追单）
分级：≥80 S / ≥60 A / 其余 B。

逆日线处理：不折叠不隐藏，评分自然沉底——基础 +20 缺失；高优区硬性要求
顺日线（分数 + 顺日线双重门槛），B 级仅作板块背景行。
代表事件制（防同标的刷分）：每标的取最高分事件为代表（参与高优区 /
共振统计 / 板块行），其余事件计入折叠数；板块方向统计同样按代表事件计。
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import Direction, EventType, FvgEvent, ZoneStatus, ref_price, zone_status
from .scanner import SymbolOutcome

# ── 时效过滤：陈旧事件不详细展示，仅计入折叠数 ────────────────────────────────
STALE_AGE_MS = 12 * 3_600_000  # 距事件 K 线开盘 > 12h → 陈旧
STALE_DEV = 0.03               # 现价偏离参考位 > 3% → 不可入场 → 陈旧


def is_stale(ev: FvgEvent, last_close: float, now_ms: int) -> bool:
    """时效判定：事件过老（>12h）或价格已走远（|dev|>3%）→ 陈旧（不可入场）。"""
    if now_ms - ev.candle_open_time > STALE_AGE_MS:
        return True
    ref = ref_price(ev)
    return abs(last_close - ref) / ref > STALE_DEV


# ── 板块映射（keyshotvv：高相关品种联动观察，同板块只选一个交易） ─────────────
SECTOR_MAP: dict[str, str] = {
    # 美股指数
    "XYZ100": "idx", "SP500": "idx",
    # 半导体与存储
    "DRAM": "semis", "SMSN": "semis", "KIOXIA": "semis", "CXMT": "semis",
    "SNXX": "semis", "NVDA": "semis", "AMD": "semis", "INTC": "semis",
    "TSM": "semis", "MU": "semis",
    # 科技巨头与 AI
    "AAPL": "mega", "MSFT": "mega", "META": "mega", "AMZN": "mega",
    "TSLA": "mega", "NBIS": "mega", "CRWV": "mega", "GOOGL": "mega", "NFLX": "mega",
    # 大宗商品
    "GOLD": "commodity", "SILVER": "commodity", "CL": "commodity",
    "BRENTOIL": "commodity", "NATGAS": "commodity",
    # 韩股/加密/前沿
    "EWY": "frontier", "KORU": "frontier", "MSTR": "frontier", "CRCL": "frontier",
    "RKLB": "frontier", "UNITREE": "frontier", "ANT": "frontier",
}

# 展示序（other 兜底永远排最后）：key → (中文名, 图标)
SECTOR_ORDER: list[tuple[str, str, str]] = [
    ("idx", "美股指数", "📈"),
    ("semis", "半导体与存储", "💾"),
    ("mega", "科技巨头与 AI", "🏢"),
    ("commodity", "大宗商品", "🛢️"),
    ("frontier", "韩股/加密/前沿", "🌏"),
    ("other", "其他", "🔎"),
]

_SECTOR_RANK = {key: i for i, (key, _, _) in enumerate(SECTOR_ORDER)}
SECTOR_OTHER = "other"


def sector_of(symbol: str) -> str:
    """"dex:asset" → 板块 key；映射不到 → other（兜底）。"""
    asset = symbol.partition(":")[2].upper()
    return SECTOR_MAP.get(asset, SECTOR_OTHER)


# ── 板块共振上下文（评分输入） ────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SweepRef:
    """板块内一条新鲜 SWEEP 的引用（评分共振项与广度分母按 symbol 去重防刷分）。"""

    symbol: str
    direction: Direction
    open_time: int


@dataclass(frozen=True, slots=True)
class SectorContext:
    """板块共振上下文：板块内全部新鲜 SWEEP + 有新鲜事件标的数（广度分母）。"""

    sweeps: tuple[SweepRef, ...]
    event_symbol_count: int


# ── 100 分共振评分 ────────────────────────────────────────────────────────────

# 位置分（zone_status → 分值，可负）
_POS_SCORE = {
    ZoneStatus.IN_ZONE: 12,
    ZoneStatus.NEAR: 8,
    ZoneStatus.AWAY: -10,
    ZoneStatus.BREAK: -10,
}

_TIME_SPAN_FULL_MS = 30 * 60_000   # 板块顺向 SWEEP 极差 ≤30min → 满分
_TIME_SPAN_PART_MS = 60 * 60_000   # 31~60min → 半分
_BREADTH_RATIO = 0.5               # 板块广度阈值
_CLOSE_DEV = 0.01                  # 距参考位 ≤1% → 位置加分
_EXTREME_DEV = 0.05                # |dev| > 5% → 极端行情扣分


def score_event(ev: FvgEvent, outcome: SymbolOutcome, ctx: SectorContext) -> int:
    """单事件 100 分制评分（细则见模块 docstring）。

    共振项以 outcome.daily_trend 为板块方向基准（同板块标的日线通常同向）；
    板块环境对板块内全部事件共享——逆日线 SWEEP / MITIGATION 同样受益共振分。
    ctx 已按新鲜过滤构建，故无需 now 参数（纯评分，时效在过滤层处理）。
    """
    score = 0
    is_sweep = ev.event_type is EventType.SWEEP
    # 基础信号质量 ≤40
    if is_sweep and outcome.daily_trend is ev.box.direction:
        score += 20                      # ✅顺日线
    if ev.ma_cluster:
        score += 10                      # ⚡均线簇
    if is_sweep:
        score += 10                      # SWEEP 事件本体
    # 跨标的共振 ≤40
    trend = outcome.daily_trend
    if trend is not None:
        aligned = [r for r in ctx.sweeps if r.direction is trend]
        aligned_syms = {r.symbol for r in aligned}
        if len(aligned_syms) >= 2:
            score += 20                  # 板块顺向 SWEEP 标的 ≥2
        if len(aligned) >= 2:
            span = max(r.open_time for r in aligned) - min(r.open_time for r in aligned)
            if span <= _TIME_SPAN_FULL_MS:
                score += 10              # 触发时间极差 ≤30min
            elif span <= _TIME_SPAN_PART_MS:
                score += 5               # 31~60min
        if (ctx.event_symbol_count > 0
                and len(aligned_syms) / ctx.event_symbol_count >= _BREADTH_RATIO):
            score += 10                  # 板块广度 ≥50%
    # 位置与风控 ≤20（可负）
    score += _POS_SCORE[zone_status(ev, outcome.last_close)]
    ref = ref_price(ev)
    dev = abs(outcome.last_close - ref) / ref
    if dev <= _CLOSE_DEV:
        score += 8
    if dev > _EXTREME_DEV:
        score -= 10
    return score


def grade(score: int) -> str:
    """分级：≥80 S / ≥60 A / 其余 B。"""
    if score >= 80:
        return "S"
    if score >= 60:
        return "A"
    return "B"


def pick_representative(scored: list[tuple[FvgEvent, int]]) -> tuple[FvgEvent, int] | None:
    """代表事件 = 最高分（平分取时间最新，确定性）；空列表 → None。"""
    if not scored:
        return None
    return max(scored, key=lambda p: (p[1], p[0].candle_open_time))


def sector_sentiment(events: list[FvgEvent]) -> str:
    """板块方向共振统计："3/4 偏空 · 共振度高"。

    输入 = 板块内各新鲜标的的代表事件（代表事件制防单标的刷分扭曲统计）。
    同向占比 ≥75% → 共振度高 / ≥50% → 共振中 / 否则分化；<2 条 → ""（不显示）。
    """
    n = len(events)
    if n < 2:
        return ""
    n_bull = sum(1 for e in events if e.box.direction is Direction.BULL)
    n_bear = n - n_bull
    if n_bull >= n_bear:
        maj_n, word = n_bull, "偏多"
    else:
        maj_n, word = n_bear, "偏空"
    ratio = maj_n / n
    level = "共振度高" if ratio >= 0.75 else ("共振中" if ratio >= 0.5 else "分化")
    return f"{maj_n}/{n} {word} · {level}"
