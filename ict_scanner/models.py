"""核心数据模型（无 I/O）。

所有价格字段用 float：与 Pine Script / Hyperliquid API 同为 IEEE double 语义，
严格保证判定行为与 TradingView 一致（不引入 Decimal）。
所有时间字段为毫秒级 Unix UTC 时间戳。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

# 周期单位 → 毫秒宽度（interval_to_ms 唯一换算源；月/周周期不支持——YAGNI）
_INTERVAL_UNIT_MS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000}


def interval_to_ms(interval: str) -> int:
    """周期字符串 → 毫秒宽度："30m" → 1_800_000 / "1h" → 3_600_000 / "4h" / "1d"。

    数值前缀 + 单位后缀解析；非法格式（空/无单位/非数字/零）抛 ValueError。
    调用方（config 校验 / Candle.from_raw / 池龄换算）的唯一周期换算入口。
    """
    s = interval.strip().lower()
    unit = _INTERVAL_UNIT_MS.get(s[-1]) if len(s) >= 2 else None
    if unit is not None and s[:-1].isdigit():
        n = int(s[:-1])
        if n > 0:
            return n * unit
    raise ValueError(f"非法周期: {interval!r}（期望如 30m / 1h / 4h / 1d）")


class Direction(str, Enum):
    """缺口方向：bull = 向上缺口（价格下方真空区），bear = 向下缺口。"""

    BULL = "BULL"
    BEAR = "BEAR"


class EventType(str, Enum):
    """检测事件类型。

    FVG 缺口生命周期：
    FORMATION  新缺口形成并被推入盒子数组 → 仅 state 后台记录，不推送
    MITIGATION 价格触及已有缺口（视为回补）→ 推送
    EVICTED    数组超容量被挤出（max_boxes=3 先进先出）→ 不推送

    流动性池（EQH/EQL）扫荡：
    SWEEP      价格刺穿流动性池后收盘收回 + 信号蜡烛确认 → 推送
               （无信号蜡烛的扫荡静默消化：池删除但无事件，见 liquidity_detector）
    """

    FORMATION = "FORMATION"
    MITIGATION = "MITIGATION"
    EVICTED = "EVICTED"
    SWEEP = "SWEEP"


# 推送白名单：只有命中的事件类型会触发 Telegram 推送。
# FORMATION 降级为后台记录（state 盒子持久化），避免盘整期新缺口泛滥推送；
# MITIGATION = 缺口二次回踩的实际反应；SWEEP = 流动性被猎取+信号蜡烛确认的
# 反转前兆（keyshotvv 策略核心事件）。两者都是"价格实际反应的瞬间"。
PUSHABLE_EVENT_TYPES = frozenset({EventType.MITIGATION, EventType.SWEEP})


@dataclass(frozen=True, slots=True)
class Candle:
    """一根 K 线（Hyperliquid candleSnapshot 字段子集，够用即可 - YAGNI）。"""

    open_time: int    # 开盘时间 ms UTC
    open: float
    high: float
    low: float
    close: float
    volume: float
    close_time: int   # 收盘时间 ms UTC（用于已收盘判定）

    @classmethod
    def from_raw(cls, k: dict, interval_ms: int) -> Candle:
        """从原始 K 线 dict 构造（HL candleSnapshot / Binance fapi 归一化后的统一契约）：
        {"t","o","h","l","c","v"}（t 为 int ms，价格为 str）。

        各源均无独立 close_time，由开盘时间 + 周期毫秒宽度推导（已收盘判定依赖）。
        interval_ms 必传：调用方按真实周期传 interval_to_ms(tf)，本类零周期假设。
        """
        t = int(k["t"])
        return cls(
            open_time=t,
            open=float(k["o"]),
            high=float(k["h"]),
            low=float(k["l"]),
            close=float(k["c"]),
            volume=float(k["v"]),
            close_time=t + interval_ms,
        )

    @property
    def body(self) -> float:
        return abs(self.close - self.open)

    @property
    def range(self) -> float:
        return self.high - self.low


@dataclass(slots=True)
class Box:
    """一个活跃 FVG 缺口盒子。

    唯一标识 = (direction, formed_at_open_time)：
    formed_at_open_time 是形成该缺口的第 3 根 K 线（Pine 中当前 K 线）的 open_time，
    state 恢复与重算去重均依赖此字段。
    """

    direction: Direction
    bottom: float
    top: float
    formed_at_open_time: int  # 形成时那根 K 线的 open_time ms

    def overlaps_candle(self, candle: Candle) -> bool:
        """填补判定（Pine 语义，触及即回补删除）：
        bull  缺口位于价格下方，candle.low  <= bottom 即触及；
        bear  缺口位于价格上方，candle.high >= top    即触及。
        """
        if self.direction is Direction.BULL:
            return candle.low <= self.bottom
        return candle.high >= self.top


@dataclass(frozen=True, slots=True)
class FvgEvent:
    """一次检测事件，关联事件发生所在 K 线（用于窗口过滤）。

    ma_cluster：事件 K 线处 MA20/MA60 是否聚拢（均线簇）。
    仅 SWEEP 事件填充（keyshotvv 策略：均线簇 + 大级别流动性扫荡 ≈ 趋势反转），
    FVG 事件恒为 False。
    interval：事件所属周期（"1h"/"4h"，多周期编排层打标）；检测器纯函数
    不填此字段（零周期假设），空串 = 未打标（单周期上下文）。
    """

    event_type: EventType
    box: Box
    candle_open_time: int  # 事件发生的 K 线 open_time ms
    ma_cluster: bool = False
    interval: str = ""


@dataclass(slots=True)
class DetectionResult:
    """对一段 K 线窗口执行完整检测后的结果。"""

    events: list[FvgEvent] = field(default_factory=list)   # 按时间序（含 EVICTED）
    boxes: list[Box] = field(default_factory=list)         # 活跃 FVG 盒子快照：老→新（Pine 数组原始顺序，push 尾部 / pop(0) 挤出）
    pools: list[Box] = field(default_factory=list)         # 活跃流动性池快照（bottom==top=池价；仅 liquidity_detector 填充）


# ── 展示层领域语义（notifier / ranking / scanner 共用，DRY，无 I/O） ─────────


def ref_price(ev: FvgEvent) -> float:
    """现价偏离度参考位 = 事件触发边：MITIGATION BULL 触及 bottom / BEAR 触及 top /
    SWEEP 池价（bottom==top）。统一式 BULL→bottom / BEAR→top。
    状态判定（zone_status）与渲染（notifier 偏离度）共用。"""
    b = ev.box
    return b.bottom if b.direction is Direction.BULL else b.top


class ZoneStatus(str, Enum):
    """事件区间相对最新收盘的状态（入场时机语义；value 即推送/诊断展示标签）。"""

    IN_ZONE = "🟢 区间内"   # 区间内 / 贴池（狙击窗）
    NEAR = "🟡 逼近"        # 距边界 ≤0.6%（可挂单等待）
    BREAK = "⛔ 已失效"     # 完整穿破（缺口失效 / 扫荡失败）
    AWAY = "⚪ 已远离"      # 错过最佳盈亏比


# zone_status 阈值（模块常量，相对比例语义；YAGNI：有调参需求再暴露 env）
_ST_IN = 0.0015    # SWEEP 贴池窗：|现价−池价|/池价 ≤ 0.15%
_ST_BREAK = 0.003  # 穿破阈值：越过边界再超 0.3% → 失效
_ST_NEAR = 0.006   # 逼近阈值：距最近边界 ≤ 0.6%（">1%"场景的逼近上限自然外推）


def zone_status(ev: FvgEvent, last_close: float) -> ZoneStatus:
    """纯函数：事件可入场状态判定（MITIGATION 区间 / SWEEP 池价两套口径）。

    MITIGATION（区间 lo~hi；BULL 预期踩 lo / BEAR 预期抽 hi）：
      IN_ZONE: lo ≤ p ≤ hi
      BREAK:   完整穿破 + 超 0.3%（BULL p < lo×(1−0.003) / BEAR p > hi×(1+0.003)）
      NEAR:    区间外距最近边界 ≤ 0.6%
      AWAY:    其余
    SWEEP（ref = 池价，box.direction = 预期交易方向）：
      |p−ref|/ref ≤ 0.15%                    → IN_ZONE（贴池 = 狙击窗）
      反向侧（BEAR: p>ref / BULL: p<ref）：≤0.3% → NEAR；>0.3% → BREAK（扫荡失败）
      顺向侧：≤0.6% → NEAR；>0.6% → AWAY（错过最佳盈亏比）
    """
    b = ev.box
    if ev.event_type is EventType.SWEEP:
        ref = ref_price(ev)
        dev = (last_close - ref) / ref
        if abs(dev) <= _ST_IN:
            return ZoneStatus.IN_ZONE
        against = (last_close > ref) if b.direction is Direction.BEAR else (last_close < ref)
        ad = abs(dev)
        if against:
            return ZoneStatus.NEAR if ad <= _ST_BREAK else ZoneStatus.BREAK
        return ZoneStatus.NEAR if ad <= _ST_NEAR else ZoneStatus.AWAY
    lo, hi, p = b.bottom, b.top, last_close
    if lo <= p <= hi:
        return ZoneStatus.IN_ZONE
    if b.direction is Direction.BULL:
        if p < lo * (1 - _ST_BREAK):
            return ZoneStatus.BREAK
    elif p > hi * (1 + _ST_BREAK):
        return ZoneStatus.BREAK
    edge_dist = (p - hi) / hi if p > hi else (lo - p) / lo
    return ZoneStatus.NEAR if edge_dist <= _ST_NEAR else ZoneStatus.AWAY
