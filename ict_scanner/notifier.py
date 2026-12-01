"""Telegram 推送：HTML 消息、4000 字符分片、3 次重试。

时序契约（与 scanner 约定）：send_scan_report 失败必须抛异常，
调用方以此决定是否落盘（先推送后落盘，宁重勿漏）。

版式契约（v4：共振评分 + 状态标签 + 板块联动 + 时效折叠）：

  块1 头部（统计口径 = 新鲜事件）：
    📡 ICT 流动性雷达 · YYYY-MM-DD HH:MM (GMT+X) · N 标的 · M 事件
    过滤口径：近 12h · 偏离≤3% · 高优=顺日线排列共振≥60分 [i/N]
  续块头部：📡 ICT 流动性雷达（续）[i/N]

  🔥 【高优狙击区】（S/A 级 · 顺日线排列）——每标的 1 行代表事件，评分降序：
      ▸ 名称 📊TV · 触发价（现 现价 | ±X.X%）
        └ 色标 动作方向 | 日线排列标注[ ⚡均线簇] | 状态标签 · 时间 (Xm/Xh前)
      无 S 级/A 级且顺日线排列且可入场（贴池/逼近）的标的 → 整段省略

  ────────────────────
  📦 【板块联动监控】——SECTOR_ORDER 序，仅含有新鲜事件的板块：
      图标 板块名（X/Y 偏多空 · 共振度）    ← 各标的代表事件方向分布
      ├ 名称 (现价)：色标 动作方向 触发价[ ⚡][ 日线标注] | 状态 (±X.X%) · 时间 [折叠 K 条]
      └ 名称：[折叠 K 条]                   ← 全部事件陈旧的标的整行折叠

  事件时间：HH:MM (Xm前) / 跨日 MM-DD HH:MM (Xh前)；⏳ 补推标注退役
  （可展示事件必 ≤12h，(X前) 已表达陈旧度，双标注冗余）。
  评分 / 折叠 / 时效过滤纯展示层（ranking.py），检测与补账数据流零改动。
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
    PUSHABLE_EVENT_TYPES, Direction, EventType, FvgEvent, ZoneStatus, ref_price, zone_status,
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
    sector_sentiment,
)
from .scanner import SymbolOutcome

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


def hyperliquid_url(coin: str) -> str:
    """HIP-3 标的 → Hyperliquid 交易页："xyz:TSLA" → app.hyperliquid.xyz/trade/xyz:TSLA。

    HL 前端路由与 candleSnapshot 的 coin 标识一致（{dex}:{asset} 冒号分隔，已实测验证），
    无需转换，直接拼接。
    """
    return f"https://app.hyperliquid.xyz/trade/{quote(coin, safe=':')}"


def tv_chart_symbol(coin: str) -> str:
    """HIP-3 标的 → TradingView 交易所符号："xyz:TSLA" → "HIP3XYZ:TSLAUSDC.P"。

    TV 收录规则（已实测验证）：HIP3 + dex大写 为交易所名，合约后缀 USDC.P。
    仅 Trade[XYZ]（xyz dex）被 TV 收录；其他 dex 无对应图表。
    """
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


def _fmt_range(bottom: float, top: float) -> str:
    """价格区间等宽高亮：池（bottom==top）显示单价位，缺口显示区间。"""
    if bottom == top:
        return _fmt_price(bottom)
    return f"{_fmt_price(bottom)}–{_fmt_price(top)}"


def _trend_tag(trend: Direction | None, ev: FvgEvent, ma20_dev_pct: float | None = None) -> str:
    """日线排列标注：排列方向 vs SWEEP 预期交易方向（box.direction）。

    语义为均线排列（日线 MA20 vs MA60），非价格位置：同向 → ✅多头/空头排列，
    反向 → ⚠️逆日线排列，None → ➖缠绕（缠绕/数据不足诚实降级）。
    价格叛逃警示：信号方向与价格相对日线 MA20 位置矛盾（做空站上 MA20 /
    做多跌破 MA20）→ 追加标注——排列滞后于价格（金叉/死叉在途）时提示依据存疑。
    """
    if trend is None:
        return " ➖缠绕"
    if trend is ev.box.direction:
        base = " ✅多头排列" if trend is Direction.BULL else " ✅空头排列"
    else:
        base = " ⚠️逆日线排列"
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


def _hero_pair(
    outcome: SymbolOutcome, ev: FvgEvent, tz: dt.tzinfo, now: dt.datetime, today: str,
) -> list[str]:
    """高优区标的行对：▸ 概览行 + └ 要素子行。"""
    name = _display_name(outcome.symbol)
    hl = hyperliquid_url(outcome.symbol)
    tv = tv_chart_url(outcome.symbol)
    _, action = _EVENT_TAG[ev.event_type]
    color, word = _DIR_TAG[(ev.event_type, ev.box.direction)]
    trend = (_trend_tag(outcome.daily_trend, ev, outcome.ma20_dev_pct)
             if ev.event_type is EventType.SWEEP else "")
    ma = " ⚡均线簇" if ev.ma_cluster else ""
    status = zone_status(ev, outcome.last_close).value
    head = (
        f'▸ <b><a href="{hl}">{name}</a></b> <a href="{tv}">📊TV</a>'
        f' · <code>{_fmt_price(ref_price(ev))}</code>'
        f'（现 <code>{_fmt_price(outcome.last_close)}</code> | {_dev_pct(outcome, ev):+.1f}%）'
    )
    sub = (
        f"  └ {color} <b>{action}</b>{word}{trend}{ma}"
        f" | {status}"
        f" · {_fmt_time_age(ev.candle_open_time, tz, now, today)}"
    )
    return [head, sub]


def _sector_row(
    outcome: SymbolOutcome,
    ev: FvgEvent,
    hidden: int,
    tz: dt.tzinfo,
    now: dt.datetime,
    today: str,
) -> str:
    """板块区标的行（不含树状缩进前缀）：
    名称 (现价)：色标 动作方向 触发价 | 标注 | 状态 (偏离%) · 时间 [折叠]。"""
    name = _display_name(outcome.symbol)
    hl = hyperliquid_url(outcome.symbol)
    _, action = _EVENT_TAG[ev.event_type]
    color, word = _DIR_TAG[(ev.event_type, ev.box.direction)]
    trend = (_trend_tag(outcome.daily_trend, ev, outcome.ma20_dev_pct)
             if ev.event_type is EventType.SWEEP else "")
    ma = " ⚡" if ev.ma_cluster else ""
    status = zone_status(ev, outcome.last_close).value
    hid = f" [折叠 {hidden} 条]" if hidden > 0 else ""
    annot = f"{ma}{trend}"
    mid = f" |{annot} |" if annot else " |"
    price = _fmt_range(ev.box.bottom, ev.box.top)
    return (
        f'<b><a href="{hl}">{name}</a></b>'
        f' (<code>{_fmt_price(outcome.last_close)}</code>)：'
        f"{color} <b>{action}</b>{word} <code>{price}</code>{mid}"
        f" {status} ({_dev_pct(outcome, ev):+.1f}%)"
        f" · {_fmt_time_age(ev.candle_open_time, tz, now, today)}{hid}"
    )


def build_blocks(
    outcomes: list[SymbolOutcome],
    tz: dt.tzinfo | None = None,
    now: dt.datetime | None = None,
) -> list[str]:
    """构建消息块（每块 ≤ 4000 字符）：高优区 + 板块段，标的代表事件为最小展示单元。

    tz：推送显示时区；None → Asia/Shanghai。CI runner 系统时区恒为 UTC，
    显式时区消除与用户本地时间的恒定 8 小时偏差。
    now：注入当前时刻（aware datetime，须与 tz 同区）；None → 真实时钟。
    测试确定性关键——不注入则远古 fixture 全部被 12h 时效规则折叠。

    无新鲜可推送事件 → 返回空列表（不发消息）。
    """
    if tz is None:
        tz = ZoneInfo("Asia/Shanghai")
    if now is None:
        now = dt.datetime.now(tz)
    now_ms = int(now.timestamp() * 1000)
    today = now.strftime("%m-%d")

    # ── 1. 白名单 + 时效过滤（陈旧事件不消失：板块分组保留，渲染降级为折叠行） ──
    # (outcome, 全部 pushable, 新鲜 pushable)
    entries: list[tuple[SymbolOutcome, list[FvgEvent], list[FvgEvent]]] = []
    for o in outcomes:
        pushable = [e for e in o.events if e.event_type in PUSHABLE_EVENT_TYPES]
        if not pushable:
            continue
        fresh = [e for e in pushable if not is_stale(e, o.last_close, now_ms)]
        entries.append((o, pushable, fresh))
    if not any(fresh for _, _, fresh in entries):
        return []  # 全轮无可展示事件：不发空消息

    # ── 2. 板块分组（全部有 pushable 的标的入组；展示序按 SECTOR_ORDER） ──────
    by_sector: dict[str, list[tuple[SymbolOutcome, list[FvgEvent], list[FvgEvent]]]] = {}
    for item in entries:
        by_sector.setdefault(sector_of(item[0].symbol), []).append(item)

    # ── 3. 每板块：共振上下文 → 评分 → 代表事件 → 渲染单元 ───────────────────
    sector_units: list[tuple[str, str, str, list[str], list[str]]] = []
    # (key, 中文名, 图标, 板块标题行, 标的行列表)
    hero_rows: list[tuple[int, SymbolOutcome, FvgEvent]] = []  # (score, outcome, rep)
    n_syms = 0
    n_events = 0

    for key, name, icon in SECTOR_ORDER:
        group = by_sector.get(key)
        if not group:
            continue
        fresh_group = [(o, push, fresh) for o, push, fresh in group if fresh]
        if not fresh_group:
            continue  # 板块内无新鲜事件 → 整板块省略（陈旧标的折叠行随之消失）
        n_syms += len(fresh_group)
        n_events += sum(len(fresh) for _, _, fresh in fresh_group)

        # 共振上下文：板块内全部新鲜 SWEEP（评分用）+ 有新鲜事件标的数（广度分母）
        sweeps: list[SweepRef] = []
        for o, _, fresh in fresh_group:
            sweeps.extend(
                SweepRef(o.symbol, e.box.direction, e.candle_open_time)
                for e in fresh if e.event_type is EventType.SWEEP
            )
        ctx = SectorContext(tuple(sweeps), len(fresh_group))

        # 评分 + 代表事件（fresh 按代表分数降序；全陈旧标的折叠行殿后）
        scored_rows: list[tuple[int, SymbolOutcome, FvgEvent, int]] = []
        # (代表分数, outcome, 代表事件, 折叠数)
        for o, push, fresh in fresh_group:
            scored = [(e, score_event(e, o, ctx)) for e in fresh]
            rep_ev, rep_score = pick_representative(scored)
            scored_rows.append((rep_score, o, rep_ev, len(push) - 1))
            hero_rows.append((rep_score, o, rep_ev))
        scored_rows.sort(key=lambda r: r[0], reverse=True)
        hero_rows.sort(key=lambda r: r[0], reverse=True)

        # 板块标题：代表事件方向分布统计（<2 条不显示）
        title = f"{icon} <b>{name}</b>"
        sent = sector_sentiment([r[2] for r in scored_rows])
        if sent:
            title += f"（{sent}）"
        # 板块行：fresh 代表行（分数降序）→ 全陈旧标的折叠行殿后，统一分配树状缩进
        rows = [
            _sector_row(o, ev, hidden, tz, now, today)
            for _, o, ev, hidden in scored_rows
        ]
        for o, n in ((o, len(push)) for o, push, fresh in group if not fresh):
            rows.append(
                f'<b><a href="{hyperliquid_url(o.symbol)}">'
                f'{_display_name(o.symbol)}</a></b>：[折叠 {n} 条]'
            )
        rows = [("├" if i < len(rows) - 1 else "└") + " " + r for i, r in enumerate(rows)]
        sector_units.append((key, name, icon, title, rows))

    # ── 4. 高优狙击区：S/A 级 且 顺日线排列 且 SWEEP 且可入场，评分降序 ────────
    # 可入场 = IN_ZONE/NEAR：AWAY（错过盈亏比）/ BREAK（扫荡失败）无狙击价值 → 拦截
    hero_filtered = [
        (score, o, ev) for score, o, ev in hero_rows
        if grade(score) in ("S", "A")
        and o.daily_trend is not None and o.daily_trend is ev.box.direction
        and ev.event_type is EventType.SWEEP
        and zone_status(ev, o.last_close) in (ZoneStatus.IN_ZONE, ZoneStatus.NEAR)
    ]
    # ── 4. 渲染单元（分片原子粒度：段头与首行绑定防孤立，后续逐行/逐对） ──────
    # (文本, gap)：gap=True 表示与下一单元之间留空行（段落分组），False 紧凑单换行
    units: list[tuple[str, bool]] = []
    if hero_filtered:
        pairs = ["\n".join(_hero_pair(o, ev, tz, now, today)) for _, o, ev in hero_filtered]
        units.append(("🔥 <b>【高优狙击区】</b>（S/A 级 · 顺日线排列）\n" + pairs[0], False))
        units.extend((p, i == len(pairs) - 2) for i, p in enumerate(pairs[1:]))
        units[-1] = (units[-1][0], True)
    units.append(("────────────────────\n📦 <b>【板块联动监控】</b>", True))
    for _, _, _, title, rows in sector_units:
        for i, row in enumerate([title + "\n" + rows[0], *rows[1:]]):
            units.append((row, i == len(rows) - 1))  # 板块末行后留空行（板块分组）

    # ── 5. 贪心分片（单元原子追加）→ 块头 [i/N] ──────────────────────────────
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
        f" · {n_syms} 标的 · {n_events} 事件\n"
        "过滤口径：近 12h · 偏离≤3% · 高优=顺日线排列共振≥60分"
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
    return blocks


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


def send_scan_report(config: AppConfig, outcomes: list[SymbolOutcome]) -> None:
    """推送全部事件。任一分片失败即抛异常（scanner 依赖此决定是否落盘）。"""
    blocks = build_blocks(outcomes, ZoneInfo(config.timezone))
    for i, block in enumerate(blocks, 1):
        _send_message(config.telegram_bot_token, config.telegram_chat_id, block)
        print(f"[notify] 分片 {i}/{len(blocks)} 已发送")
