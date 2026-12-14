"""流动性池（EQH/EQL）与扫荡检测器 — keyshotvv「ICT+PA 流动性策略」移植。

═══════════════════════════════════════════════════════════════════════
 策略语义（源自频道方法论，纯 PA 规则可量化部分）
═══════════════════════════════════════════════════════════════════════

  1. 流动性池（Liquidity Pool）：
     两个价格近似（容差内）的摆动高/低点 → EQH（等高点）/ EQL（等低点）。
     上方 EQH 与下方 EQL 是止损单聚集区 = 流动性池 = 交易锚点。

  2. 扫荡（Sweep）：
     价格刺穿池价但收盘收回池内侧 → 流动性被猎取。
     「看到重要流动性，就预期它被扫荡」——扫荡方向的反向即预期交易方向：
     扫 EQH 看跌（BEAR），扫 EQL 看涨（BULL）。

  3. 信号蜡烛纪律（"扫荡那根 K 线必须出现信号蜡烛"）：
     扫高看跌：饱满阴线（body > 50% range）或长上影 + 收盘位于底部 1/3；
     扫低看涨：饱满阳线（body > 50% range）或长下影 + 收盘位于顶部 1/3。
     无信号蜡烛的扫荡 → 池静默删除（流动性已消费）但【不产生事件不推送】。

  4. 均线簇共振（"均线簇 + 大级别流动性扫荡 ≈ 趋势反转"）：
     事件 K 线处 MA20/MA60 聚拢（间距 ≤ 容差）→ 事件标注 ma_cluster=True，
     推送加 ⚡ 标识，提示反转置信度提升。

═══════════════════════════════════════════════════════════════════════
 生命周期（与 FVG 盒子同构：state 持久化防悬空漏检，注入 key 去重防幽灵事件）
═══════════════════════════════════════════════════════════════════════

  pending swing（单 pivot 待配对，不持久化——窗口重算自愈）
    → 第二个近似 swing 配对成池（Box bottom==top=池价；不推送，仅 state 记录）
    → 后续近似 swing 更新池价（取更极端值，key = formed_at 不变，max/min 单调幂等）
    → 刺穿收回 → 信号蜡烛确认 → SWEEP（推送）/ 无确认 → 静默删除
    → 超 max_pool_age 根未扫荡 → 静默淘汰（防止远古池误报）

  池 key = (direction, formed_at_open_time)，formed_at 取第二 swing 的确认 K 线
  open_time——窗口重算时同对 swing 产出同 key，injected_keys 去重与 FVG 一致。

  pending 窗口跨界保证：pending 有效期 = max_pool_age，scanner 热启动窗口
  下限 ≥ max_pool_age + 5，因此有效 pending 必落在重算窗口内，配对不漏。
═══════════════════════════════════════════════════════════════════════

纯函数设计：无 I/O、无时钟依赖、不修改入参；与 fvg_detector 同一
DetectionResult/FvgEvent/Box 模型，编排层合并两路事件即可。
"""

from __future__ import annotations

from dataclasses import replace

from .models import (
    Box,
    Candle,
    DetectionResult,
    Direction,
    EventType,
    FvgEvent,
)

# ── 信号蜡烛判定阈值（视频语义量化：饱满蜡烛 > 50%；长影 ≥ 40%；收盘极端 1/3）──
_SIGNAL_BODY_RATIO = 0.5
_SIGNAL_WICK_RATIO = 0.4
_SIGNAL_CLOSE_EXTREME = 3.0  # 收盘须位于 K 线极端 1/3 区


def _has_signal(candle: Candle, direction: Direction) -> bool:
    """信号蜡烛判定（keyshotvv 纪律：无信号蜡烛的扫荡不构成交易机会）。

    BEAR（扫高）：饱满阴线，或长上影 + 收盘位于 K 线底部 1/3；
    BULL（扫低）：饱满阳线，或长下影 + 收盘位于 K 线顶部 1/3。
    零震幅 K 线直接 False（无除零风险）。
    """
    rng = candle.range
    if rng <= 0:
        return False
    if direction is Direction.BEAR:
        if candle.close < candle.open and candle.body > rng * _SIGNAL_BODY_RATIO:
            return True
        upper = candle.high - max(candle.open, candle.close)
        return upper >= rng * _SIGNAL_WICK_RATIO and (candle.close - candle.low) <= rng / _SIGNAL_CLOSE_EXTREME
    if candle.close > candle.open and candle.body > rng * _SIGNAL_BODY_RATIO:
        return True
    lower = min(candle.open, candle.close) - candle.low
    return lower >= rng * _SIGNAL_WICK_RATIO and (candle.high - candle.close) <= rng / _SIGNAL_CLOSE_EXTREME


def _ma_cluster_at(
    candles: list[Candle], i: int, fast: int, slow: int, tolerance: float
) -> bool:
    """事件 K 线 candles[i] 处 MA(fast)/MA(slow) 是否聚拢（均线簇）。

    SMA 按收盘价切片计算（含 i 本根，均为已收盘 K 线）；历史不足 slow 根
    返回 False（前缀窗口不标注，宁缺勿滥）。
    """
    if i + 1 < slow:
        return False
    ma_fast = sum(c.close for c in candles[i + 1 - fast: i + 1]) / fast
    ma_slow = sum(c.close for c in candles[i + 1 - slow: i + 1]) / slow
    if ma_slow <= 0:
        return False
    return abs(ma_fast - ma_slow) / ma_slow <= tolerance


def _near(price: float, anchor: float, tolerance: float) -> bool:
    """价格近似判定（占价比 ≤ tolerance）；anchor 非正直接 False（防御除零）。"""
    if anchor <= 0:
        return False
    return abs(price - anchor) / anchor <= tolerance


def _register_swing(
    direction: Direction,
    price: float,
    swing_index: int,
    confirm: Candle,
    pending: tuple[int, float] | None,
    pools: list[Box],
    injected_keys: set[tuple[Direction, int]],
    eq_tolerance: float,
) -> tuple[int, float] | None:
    """处理新确认的摆动点：更新现存池 / 与 pending 配对成池 / 替换 pending。

    返回处理后的 pending（配对成功或被替换后为最新值，成池消费后为 None）。
    池价更新取更极端值（EQH 取 max / EQL 取 min），key（formed_at）不变——
    单调更新保证窗口重算幂等。
    """
    # ① 近似现存池 → 更新池价（第三个近似 swing 强化流动性堆积）
    for p in pools:
        if p.direction is not direction:
            continue
        anchor = p.top  # 池 Box 恒 bottom == top
        if _near(price, anchor, eq_tolerance):
            if direction is Direction.BEAR:
                p.top = p.bottom = max(p.top, price)
            else:
                p.top = p.bottom = min(p.bottom, price)
            return pending
    # ② 近似 pending → 成池（不推送，仅 state 记录；key = 确认 K 线时间）
    if pending is not None and _near(price, pending[1], eq_tolerance):
        pool_price = max(pending[1], price) if direction is Direction.BEAR else min(pending[1], price)
        box = Box(
            direction=direction,
            bottom=pool_price,
            top=pool_price,
            formed_at_open_time=confirm.open_time,
        )
        key = (box.direction, box.formed_at_open_time)
        if key not in injected_keys:  # 注入池被窗口重算重复模拟 → 跳过（防幽灵）
            injected_keys.add(key)
            pools.append(box)
        return None  # pending 已被消费
    # ③ 无法配对 → 替换 pending（流动性锚点取最新摆动点）
    return (swing_index, price)


def detect_liquidity_events(
    candles: list[Candle],
    initial_pools: list[Box] | None = None,
    eq_tolerance: float = 0.001,
    max_pool_age: int = 96,
    ma_fast: int = 20,
    ma_slow: int = 60,
    ma_cluster_tolerance: float = 0.003,
    interval_ms: int = 1_800_000,
) -> DetectionResult:
    """对 K 线序列执行流动性池 + 扫荡全量检测（纯函数，逐根模拟）。

    参数:
        candles: 升序已收盘 K 线（时间递增，无重复）。
        initial_pools: 上轮 state 恢复的活跃池（悬空池），参与扫荡判定但不重复成池。
        eq_tolerance: EQ 近似容差（占价比，如 0.001 = 0.1%）。
        max_pool_age: 池/pending 最大存活 K 线数，超龄静默淘汰。
        ma_fast / ma_slow: 均线簇快慢线周期（默认 20/60，对应频道均线体系）。
        ma_cluster_tolerance: 均线聚拢容差（占价比，如 0.003 = 0.3%）。
        interval_ms: 周期毫秒宽度（池龄 = 时间差 // interval_ms 换算为 K 线根数）。
            ⚠️ 默认值 1_800_000（30m）仅为旧测试兼容；多周期生产调用方
            （scanner）必须显式传真实周期，否则 1h/4h 池龄会被错误放大。

    返回:
        DetectionResult：events 仅含 SWEEP（推送白名单过滤后触达）；
        boxes 恒空（本检测器不产 FVG 盒子）；pools 为结束时活跃池快照
        （可直接存入 state）。
    """
    result = DetectionResult()
    # 深拷贝注入池（Box 可变——池价更新语义会写 top/bottom），
    # 保证"不修改入参"纯函数契约（fvg_detector 的浅拷贝场景无需此步）。
    pools: list[Box] = [replace(p) for p in (initial_pools or [])]
    injected_keys = {(p.direction, p.formed_at_open_time) for p in pools}
    pending_high: tuple[int, float] | None = None  # (swing_index, price)
    pending_low: tuple[int, float] | None = None

    for i, c0 in enumerate(candles):
        # ── 阶段 1：pivot 确认（pivot(1,1)：i-1 处摆动点，需左右各 1 根参照）──
        if i >= 2:
            prev = candles[i - 1]
            left = candles[i - 2]
            if prev.high > left.high and prev.high > c0.high:
                pending_high = _register_swing(
                    Direction.BEAR, prev.high, i - 1, c0,
                    pending_high, pools, injected_keys, eq_tolerance,
                )
            if prev.low < left.low and prev.low < c0.low:
                pending_low = _register_swing(
                    Direction.BULL, prev.low, i - 1, c0,
                    pending_low, pools, injected_keys, eq_tolerance,
                )

        # ── 阶段 2：扫荡判定（先扫后淘汰：到期池若恰被扫荡仍出事件）──────
        remaining: list[Box] = []
        for p in pools:
            swept = (
                c0.high > p.top and c0.close < p.top
                if p.direction is Direction.BEAR
                else c0.low < p.bottom and c0.close > p.bottom
            )
            if swept:
                if _has_signal(c0, p.direction):
                    result.events.append(FvgEvent(
                        EventType.SWEEP, p, c0.open_time,
                        ma_cluster=_ma_cluster_at(
                            candles, i, ma_fast, ma_slow, ma_cluster_tolerance
                        ),
                    ))
                # 无信号蜡烛：池静默删除（流动性已消费，不产生事件）
            else:
                remaining.append(p)
        pools = remaining

        # ── 阶段 3：超龄淘汰（池与 pending 同规则，静默无事件）────────────
        pools = [
            p for p in pools
            if (c0.open_time - p.formed_at_open_time) // interval_ms <= max_pool_age
        ]
        if pending_high is not None and i - pending_high[0] > max_pool_age:
            pending_high = None
        if pending_low is not None and i - pending_low[0] > max_pool_age:
            pending_low = None

    result.pools = pools
    return result
