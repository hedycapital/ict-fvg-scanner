"""Telegram 推送：HTML 消息、4000 字符分片、3 次重试。

时序契约（与 scanner 约定）：send_scan_report 失败必须抛异常，
调用方以此决定是否落盘（先推送后落盘，宁重勿漏）。

版式契约（v6.1：双周期独立雷达，仅高优狙击区）：

  块1 头部（统计口径 = 高优信号 = 达标代表行数）：
    📡 ICT 流动性雷达 · YYYY-MM-DD HH:MM (GMT+X) · N 高优信号
    过滤口径：S/A 级 · 顺日线排列 · SWEEP · 可入场（区间内/逼近） · 1H & 4H 独立雷达 [i/N]
  续块头部：📡 ICT 流动性雷达（续）[i/N]

  🔥 【高优狙击区】（S/A 级 · 顺日线排列）——每标的每周期 1 行代表事件，
  两周期为两套独立触发（1H 出了推 1H / 4H 出了推 4H，各自成立，互不依赖）：
      ▸ 名称 🕐4h 独立狙击 📊TV · 触发价（现 现价 | ±X.X%）
        └ 色标 动作方向 | ✅排列标注[ ⚡均线簇] | 状态标签 · 时间 (Xm/Xh前)
        [📌 FVG 🟢/🔴 [bottom~top] · 缺口在现价下方/上方 X.X% / 现价位于区间内
         ——该周期距现价最近的活跃缺口（基差环境下合约自身价格结构锚点）]
        [同标的 1H/4H 双行同向 → 追加 🔗 同向高周期共振（纯加分展示，非门槛）]

  同周期去重冷却：同标的同周期 推送冷却 = 周期时长 × PUSH_COOLDOWN_FACTOR
  （1h→120min / 4h→480min）内不重复占行（防连续轮次刷屏）；冷却游标由
  scanner 在推送成功后落盘（失败不落 → 下轮重推，宁重勿漏语义兼容）。

  四重门槛（S/A 级 + 顺日线排列 + SWEEP + 可入场）对每行独立判定，
  全不达标 → 返回空列表（不发消息）。事件时间：HH:MM (Xm前) / 跨日 MM-DD HH:MM (Xh前)。
  评分 / 时效过滤纯展示层（ranking.py），检测与补账数据流零改动；
  板块分组仅作共振评分上下文（SectorContext），不再渲染板块区。
"""

from __future__ import annotations

import datetime as dt
import html
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

from .config import AppConfig
from .models import (
    PUSHABLE_EVENT_TYPES, Box, Direction, EventType, FvgEvent, ZoneStatus,
    interval_to_ms, ref_price, zone_status,
)
from .ranking import (
    SECTOR_ORDER,
    SectorContext,
    SweepRef,
    grade,
    is_stale,
    pick_representative,
    score_event,
    sector_of,
)
from .scanner import SymbolOutcome
from .symbols import is_binance

# 同周期推送冷却倍数：冷却窗 = 周期时长 × 2（1h→120min / 4h→480min）。
# 语义 = "同标的同周期 2 根 K 线内不重复占行"——独立周期并行监控下的防刷屏频控，
# 不影响检测与 state 推进（仅展示层占行抑制，事件照常入检测管线）。
PUSH_COOLDOWN_FACTOR = 2

TELEGRAM_LIMIT = 4000      # 官方上限 4096，留余量
MAX_ATTEMPTS = 3
_RETRY_BACKOFF = (2.0, 4.0, 8.0)

# 事件类型 → (图标, 动作词)：动作词为行内核心语义（图标部分已被方向色标取代，保留备用）：
#   回补 = 价格实际触及缺口（形成仅后台记录不推送）
#   扫荡 = 流动性被猎取 + 信号蜡烛确认（keyshotvv 策略核心反转前兆）
_EVENT_TAG = {
    EventType.MITIGATION: ("🎯", "回补"),
    EventType.SWEEP: ("🔥", "扫荡"),
}
# (事件类型, 缺口方向) → (方向色标, 方向词)：语义按事件类型分派，消除"BULL=做多"歧义——
#   MITIGATION 的 direction = 缺口侧别：BULL 缺口在价格下方 → 回补 = 价格回踩下方多头需求区
#   SWEEP 的 direction = 预期交易方向：扫 EQL（BULL）看涨 / 扫 EQH（BEAR）看跌
_DIR_TAG = {
    (EventType.MITIGATION, Direction.BULL): ("🟢", "多头区"),
    (EventType.MITIGATION, Direction.BEAR): ("🔴", "空头区"),
    (EventType.SWEEP, Direction.BULL): ("🟢", "做多"),
    (EventType.SWEEP, Direction.BEAR): ("🔴", "做空"),
}

_CHUNK_BUDGET = TELEGRAM_LIMIT - 200  # 预留头部（首块全头约 120 字符）+ 余量


def market_url(symbol: str) -> str:
    """标的 → 交易页链接：bn: → Binance 合约页；否则 Hyperliquid。

    HL 前端路由与 candleSnapshot 的 coin 标识一致（{dex}:{asset} 冒号分隔，已实测验证），
    无需转换，直接拼接。BN 路由 = base + "USDT"（canonical bn:{base} 不携带 quote，
    按 TradFi 永续当前全部 USDT 计价的假设拼接；个别不匹配标的链接失准属展示层瑕疵，
    不阻塞推送）。
    """
    if is_binance(symbol):
        return f"https://www.binance.com/en/futures/{symbol.partition(':')[2]}USDT"
    return f"https://app.hyperliquid.xyz/trade/{quote(symbol, safe=':')}"


def tv_chart_symbol(coin: str) -> str:
    """标的 → TradingView 交易所符号。

    bn: → "BINANCE:TSLAUSDT.P"（BN 永续 TV 收录 = 交易所名 BINANCE + quote + .P 后缀，
    quote 假设同 market_url）；HIP-3："xyz:TSLA" → "HIP3XYZ:TSLAUSDC.P"
    （TV 收录规则已实测验证：HIP3 + dex大写 为交易所名；仅 Trade[XYZ] 被收录）。
    """
    if is_binance(coin):
        return f"BINANCE:{coin.partition(':')[2]}USDT.P"
    dex, _, asset = coin.partition(":")
    return f"HIP3{dex.upper()}:{asset}USDC.P"


def tv_chart_url(coin: str) -> str:
    return f"https://www.tradingview.com/chart/?symbol={quote(tv_chart_symbol(coin), safe='')}"


def _fmt_time_age(ms: int, tz: dt.tzinfo, now: dt.datetime, today: str = "") -> str:
    """事件时间 + 相对陈旧度：HH:MM (Xm前)；跨日 MM-DD HH:MM (Xh前)。

    可展示事件必 ≤12h（is_stale 过滤），(X前) 已表达陈旧度——⏳ 补推标注退役。
    """
    t = dt.datetime.fromtimestamp(ms / 1000, tz)
    s = t.strftime("%H:%M")
    if today and t.strftime("%m-%d") != today:
        s = t.strftime("%m-%d ") + s
    age_min = (now - t).total_seconds() / 60
    if age_min < 60:
        s += f" ({int(age_min)}m前)"
    else:
        s += f" ({int(age_min // 60)}h前)"
    return s


def _fmt_price(v: float) -> str:
    return f"{v:g}"


def _trend_tag(ev: FvgEvent, ma20_dev_pct: float | None = None) -> str:
    """高优区日线排列标注（门槛已保证顺日线排列：daily_trend is box.direction）。

    输出 ✅多头/空头排列；价格叛逃警示：信号方向与价格相对日线 MA20 位置矛盾
    （做空站上 MA20 / 做多跌破 MA20）→ 追加标注——排列滞后于价格
    （金叉/死叉在途）时提示依据存疑。
    """
    base = " ✅多头排列" if ev.box.direction is Direction.BULL else " ✅空头排列"
    if ma20_dev_pct is not None:
        if ev.box.direction is Direction.BEAR and ma20_dev_pct > 0:
            return base + " ⚠️价格在MA20上方"
        if ev.box.direction is Direction.BULL and ma20_dev_pct < 0:
            return base + " ⚠️价格在MA20下方"
    return base


def _display_name(symbol: str) -> str:
    return html.escape(symbol.partition(":")[2] or symbol)


def _dev_pct(outcome: SymbolOutcome, ev: FvgEvent) -> float:
    """现价偏离度 %：最新收盘 vs 事件触发边。"""
    ref = ref_price(ev)
    return (outcome.last_close - ref) / ref * 100


def _box_dist(p: float, b) -> float:
    """现价到缺口区间最近边缘的距离（占比；区间内 → 0）。

    基准 = 缺口边缘（与 zone_status 口径一致）：p 在下方 → 距 top 的涨幅需求；
    p 在上方 → 距 bottom 的跌幅需求；b.bottom ≤ 0 防除零（防御性降级）。
    """
    if b.bottom <= 0:
        return float("inf")
    if b.bottom <= p <= b.top:
        return 0.0
    if p > b.top:
        return (p - b.top) / b.top
    return (b.bottom - p) / b.bottom


def _fvg_note(outcome: SymbolOutcome, ev: FvgEvent) -> str:
    """📌 FVG 缺口定位行：该周期距现价最近的活跃缺口 + 现价距离。

    语义：合约市场与现货/股价存在基差，单看触发价/现价无法对照外部行情——
    缺口区间给出合约自身的价格结构锚点（现价距回补目标多远）。取
    rounds[ev.interval].boxes（该周期自己的缺口，与独立周期语义一致）中
    距离最小者；无周期结果/无缺口 → 空串（诚实降级不渲染）。
    """
    round_ = outcome.rounds.get(ev.interval)
    if round_ is None or not round_.boxes:
        return ""
    p = outcome.last_close
    best = min(round_.boxes, key=lambda b: _box_dist(p, b))
    color = "🟢" if best.direction is Direction.BULL else "🔴"
    span = f"[{_fmt_price(best.bottom)}~{_fmt_price(best.top)}]"
    d = _box_dist(p, best)
    if d <= 0:
        pos = "现价位于区间内"
    elif p > best.top:
        pos = f"缺口在现价下方 {d * 100:.1f}%"
    else:
        pos = f"缺口在现价上方 {d * 100:.1f}%"
    return f"\n  └ 📌 FVG {color} {span} · {pos}"


def _hero_pair(
    outcome: SymbolOutcome, ev: FvgEvent, tz: dt.tzinfo, now: dt.datetime, today: str,
    resonant: bool = False,
) -> list[str]:
    """高优区标的行组：▸ 概览行 + └ 要素子行 [+ 📌 FVG 缺口定位行]。

    ▸ 行带 🕐{ev.interval} 独立狙击 标注（周期独立触发语义，单行转发自解释；
    空串=未打标 → 不显示）。resonant=True → └ 行尾追加同向高周期共振标注。
    第三行 📌 FVG：该周期距现价最近的活跃缺口区间与距离（无缺口不渲染）。
    """
    name = _display_name(outcome.symbol)
    hl = market_url(outcome.symbol)
    tv = tv_chart_url(outcome.symbol)
    _, action = _EVENT_TAG[ev.event_type]
    color, word = _DIR_TAG[(ev.event_type, ev.box.direction)]
    trend = _trend_tag(ev, outcome.ma20_dev_pct)
    ma = " ⚡均线簇" if ev.ma_cluster else ""
    status = zone_status(ev, outcome.last_close).value
    tf_tag = f" 🕐{ev.interval} 独立狙击" if ev.interval else ""
    head = (
        f'▸ <b><a href="{hl}">{name}</a></b>{tf_tag} <a href="{tv}">📊TV</a>'
        f' · <code>{_fmt_price(ref_price(ev))}</code>'
        f'（现 <code>{_fmt_price(outcome.last_close)}</code> | {_dev_pct(outcome, ev):+.1f}%）'
    )
    resonance = " · 🔗 同向高周期共振" if resonant else ""
    sub = (
        f"  └ {color} <b>{action}</b>{word}{trend}{ma}"
        f" | {status}"
        f" · {_fmt_time_age(ev.candle_open_time, tz, now, today)}{resonance}"
    )
    lines = [head, sub]
    fvg = _fvg_note(outcome, ev)
    if fvg:
        lines.append(fvg)
    return lines


def build_report(
    outcomes: list[SymbolOutcome],
    tz: dt.tzinfo | None = None,
    now: dt.datetime | None = None,
    cooldowns: dict[tuple[str, str], int] | None = None,
) -> tuple[list[str], list[tuple[str, str, int]]]:
    """构建消息块 + 推送 refs（每块 ≤ 4000 字符）：仅高优狙击区。

    tz：推送显示时区；None → Asia/Shanghai。CI runner 系统时区恒为 UTC，
    显式时区消除与用户本地时间的恒定 8 小时偏差。
    now：注入当前时刻（aware datetime，须与 tz 同区）；None → 真实时钟。
    测试确定性关键——不注入则远古 fixture 全部被 12h 时效规则折叠。
    cooldowns：(symbol, interval) → 上次推送事件 open_time（state 冷却游标），
    同标的同周期冷却窗内不重复占行（防刷屏；None = 无冷却，测试/DRY_RUN 默认）。

    返回 (blocks, pushed_refs)：pushed_refs = 实际入选行 [(symbol, interval,
    事件 open_time)]，供 scanner 推送成功后写冷却游标（先推送后落盘铁律）。
    全轮无达标行 → ([], [])（不发消息、不推进冷却游标）。
    """
    if tz is None:
        tz = ZoneInfo("Asia/Shanghai")
    if now is None:
        now = dt.datetime.now(tz)
    now_ms = int(now.timestamp() * 1000)
    today = now.strftime("%m-%d")

    # ── 1. 白名单 + 时效过滤 ──────────────────────────────────────────────────
    entries: list[tuple[SymbolOutcome, list[FvgEvent]]] = []
    for o in outcomes:
        fresh = [
            e for e in o.events
            if e.event_type in PUSHABLE_EVENT_TYPES
            and not is_stale(e, o.last_close, now_ms)
        ]
        if fresh:
            entries.append((o, fresh))

    # ── 2. 板块分组（共振上下文计算单元——评分依赖板块内 SWEEP 共振，不渲染板块区） ──
    by_sector: dict[str, list[tuple[SymbolOutcome, list[FvgEvent]]]] = {}
    for o, fresh in entries:
        by_sector.setdefault(sector_of(o.symbol), []).append((o, fresh))

    # ── 3. 每板块：共振上下文 → 评分 → 每周期代表事件（评分降序 + 冷却频控） ──
    # 事件先按 ev.interval 分组再各组选代表：两周期为两套独立触发，各留 1 行
    # （最多 2 行），周期内取最高分（防同标的刷分语义按周期收窄）；
    # 未打标事件（interval=""）自然聚成单组。
    hero_rows: list[tuple[int, SymbolOutcome, FvgEvent]] = []
    for key, _, _ in SECTOR_ORDER:
        group = by_sector.get(key)
        if not group:
            continue
        # 共振上下文：板块内全部新鲜 SWEEP（评分用）+ 有新鲜事件标的数（广度分母）
        sweeps: list[SweepRef] = []
        for o, fresh in group:
            sweeps.extend(
                SweepRef(o.symbol, e.box.direction, e.candle_open_time)
                for e in fresh if e.event_type is EventType.SWEEP
            )
        ctx = SectorContext(tuple(sweeps), len(group))
        for o, fresh in group:
            by_tf: dict[str, list[FvgEvent]] = {}
            for e in fresh:
                by_tf.setdefault(e.interval, []).append(e)
            for tf, tf_events in by_tf.items():
                scored = [(e, score_event(e, o, ctx)) for e in tf_events]
                rep = pick_representative(scored)
                if rep is None:
                    continue
                rep_ev = rep[0]
                last_pushed = (cooldowns or {}).get((o.symbol, tf))
                if (last_pushed is not None
                        and rep_ev.candle_open_time - last_pushed
                        < interval_to_ms(tf) * PUSH_COOLDOWN_FACTOR):
                    continue  # 同标的同周期冷却窗内：不重复占行（防刷屏）
                hero_rows.append((rep[1], o, rep_ev))
    hero_rows.sort(key=lambda r: (r[0], r[2].candle_open_time), reverse=True)

    # ── 4. 高优狙击区门槛（每行独立判定）：S/A 级 且 顺日线排列 且 SWEEP 且可入场 ──
    # 可入场 = IN_ZONE/NEAR：AWAY（错过盈亏比）/ BREAK（扫荡失败）无狙击价值 → 拦截
    hero_filtered = [
        (score, o, ev) for score, o, ev in hero_rows
        if grade(score) in ("S", "A")
        and o.daily_trend is not None and o.daily_trend is ev.box.direction
        and ev.event_type is EventType.SWEEP
        and zone_status(ev, o.last_close) in (ZoneStatus.IN_ZONE, ZoneStatus.NEAR)
    ]
    if not hero_filtered:
        return [], []  # 全轮无达标狙击行：不发空消息、不推进冷却游标

    # 推送 refs：冷却游标落盘依据（先推送后落盘——send_scan_report 失败即抛，
    # scanner 不写 state，refs 随之作废，下轮重推）
    pushed_refs = [(o.symbol, ev.interval, ev.candle_open_time)
                   for _, o, ev in hero_filtered]

    # ── 4.5 同向高周期共振标注（纯加分展示，非门槛）─────────────────────────
    # 同标的 1H/4H 双行均入选且方向一致 → 撞车撞向，顺手提示共振加分项
    by_sym: dict[str, list[FvgEvent]] = {}
    for _, o, ev in hero_filtered:
        by_sym.setdefault(o.symbol, []).append(ev)
    resonant_symbols = {
        sym for sym, evs in by_sym.items()
        if len(evs) == 2 and evs[0].box.direction is evs[1].box.direction
    }

    # ── 5. 渲染单元（分片原子粒度：段头与首行绑定防孤立，后续逐行/逐对） ──────
    # (文本, gap)：gap=True 表示与下一单元之间留空行（段落分组），False 紧凑单换行
    pairs = ["\n".join(_hero_pair(o, ev, tz, now, today,
                                  resonant=o.symbol in resonant_symbols))
             for _, o, ev in hero_filtered]
    units: list[tuple[str, bool]] = [
        ("🔥 <b>【高优狙击区】</b>（S/A 级 · 顺日线排列）\n" + pairs[0], False)
    ]
    units.extend((p, False) for p in pairs[1:])

    # ── 6. 贪心分片（单元原子追加）→ 块头 [i/N] ──────────────────────────────
    chunks: list[list[tuple[str, bool]]] = []
    current: list[tuple[str, bool]] = []
    size = 0
    for unit in units:
        cost = len(unit[0]) + (2 if unit[1] else 1)  # 分隔符成本（末单元多算 1~2 字符安全余量）
        if current and size + cost > _CHUNK_BUDGET:
            chunks.append(current)
            current, size = [], 0
        current.append(unit)
        size += cost
    chunks.append(current)

    tz_label = f"GMT{now.utcoffset().total_seconds() / 3600:+g}"
    first_header = (
        f"📡 <b>ICT 流动性雷达</b> · {now.strftime('%Y-%m-%d %H:%M')} ({tz_label})"
        f" · {len(hero_filtered)} 高优信号\n"
        "过滤口径：S/A 级 · 顺日线排列 · SWEEP · 可入场（区间内/逼近）"
        " · 1H & 4H 独立雷达"
    )
    cont_header = "📡 <b>ICT 流动性雷达</b>（续）"
    blocks: list[str] = []
    n = len(chunks)
    for i, chunk in enumerate(chunks, 1):
        # 首块进度标号接在过滤口径行后（空格分隔）；续块紧贴（续）（模板契约）
        head = (f"{first_header} [{i}/{n}]" if i == 1
                else f"{cont_header}[{i}/{n}]")
        body = ""
        for k, (text, gap) in enumerate(chunk):
            body += text
            if k < len(chunk) - 1:
                body += "\n\n" if gap else "\n"
        blocks.append(head + "\n\n" + body)
    return blocks, pushed_refs


def build_blocks(
    outcomes: list[SymbolOutcome],
    tz: dt.tzinfo | None = None,
    now: dt.datetime | None = None,
    cooldowns: dict[tuple[str, str], int] | None = None,
) -> list[str]:
    """消息块渲染（测试/DRY_RUN 入口）：返回 blocks，丢弃 pushed_refs。

    生产路径走 build_report（refs 供冷却游标落盘）。
    """
    return build_report(outcomes, tz, now, cooldowns)[0]


def _send_message(token: str, chat_id: str, text: str) -> None:
    """单条消息发送，3 次指数退避重试，全部失败抛异常。"""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    last_err: Exception | None = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code == 200:
                return
            last_err = RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        except requests.RequestException as exc:
            last_err = exc
        if attempt < MAX_ATTEMPTS - 1:
            time.sleep(_RETRY_BACKOFF[attempt])
    raise RuntimeError(f"Telegram 推送失败（已重试 {MAX_ATTEMPTS} 次）: {last_err}")


def send_scan_report(
    config: AppConfig,
    outcomes: list[SymbolOutcome],
    cooldowns: dict[tuple[str, str], int] | None = None,
) -> list[tuple[str, str, int]]:
    """推送高优狙击区，返回实际推送行的 refs [(symbol, interval, open_time)]。

    cooldowns：(symbol, interval) → 上次推送事件 open_time（state 冷却游标），
    冷却窗内同标的同周期不重复占行。任一分片失败即抛异常
    （scanner 依赖此决定是否落盘——失败不落盘 → refs 作废，下轮重推）。
    """
    blocks, pushed_refs = build_report(outcomes, ZoneInfo(config.timezone),
                                       cooldowns=cooldowns)
    if not blocks:
        print("[notify] 无达标高优信号，跳过推送")
        return []
    for i, block in enumerate(blocks, 1):
        _send_message(config.telegram_bot_token, config.telegram_chat_id, block)
        print(f"[notify] 分片 {i}/{len(blocks)} 已发送")
    return pushed_refs
