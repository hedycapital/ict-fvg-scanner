"""扫描编排：窗口计算 → 并发拉数 → 多周期检测 → 过滤 → 推送 → 落盘。

双数据源：Hyperliquid HIP-3（"xyz:TSLA"）+ Binance TradFi 永续（"bn:TSLA"），
按 bn: 前缀路由 client；BinanceClient 输出 HL-schema 归一化 K 线，下游零感知。

双周期机制（config.timeframes，如 1h+4h）：
  - 标的为任务单元（非 (标的,周期) 双任务）：日线共享免跨任务协调；
    任一周期抛异常 → 整标的本轮缺席 → 两周期 state 都不推进 → 下轮重扫不重复推送。
  - 每周期独立游标/窗口/检测（state v4 按周期分桶），事件合并进评分推送管线
    （dataclasses.replace 打 ev.interval 标）。

窗口机制（宁重勿漏）：
  - 热启动：处理 open_time > state.last_candle_open_utc 的全部已收盘 K 线
    （cron 延迟/漏跑时窗口自动变宽，下轮补齐）；
  - 冷启动：全量重算但只推最新一根 K 线上的事件（防历史轰炸），
    state 以全量结果初始化，之后每轮自愈累积；
  - 钳制（--catchup-hours N）：游标落后超 N 小时则只从 N 小时前扫起，
    跳过停机期积压（昼夜切换时对方已推送）——盒子/池保留，
    检测上下文由窗口下限（min_analysis_window）保证完整；每周期独立 cutoff。

时序铁律：先推送后落盘——推送失败抛异常 → main 非零退出 → 不写 state →
下轮窗口含本轮 K 线自动重推。
"""

from __future__ import annotations

import datetime as dt
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace

from .binance_client import BinanceClient, BinanceError
from .config import AppConfig, load_config
from .fvg_detector import detect_fvg_events
from .hyperliquid_client import HyperliquidClient, HyperliquidError
from .liquidity_detector import detect_liquidity_events
from .models import (
    PUSHABLE_EVENT_TYPES,
    Box,
    Candle,
    Direction,
    EventType,
    FvgEvent,
    interval_to_ms,
    zone_status,
)
from .state import ScanState, load_state, save_state
from .symbols import resolve_symbols

MAX_WORKERS = 4        # 并发拉取线程（HL candleSnapshot / BN klines 权重较高，礼貌值防 429）

# 扫荡检测最短分析根数 = max(池有效期, MA 慢线) + 5 根余量：
# 保证有效 pending swing 必落在重算窗口内（配对不漏），且均线簇可判定。
_MIN_MA_SLOW = 60  # 与 liquidity_detector 默认 ma_slow 同步

# 日线顺大势标注（keyshotvv 纪律：日线多头排列回调低多 / 空头排列反弹高空）：
# 仅 pushable 含 SWEEP 的标的惰性拉取（每轮通常 0~5 个，请求量可忽略）。
_DAILY_INTERVAL = "1d"                              # HL/BN 均支持的日线周期
_DAILY_INTERVAL_MS = interval_to_ms(_DAILY_INTERVAL)
_DAILY_KLINE_LIMIT = 80         # MA60 + 当天进行中 1 根 + 余量
_DAILY_MA_FAST = 20             # 与 liquidity_detector 默认 ma_fast 同步
_DAILY_MA_SLOW = 60             # 与 liquidity_detector 默认 ma_slow 同步


def _min_analysis_window(config: AppConfig) -> int:
    return max(config.max_pool_age, _MIN_MA_SLOW) + 5


@dataclass(slots=True)
class IntervalResult:
    """单周期处理结果（state 写回原子单元）。"""

    interval: str
    last_open: int      # 本轮该周期最后处理的已收盘 K 线 open_time
    last_close: float   # 该周期最后已收盘 K 线收盘价
    boxes: list[Box]    # 检测结束时活跃 FVG 盒子（老→新）
    pools: list[Box]    # 检测结束时活跃流动性池（bottom==top=池价）


@dataclass(slots=True)
class SymbolOutcome:
    """单标的处理结果：双周期合并事件 + 推送成功后应写入 state 的各周期结果。"""

    symbol: str
    events: list[FvgEvent]   # 双周期合并（ev.interval 已打标），时间升序
    daily_trend: Direction | None  # 日线 MA20/MA60 排列（None=缠绕/数据不足/未拉取）
    ma20_dev_pct: float | None = None  # 日线收盘 vs 日线 MA20 偏离%（叛逃警示源）
    last_close: float = 0.0  # 现价参考 = last_open 最新的周期收盘价
    rounds: dict[str, IntervalResult] = field(default_factory=dict)  # tf → 结果


def _closed_candles(raw: list[dict], now_ms: int, interval_ms: int) -> list[Candle]:
    """只保留已收盘 K 线。

    K 线源（HL candleSnapshot / BN 归一化）均无 close_time 字段，由开盘时间 + 周期推导：
    t + interval_ms <= now 即已收盘（不依赖本地时钟猜周期）。
    """
    return [Candle.from_raw(k, interval_ms) for k in raw if int(k["t"]) + interval_ms <= now_ms]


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
    symbol: str, config: AppConfig, client,
) -> tuple[Direction | None, float | None]:
    """拉日线已收盘序列 → (MA20/MA60 排列, 收盘 vs MA20 偏离%)。

    仅 pushable 含 SWEEP 时调用（惰性，省请求）。偏离% 供展示层叛逃警示：
    排列滞后于价格（如空头排列但价格已站上 MA20）时提示信号依据存疑。
    """
    raw = client.get_klines(symbol, _DAILY_INTERVAL, _DAILY_KLINE_LIMIT,
                            interval_ms=_DAILY_INTERVAL_MS)
    daily = _closed_candles(raw, int(time.time() * 1000), _DAILY_INTERVAL_MS)
    if not daily:
        return None, None
    ma20 = sum(c.close for c in daily[-_DAILY_MA_FAST:]) / _DAILY_MA_FAST
    ma20_dev_pct = (daily[-1].close / ma20 - 1) * 100 if ma20 > 0 else None
    return _daily_alignment(daily, config.ma_cluster_tolerance), ma20_dev_pct


def _detect_round(
    symbol: str, tf: str, config: AppConfig, client,
    prev: tuple[int, list[Box], list[Box]] | None,
) -> tuple[IntervalResult, list[FvgEvent]] | None:
    """单周期一轮检测（冷/热启动分派）。None = 该周期本轮无新已收盘 K 线/数据不足。

    冷启动：全量重算，只推最新一根 K 线上的事件（防历史轰炸）；
    热启动：窗口重算，只推 prev_last_open 之后的事件（宁重勿漏）。
    """
    now_ms = int(time.time() * 1000)
    tf_ms = interval_to_ms(tf)

    if prev is None:
        # ── 冷启动 ────────────────────────────────────────────────────
        closed = _closed_candles(client.get_klines(symbol, tf, config.kline_limit_cold),
                                 now_ms, tf_ms)
        if len(closed) < 3:
            return None  # 根数不足：该周期缺席，不拖死其他周期
        current_open = closed[-1].open_time
        fvg = detect_fvg_events(closed, None, config.max_boxes, config.displacement_ratio)
        liq = detect_liquidity_events(
            closed, None, config.eq_tolerance, config.max_pool_age,
            ma_cluster_tolerance=config.ma_cluster_tolerance, interval_ms=tf_ms,
        )
        # 只推最新一根 K 线上的事件（防历史轰炸）
        tf_events = [e for e in (*fvg.events, *liq.events) if e.candle_open_time >= current_open]
        return IntervalResult(tf, current_open, closed[-1].close, fvg.boxes, liq.pools), tf_events

    # ── 热启动 ────────────────────────────────────────────────────────
    prev_last_open, prev_boxes, prev_pools = prev
    probe = _closed_candles(client.get_klines(symbol, tf, 2), now_ms, tf_ms)
    if not probe or probe[-1].open_time <= prev_last_open:
        return None  # 该周期无新已收盘 K 线

    current_open = probe[-1].open_time
    n_window = (current_open - prev_last_open) // tf_ms
    # +2 根参考（c1/c2）；下限保证扫荡检测的池配对与均线簇窗口完整
    need = min(max(n_window + 2, _min_analysis_window(config)), config.kline_limit_cold)
    closed = _closed_candles(client.get_klines(symbol, tf, need), now_ms, tf_ms)
    if len(closed) < 3:
        return None

    fvg = detect_fvg_events(closed, prev_boxes, config.max_boxes, config.displacement_ratio)
    liq = detect_liquidity_events(
        closed, prev_pools, config.eq_tolerance, config.max_pool_age,
        ma_cluster_tolerance=config.ma_cluster_tolerance, interval_ms=tf_ms,
    )
    tf_events = [e for e in (*fvg.events, *liq.events) if e.candle_open_time > prev_last_open]
    return IntervalResult(tf, current_open, closed[-1].close, fvg.boxes, liq.pools), tf_events


def _process_symbol(
    symbol: str,
    config: AppConfig,
    client,
    state: ScanState,
) -> SymbolOutcome | None:
    """处理单标的（遍历 config.timeframes，每周期独立游标/窗口/检测）。

    返回 None 表示所有周期均无新已收盘 K 线（本轮跳过）。
    任一周期数据可用即产出 outcome（rounds 只含有效周期）。
    """
    rounds: dict[str, IntervalResult] = {}
    events: list[FvgEvent] = []
    has_sweep = False

    for tf in config.timeframes:
        outcome = _detect_round(symbol, tf, config, client, state.get(symbol, tf))
        if outcome is None:
            continue
        interval_result, tf_events = outcome
        rounds[tf] = interval_result
        # 周期打标（检测器纯函数零周期假设；编排层合并前 replace 注入）
        events.extend(replace(e, interval=tf) for e in tf_events)
        has_sweep = has_sweep or any(
            e.event_type is EventType.SWEEP for e in tf_events
        )

    if not rounds:
        return None

    events.sort(key=lambda e: e.candle_open_time)
    # 日线惰性拉取：合并后 pushable 含 SWEEP 才拉一次（跨周期共享，恰一次请求）
    daily_trend, ma20_dev_pct = (_fetch_daily_trend(symbol, config, client)
                                 if has_sweep else (None, None))
    # 现价参考取 last_open 最新的周期收盘价（如 4h 已收盘而 1h 未收盘时用 4h）
    latest = max(rounds.values(), key=lambda r: r.last_open)
    return SymbolOutcome(
        symbol=symbol, events=events, daily_trend=daily_trend,
        ma20_dev_pct=ma20_dev_pct, last_close=latest.last_close, rounds=rounds,
    )


def _fmt_ts(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%m-%d %H:%M")


def _print_outcomes(outcomes: list[SymbolOutcome]) -> None:
    """DRY_RUN 输出：窗口诊断 + 事件明细（非白名单事件标注不推送；🕐 周期标注）。"""
    from .notifier import _trend_tag  # 延迟导入避免循环依赖（同 run_scan 模式）；文案单一来源

    for o in outcomes:
        n_boxes = sum(len(r.boxes) for r in o.rounds.values())
        n_pools = sum(len(r.pools) for r in o.rounds.values())
        last_open = max(r.last_open for r in o.rounds.values())
        rounds_label = "/".join(o.rounds)
        print(f"\n[{o.symbol}] 现价 {o.last_close:g}，事件 {len(o.events)} 条，"
              f"周期 {rounds_label}，最后处理 K 线 {_fmt_ts(last_open)} UTC，"
              f"活跃盒子 {n_boxes} 个 / 活跃池 {n_pools} 个")
        for ev in o.events:
            b = ev.box
            note = "" if ev.event_type in PUSHABLE_EVENT_TYPES else "（不推送）"
            tf = f" 🕐{ev.interval}" if ev.interval else ""
            ma = " ⚡均线簇" if ev.ma_cluster else ""
            tag = (_trend_tag(ev, o.ma20_dev_pct)
                   if ev.event_type is EventType.SWEEP else "")  # 排列标注仅 SWEEP 行
            status = f" [{zone_status(ev, o.last_close).value}]"  # 入场时机状态（展示层语义）
            print(f"  {ev.event_type.value:<10} {b.direction.value} "
                  f"[{b.bottom:g}, {b.top:g}]{tf}{ma}{tag}{status} @ {_fmt_ts(ev.candle_open_time)} UTC{note}")


def _dump_bn_universe(bn_client: BinanceClient, symbols: list[str]) -> None:
    """DRY_RUN 首轮辅助：打印 BN 域中未入 ranking.SECTOR_MAP 的 base 清单（补典用）。"""
    from .ranking import SECTOR_MAP  # 延迟导入避免循环依赖

    missing = sorted({
        s.partition(":")[2] for s in symbols
        if s.startswith("bn:") and s.partition(":")[2] not in SECTOR_MAP
    })
    if missing:
        print(f"[dump] BN 未入板块字典 base（人工确认后补进 ranking.SECTOR_MAP，"
              f"未补录落 other 兜底）: {', '.join(missing)}")


def run_scan(catchup_hours: float | None = None) -> int:
    from .notifier import send_scan_report

    config = load_config()
    hl_client = HyperliquidClient(api_url=config.hl_api_url)
    bn_client = BinanceClient(api_url=config.bn_api_url)
    state = load_state(config.state_path)

    # 游标钳制（昼夜切换衔接）：落后超 catchup_hours 的单元只从 N 小时前扫起。
    # 每周期独立 cutoff（对齐自身周期边界再回退一根；open_time 语义：> cutoff 才处理）。
    if catchup_hours is not None and catchup_hours > 0 and state.unit_count > 0:
        now_ms = int(time.time() * 1000)
        cutoffs = {}
        for tf in config.timeframes:
            tf_ms = interval_to_ms(tf)
            # 对齐自身周期边界再回退一根（open_time 语义：> cutoff 才处理，多推不漏）
            cutoffs[tf] = (now_ms - int(catchup_hours * 3_600_000)) // tf_ms * tf_ms - tf_ms
        clamped = state.clamp(cutoffs)
        if clamped:
            print(f"[scan] 游标钳制: {clamped} 个(标的,周期)单元落后超 {catchup_hours:g}h → "
                  f"从 {_fmt_ts(min(cutoffs.values()))} UTC 起扫（跳过更早积压）")

    symbols = resolve_symbols(config, hl_client, bn_client)
    mode = "DRY_RUN" if config.dry_run else "LIVE"
    print(f"[scan] 模式={mode} 周期={'+'.join(config.timeframes)} "
          f"标的={len(symbols)} state内已有={state.symbol_count}个标的")

    if config.dry_run:
        _dump_bn_universe(bn_client, symbols)

    def client_of(symbol: str):
        """按 canonical 前缀路由数据源（bn: → Binance，否则 Hyperliquid）。"""
        return bn_client if symbol.startswith("bn:") else hl_client

    outcomes: list[SymbolOutcome] = []
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(_process_symbol, s, config, client_of(s), state): s for s in symbols
        }
        for fut in as_completed(futures):
            sym = futures[fut]
            try:
                outcome = fut.result()
                if outcome is not None:
                    outcomes.append(outcome)
            except (HyperliquidError, BinanceError) as exc:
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

    pushed_refs: list[tuple[str, str, int]] = []  # 推送成功行 refs（冷却游标写回依据）
    if total_events > 0:
        if config.dry_run:
            _print_outcomes(outcomes)
        else:
            # 铁律：先推送。失败抛异常 → 非零退出 → 不落盘 → 下轮重推
            # 冷却游标入参：同标的同周期推送窗（周期×PUSH_COOLDOWN_FACTOR）内不重复占行
            cooldowns = {
                (s, tf): pushed
                for s in symbols
                for tf in config.timeframes
                if (pushed := state.get_pushed(s, tf)) is not None
            }
            pushed_refs = send_scan_report(config, outcomes, cooldowns)

    if not config.dry_run:
        pushed_map = {(s, tf): t for s, tf, t in pushed_refs}
        for o in outcomes:
            for tf, r in o.rounds.items():  # 每周期独立写回（rounds 为原子单元）
                state.set(o.symbol, tf, r.last_open, r.boxes, r.pools,
                          last_pushed_open=pushed_map.get((o.symbol, tf)))
        save_state(config.state_path, state)
        print(f"[scan] state 已落盘: {config.state_path}")
    else:
        print("[scan] DRY_RUN: 未推送、未落盘")

    # 可视化仪表盘：全量标的/事件快照（含 TG 四重门槛滤除部分），浏览器固定标签页即看
    from .dashboard import render_dashboard  # 延迟导入避免循环依赖（同 send_scan_report 模式）
    volumes: dict[str, float] = {}   # 24h 成交额（仪表盘排序列）；失败降级 → 量列留空
    try:
        volumes.update({n: v for n, v, _ in hl_client.get_dex_markets(config.hip3_dex)})
        volumes.update({f"bn:{base}": v for base, _, v in bn_client.get_tradfi_markets()})
    except (HyperliquidError, BinanceError) as exc:
        print(f"[warn] 成交额拉取失败（仪表盘排序列降级）: {exc}")
    dash = render_dashboard(outcomes, state, config, pushed_refs,
                            config.state_path.parent / "dashboard.html", volumes)
    print(f"[scan] 仪表盘已生成: {dash}")

    return 0
