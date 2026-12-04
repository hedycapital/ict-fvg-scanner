"""扫描编排：窗口计算 → 并发拉数 → 检测 → 过滤 → 推送 → 落盘。

窗口机制（宁重勿漏）：
  - 热启动：处理 open_time > state.last_candle_open_utc 的全部已收盘 K 线
    （cron 延迟/漏跑时窗口自动变宽，下轮补齐）；
  - 冷启动：全量重算但只推最新一根 K 线上的事件（防历史轰炸），
    state 以全量结果初始化，之后每轮自愈累积；
  - 钳制（--catchup-hours N）：游标落后超 N 小时则只从 N 小时前扫起，
    跳过停机期积压（昼夜切换时对方已推送）——盒子/池保留，
    检测上下文由窗口下限（min_analysis_window）保证完整。

时序铁律：先推送后落盘——推送失败抛异常 → main 非零退出 → 不写 state →
下轮窗口含本轮 K 线自动重推。
"""

from __future__ import annotations

import datetime as dt
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

from .config import AppConfig, load_config
from .fvg_detector import detect_fvg_events
from .hyperliquid_client import HyperliquidClient, HyperliquidError
from .liquidity_detector import detect_liquidity_events
from .models import (
    INTERVAL_MS,
    PUSHABLE_EVENT_TYPES,
    Box,
    Candle,
    Direction,
    EventType,
    FvgEvent,
    zone_status,
)
from .state import ScanState, load_state, save_state
from .symbols import resolve_symbols

MAX_WORKERS = 4        # 并发拉取线程（HL candleSnapshot 权重较高，礼貌值防 429）

# 扫荡检测最短分析根数 = max(池有效期, MA 慢线) + 5 根余量：
# 保证有效 pending swing 必落在重算窗口内（配对不漏），且均线簇可判定。
_MIN_MA_SLOW = 60  # 与 liquidity_detector 默认 ma_slow 同步

# 日线顺大势标注（keyshotvv 纪律：日线多头排列回调低多 / 空头排列反弹高空）：
# 仅 pushable 含 SWEEP 的标的惰性拉取（每轮通常 0~5 个，请求量可忽略）。
_DAILY_INTERVAL = "1d"          # HL candleSnapshot 日线周期
_DAILY_INTERVAL_MS = 86_400_000
_DAILY_KLINE_LIMIT = 80         # MA60 + 当天进行中 1 根 + 余量
_DAILY_MA_FAST = 20             # 与 liquidity_detector 默认 ma_fast 同步
_DAILY_MA_SLOW = 60             # 与 liquidity_detector 默认 ma_slow 同步


def _min_analysis_window(config: AppConfig) -> int:
    return max(config.max_pool_age, _MIN_MA_SLOW) + 5


@dataclass(slots=True)
class SymbolOutcome:
    """单标的处理结果：待推送事件 + 推送成功后应写入 state 的新值。"""

    symbol: str
    events: list[FvgEvent]
    last_open: int      # 本轮最后处理的已收盘 K 线 open_time
    boxes: list[Box]    # 检测结束时活跃 FVG 盒子（老→新）
    pools: list[Box]    # 检测结束时活跃流动性池（bottom==top=池价）
    last_close: float   # 本轮最后已收盘 K 线收盘价（推送现价偏离度参考）
    daily_trend: Direction | None  # 日线 MA20/MA60 排列（None=缠绕/数据不足）
    ma20_dev_pct: float | None = None  # 日线收盘 vs 日线 MA20 偏离%（价格叛逃警示源；None=未拉日线）


def _closed_candles(raw: list[dict], now_ms: int, interval_ms: int = INTERVAL_MS) -> list[Candle]:
    """只保留已收盘 K 线。

    HL candleSnapshot 无 close_time 字段，由开盘时间 + 周期推导：
    t + interval_ms <= now 即已收盘（不依赖本地时钟猜周期，语义与币安版一致）。
    """
    return [Candle.from_hyperliquid(k) for k in raw if int(k["t"]) + interval_ms <= now_ms]


def _daily_alignment(daily: list[Candle], tolerance: float) -> Direction | None:
    """日线 MA20/MA60 排列：BULL=多头 / BEAR=空头 / None=缠绕（相对差 ≤ tolerance）。

    SMA 切片手法与 liquidity_detector._ma_cluster_at 同构；容差复用 ma_cluster_tolerance
    （同为均线间距语义）。数据不足 MA 慢线根数 → None（新上市标的诚实降级）。
    """
    if len(daily) < _DAILY_MA_SLOW:
        return None
    ma_fast = sum(c.close for c in daily[-_DAILY_MA_FAST:]) / _DAILY_MA_FAST
    ma_slow = sum(c.close for c in daily[-_DAILY_MA_SLOW:]) / _DAILY_MA_SLOW
    if ma_slow <= 0:
        return None
    if abs(ma_fast - ma_slow) / ma_slow <= tolerance:
        return None  # 缠绕：排列方向不可靠，诚实标注
    return Direction.BULL if ma_fast > ma_slow else Direction.BEAR


def _fetch_daily_trend(
    symbol: str, config: AppConfig, client: HyperliquidClient,
) -> tuple[Direction | None, float | None]:
    """拉日线已收盘序列 → (MA20/MA60 排列, 收盘 vs MA20 偏离%)。

    仅 pushable 含 SWEEP 时调用（惰性，省请求）。偏离% 供展示层叛逃警示：
    排列滞后于价格（如空头排列但价格已站上 MA20）时提示信号依据存疑。
    """
    raw = client.get_klines(symbol, _DAILY_INTERVAL, _DAILY_KLINE_LIMIT,
                            interval_ms=_DAILY_INTERVAL_MS)
    daily = _closed_candles(raw, int(time.time() * 1000), interval_ms=_DAILY_INTERVAL_MS)
    if not daily:
        return None, None
    ma20 = sum(c.close for c in daily[-_DAILY_MA_FAST:]) / _DAILY_MA_FAST
    ma20_dev_pct = (daily[-1].close / ma20 - 1) * 100 if ma20 > 0 else None
    return _daily_alignment(daily, config.ma_cluster_tolerance), ma20_dev_pct


def _process_symbol(
    symbol: str,
    config: AppConfig,
    client: HyperliquidClient,
    state: ScanState,
) -> SymbolOutcome | None:
    """处理单标的。返回 None 表示无新已收盘 K 线（本轮跳过）。"""
    now_ms = int(time.time() * 1000)
    prev = state.get(symbol)

    if prev is None:
        # ── 冷启动 ────────────────────────────────────────────────────
        closed = _closed_candles(client.get_klines(symbol, config.timeframe, config.kline_limit_cold), now_ms)
        if len(closed) < 3:
            return None
        current_open = closed[-1].open_time
        fvg = detect_fvg_events(
            closed, None, config.max_boxes, config.displacement_ratio
        )
        liq = detect_liquidity_events(
            closed, None, config.eq_tolerance, config.max_pool_age,
            ma_cluster_tolerance=config.ma_cluster_tolerance,
        )
        # 只推最新一根 K 线上的事件（防历史轰炸）
        pushable = [e for e in (*fvg.events, *liq.events) if e.candle_open_time >= current_open]
        pushable.sort(key=lambda e: e.candle_open_time)
        daily_trend, ma20_dev_pct = (_fetch_daily_trend(symbol, config, client)
                                     if any(e.event_type is EventType.SWEEP for e in pushable)
                                     else (None, None))
        return SymbolOutcome(symbol, pushable, current_open, fvg.boxes, liq.pools,
                             closed[-1].close, daily_trend, ma20_dev_pct)

    # ── 热启动 ────────────────────────────────────────────────────────
    prev_last_open, prev_boxes, prev_pools = prev
    probe = _closed_candles(client.get_klines(symbol, config.timeframe, 2), now_ms)
    if not probe or probe[-1].open_time <= prev_last_open:
        return None  # 无新已收盘 K 线

    current_open = probe[-1].open_time
    n_window = (current_open - prev_last_open) // INTERVAL_MS
    # +2 根参考（c1/c2）；下限保证扫荡检测的池配对与均线簇窗口完整
    need = min(max(n_window + 2, _min_analysis_window(config)), config.kline_limit_cold)
    closed = _closed_candles(client.get_klines(symbol, config.timeframe, need), now_ms)
    if len(closed) < 3:
        return None

    fvg = detect_fvg_events(
        closed, prev_boxes, config.max_boxes, config.displacement_ratio
    )
    liq = detect_liquidity_events(
        closed, prev_pools, config.eq_tolerance, config.max_pool_age,
        ma_cluster_tolerance=config.ma_cluster_tolerance,
    )
    pushable = [e for e in (*fvg.events, *liq.events) if e.candle_open_time > prev_last_open]
    pushable.sort(key=lambda e: e.candle_open_time)
    daily_trend, ma20_dev_pct = (_fetch_daily_trend(symbol, config, client)
                                 if any(e.event_type is EventType.SWEEP for e in pushable)
                                 else (None, None))
    return SymbolOutcome(symbol, pushable, current_open, fvg.boxes, liq.pools,
                         closed[-1].close, daily_trend, ma20_dev_pct)


def _fmt_ts(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%m-%d %H:%M")


def _print_outcomes(outcomes: list[SymbolOutcome]) -> None:
    """DRY_RUN 输出：窗口诊断 + 事件明细（非白名单事件标注不推送）。"""
    from .notifier import _trend_tag  # 延迟导入避免循环依赖（同 run_scan 模式）；文案单一来源

    for o in outcomes:
        print(f"\n[{o.symbol}] 现价 {o.last_close:g}，事件 {len(o.events)} 条，"
              f"最后处理 K 线 {_fmt_ts(o.last_open)} UTC，"
              f"活跃盒子 {len(o.boxes)} 个 / 活跃池 {len(o.pools)} 个")
        for ev in o.events:
            b = ev.box
            note = "" if ev.event_type in PUSHABLE_EVENT_TYPES else "（不推送）"
            ma = " ⚡均线簇" if ev.ma_cluster else ""
            tag = (_trend_tag(o.daily_trend, ev, o.ma20_dev_pct)
                   if ev.event_type is EventType.SWEEP else "")  # 排列标注仅 SWEEP 行
            status = f" [{zone_status(ev, o.last_close).value}]"  # 入场时机状态（展示层语义）
            print(f"  {ev.event_type.value:<10} {b.direction.value} "
                  f"[{b.bottom:g}, {b.top:g}]{ma}{tag}{status} @ {_fmt_ts(ev.candle_open_time)} UTC{note}")


def run_scan(catchup_hours: float | None = None) -> int:
    from .notifier import send_scan_report

    config = load_config()
    client = HyperliquidClient(api_url=config.hl_api_url)
    state = load_state(config.state_path)

    # 游标钳制（昼夜切换衔接）：落后超 catchup_hours 的标的只从 N 小时前扫起。
    # cutoff 对齐到周期边界再回退一根（open_time 语义：> cutoff 才处理，多推不漏）。
    if catchup_hours is not None and catchup_hours > 0 and state.symbol_count > 0:
        cutoff_open = (
            (int(time.time() * 1000) - int(catchup_hours * 3_600_000))
            // INTERVAL_MS * INTERVAL_MS - INTERVAL_MS
        )
        clamped = state.clamp(cutoff_open)
        if clamped:
            print(f"[scan] 游标钳制: {clamped} 个标的落后超 {catchup_hours:g}h → "
                  f"从 {_fmt_ts(cutoff_open)} UTC 起扫（跳过更早积压）")

    symbols = resolve_symbols(config, client)
    mode = "DRY_RUN" if config.dry_run else "LIVE"
    print(f"[scan] 模式={mode} 标的={len(symbols)} state内已有={state.symbol_count}个标的")

    outcomes: list[SymbolOutcome] = []
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(_process_symbol, s, config, client, state): s for s in symbols
        }
        for fut in as_completed(futures):
            sym = futures[fut]
            try:
                outcome = fut.result()
                if outcome is not None:
                    outcomes.append(outcome)
            except HyperliquidError as exc:
                # 单标的失败（下架/无数据等）：记录不中断，该标的 state 不推进 → 下轮自动补
                failures.append(f"{sym}: {exc}")

    # 计数口径与推送一致：只统计推送白名单内的事件（FORMATION 后台记录不触发消息）
    total_events = sum(
        len([e for e in o.events if e.event_type in PUSHABLE_EVENT_TYPES])
        for o in outcomes
    )
    print(f"[scan] 有新K线的标的={len(outcomes)} 可推送事件={total_events} 单标的失败={len(failures)}")
    for f in failures:
        print(f"[warn] {f}")

    if total_events > 0:
        if config.dry_run:
            _print_outcomes(outcomes)
        else:
            # 铁律：先推送。失败抛异常 → 非零退出 → 不落盘 → 下轮重推
            send_scan_report(config, outcomes)

    if not config.dry_run:
        for o in outcomes:
            state.set(o.symbol, o.last_open, o.boxes, o.pools)
        save_state(config.state_path, state)
        print(f"[scan] state 已落盘: {config.state_path}")
    else:
        print("[scan] DRY_RUN: 未推送、未落盘")

    return 0
