"""notifier 单测：推送白名单过滤 / 分片与 [i/N] 进度 / 高优区链接 /
版式要素 / 状态标签四态 / 100 分评分细则 / 分级与高优区收录 /
相对时间格式（⏳ 退役）/ 双周期代表行 / BN 链接 / 头部文案。

v6 契约（双周期，仅高优狙击区）：
- 所有 build_blocks 调用必须注入 now（BASE_TIME 系列为 2001 年陈旧事件，
  不注入则全部被 12h 时效规则折叠 → 返回空列表）。
- 高优区四重门槛对每行独立判定：S/A 级 + 顺日线排列 + SWEEP + 可入场（IN_ZONE/NEAR）；
  MITIGATION / 逆日线 / 缠绕 / B 级 / AWAY·BREAK 一律拦截 → 整行不收录。
- 事件按 ev.interval 分组选代表：同标的每周期 1 行（最多 2 行，🕐 标注区分）；
  未打标事件（interval=""）聚成单组，与 v5 单代表制等价。
- 板块分组仅作共振评分上下文（SectorContext），不再渲染板块区。

v6.1 契约（独立雷达 + 冷却 + 共振）：
- 行标 🕐{interval} 独立狙击、头部口径行 1H & 4H 独立雷达（独立周期并行监控，
  "双周期"文案退役）。
- 同标的同周期冷却窗（interval_ms × PUSH_COOLDOWN_FACTOR）内不重复占行；
  cooldowns 注入测试，生产由 scanner 从 state 冷却游标构建。
- 同标的 1h/4h 双行同向 → └ 行尾 🔗 同向高周期共振（纯加分展示，非门槛；
  逆日线行被门槛拦截 → 异向双行不可能同现）。
- build_report 返回 (blocks, pushed_refs)；build_blocks 仅测试/DRY_RUN 用。
"""

from __future__ import annotations

import datetime as dt
import os
import sys
import unittest
from dataclasses import replace
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fixtures import BASE_TIME, STEP_MS, make_box, make_event, make_pool

from ict_scanner.models import Direction, EventType, FvgEvent, ZoneStatus, ref_price, zone_status
from ict_scanner.notifier import (
    TELEGRAM_LIMIT,
    _fmt_time_age,
    build_blocks,
    build_report,
    market_url,
    tv_chart_symbol,
)
from ict_scanner.ranking import SectorContext, SweepRef, grade, score_event
from ict_scanner.scanner import SymbolOutcome

TZ = ZoneInfo("Asia/Shanghai")
# 默认注入时刻 = 事件后 30 分钟（age=STEP_MS → (30m前)，新鲜）
NOW = BASE_TIME + STEP_MS
AGE_12H_MS = 12 * 3_600_000  # 与 ranking.STALE_AGE_MS 同步


def _at(ms: int) -> dt.datetime:
    """ms 时间戳 → 与 TZ 同区的 aware datetime（build_blocks now 注入用）。"""
    return dt.datetime.fromtimestamp(ms / 1000, TZ)


def _report(outcomes, now_ms=NOW) -> str:
    """build_blocks 便捷包装：显式时区 + 注入 now → joined 文本。"""
    return "\n".join(build_blocks(outcomes, tz=TZ, now=_at(now_ms)))


def _outcome(symbol: str, n_events: int, event_type=EventType.MITIGATION,
             last_close: float = 100.0, daily_trend=None, now_ms=NOW,
             ma20_dev_pct=None) -> SymbolOutcome:
    """n_events 个新鲜事件（open_time = now_ms，box 逐个 +1 抬底）。"""
    events = [
        make_event(
            event_type,
            make_box(Direction.BULL, bottom=100 + i, top=110 + i, formed_at_index=i),
            age_ms=0,
            now_ms=now_ms,
        )
        for i in range(n_events)
    ]
    return SymbolOutcome(symbol, events, daily_trend, ma20_dev_pct, last_close)


def _sweep_outcome(symbol: str = "xyz:GOLD", direction: Direction = Direction.BEAR,
                   pool_price: float = 100.0, last_close: float = 100.05,
                   daily_trend: Direction | None = None, ma_cluster: bool = True,
                   at_ms: int = NOW, interval: str = "") -> SymbolOutcome:
    """单事件高优候选：新鲜 SWEEP 池事件（v6 高优区最小达标单元）。

    interval：代表行周期标注（"" = 未打标，走 v5 兼容分组）。
    """
    pool = make_pool(direction, pool_price)
    ev = make_event(EventType.SWEEP, pool, now_ms=at_ms, ma_cluster=ma_cluster)
    if interval:
        ev = replace(ev, interval=interval)
    return SymbolOutcome(symbol, [ev], daily_trend, None, last_close)


class TestNotifier(unittest.TestCase):
    def test_t15_formation_evicted_not_pushed(self):
        outcome = _outcome("xyz:BTC", 0)
        outcome.events = [
            FvgEvent(EventType.FORMATION, make_box(Direction.BULL, 100, 104), BASE_TIME),
            FvgEvent(EventType.EVICTED, make_box(Direction.BEAR, 90, 95), BASE_TIME),
        ]
        self.assertEqual(
            build_blocks([outcome], tz=TZ, now=_at(NOW)), [],
            "FORMATION/EVICTED 非推送白名单 → 无高优标的 → 不发消息",
        )

    def test_t20_layout_elements(self):
        """版式：头部统计、过滤口径、动作词、方向色标、触发价等宽、池价单值。"""
        # MITIGATION 永不满足高优门槛（仅收录 SWEEP）→ 不发消息
        self.assertEqual(
            build_blocks([_outcome("xyz:TSLA", 2, EventType.MITIGATION)], tz=TZ, now=_at(NOW)),
            [], "MITIGATION 不进高优狙击区",
        )
        # 高优区版式：顺日线 SWEEP 贴池（单标的 70 分 A 级）
        joined = _report([_sweep_outcome("xyz:TSLA", daily_trend=Direction.BEAR)])
        self.assertIn(" · 1 高优信号", joined, "头部必须带高优信号数统计（v6 行口径）")
        self.assertIn("过滤口径：S/A 级 · 顺日线排列 · SWEEP · 可入场（区间内/逼近）"
                      " · 1H & 4H 独立雷达",
                      joined, "头部必须带高优门槛口径声明（独立周期并行监控语义）")
        self.assertIn("🔥 <b>【高优狙击区】</b>", joined, "达标标的必须进高优狙击区段")
        self.assertIn("🔴 <b>扫荡</b>做空", joined,
                      "扫 EQH 必须显示 🔴 + 扫荡做空（预期交易方向语义）")
        self.assertIn("<code>100</code>", joined, "池价必须单值显示（触发价等宽高亮）")
        self.assertNotIn("100–100", joined, "池（bottom==top）不得显示区间格式")
        self.assertIn("🟢 区间内", joined, "贴池 0.05% ≤ 0.15% → 区间内状态标签")

    def test_t16_chunking_over_limit(self):
        # 30 个高优标的 × 标的行对（▸ + └）≈ 远超 4000 字符 → 分片
        outcomes = [_sweep_outcome(f"xyz:SYM{i}", daily_trend=Direction.BEAR)
                    for i in range(30)]
        blocks = build_blocks(outcomes, tz=TZ, now=_at(NOW))
        self.assertGreater(len(blocks), 1, "超长内容必须分片")
        for b in blocks:
            self.assertLessEqual(len(b), TELEGRAM_LIMIT)

    # ------------------------------------------------------------------
    # T19 链接：标的名 → 交易页（HL 域），📊TV 后缀 → TV 图表，均可点击。
    # 高优区 ▸ 行含双链接 → fixture 用顺日线 SWEEP（A 级）进高优区
    # ------------------------------------------------------------------
    def test_t19_hyperliquid_and_tv_links(self):
        self.assertEqual(
            market_url("xyz:TSLA"),
            "https://app.hyperliquid.xyz/trade/xyz:TSLA",
        )
        self.assertEqual(tv_chart_symbol("xyz:TSLA"), "HIP3XYZ:TSLAUSDC.P")
        self.assertEqual(tv_chart_symbol("xyz:GOLD"), "HIP3XYZ:GOLDUSDC.P")

        # 顺日线 SWEEP + ⚡ + 贴池（IN_ZONE）= A 级 → 进高优狙击区（▸ 行含双链接）
        joined = _report([_sweep_outcome("xyz:TSLA", direction=Direction.BULL,
                                         daily_trend=Direction.BULL)])
        self.assertIn(
            "https://app.hyperliquid.xyz/trade/xyz:TSLA",
            joined,
            "标的名必须链接到 HL 交易页",
        )
        self.assertIn(
            "https://www.tradingview.com/chart/?symbol=HIP3XYZ%3ATSLAUSDC.P",
            joined,
            "高优区 ▸ 行必须保留可点击的 TV 图表后缀链接",
        )
        self.assertIn(">TSLA</a>", joined, "链接显示名应为去除 dex 前缀的资产名")
        self.assertIn("📊TV</a>", joined, "TV 后缀链接必须带 📊TV 标识")

    # ------------------------------------------------------------------
    # T30 扫荡版式：色标+扫荡做空、池价单值显示、⚡均线簇、▸ 概览行
    # ------------------------------------------------------------------
    def test_t30_sweep_layout(self):
        pool = make_pool(Direction.BEAR, 176.56)
        sweep = make_event(EventType.SWEEP, pool, ma_cluster=True)
        # 空头排列（BEAR）vs 扫 EQH 看跌（BEAR）→ ✅空头排列；现价贴池 0.034% → 区间内
        outcome = SymbolOutcome("xyz:GOLD", [sweep], Direction.BEAR, last_close=176.5)

        joined = _report([outcome])
        self.assertIn("🔴 <b>扫荡</b>做空", joined,
                      "扫 EQH 必须显示 🔴 + 扫荡做空（预期交易方向语义）")
        self.assertIn("<code>176.56</code>", joined, "池价必须单值显示")
        self.assertNotIn("176.56–176.56", joined, "池（bottom==top）不得显示区间格式")
        self.assertIn("⚡", joined, "ma_cluster=True 必须带均线簇标注")
        self.assertIn("✅空头排列", joined, "空头排列 + 扫 EQH 看跌 → 同向排列标注")
        self.assertIn("▸ <b><a href=", joined, "高优区标的必须用 ▸ 概览行版式")
        self.assertIn("🟢 区间内", joined, "贴池 0.034% ≤ 0.15% → 区间内状态标签")

        # 无均线簇标注时不出现 ⚡（无 ⚡ 仍 60 分 A 级 → 进高优区）
        sweep2 = make_event(EventType.SWEEP, pool, ma_cluster=False)
        outcome2 = SymbolOutcome("xyz:GOLD", [sweep2], Direction.BEAR, last_close=176.5)
        joined2 = _report([outcome2])
        self.assertNotIn("⚡", joined2, "ma_cluster=False 不得出现均线簇标注")

    # ------------------------------------------------------------------
    # T40 相对时间格式：HH:MM (Xm前) / (Xh前) / 跨日 MM-DD 前缀；⏳ 退役；
    # 时效过滤生效性：真实 now 下远古 fixture → 全部陈旧 → 不发消息
    # ------------------------------------------------------------------
    def test_t40_time_age_and_freshness_filter(self):
        # BASE_TIME = 1_000_000_000_000 ms = 2001-09-09 01:46:40 UTC → GMT+8 09:46
        # 1) 同日分钟级：(35m前)，显式时区转换与系统时区无关
        s = _fmt_time_age(BASE_TIME, TZ, _at(BASE_TIME + 35 * 60_000))
        self.assertEqual(s, "09:46 (35m前)")

        # 2) 小时级向下取整：(2h前)
        s2 = _fmt_time_age(BASE_TIME, TZ, _at(BASE_TIME + 2 * 3_600_000 + 30 * 60_000))
        self.assertEqual(s2, "09:46 (2h前)")

        # 3) 跨日事件带 MM-DD 日期前缀（前缀 = 事件自身日期 09-09，now 已是 09-10）
        next_day = _at(BASE_TIME + 24 * 3_600_000)
        s3 = _fmt_time_age(BASE_TIME, TZ, next_day, today=next_day.strftime("%m-%d"))
        self.assertRegex(s3, r"^09-09 09:46 \(24h前\)$", "跨日必须带 MM-DD 前缀 + 小时级陈旧度")

        # 4) 时效过滤生效性：不注入 now（真实时钟）→ 2001 年事件全部陈旧 → 无消息
        pool = make_pool(Direction.BEAR, 100.0)
        ev = make_event(EventType.SWEEP, pool, now_ms=BASE_TIME, ma_cluster=True)
        ancient = SymbolOutcome("xyz:TSLA", [ev], Direction.BEAR, last_close=100.05)
        blocks = build_blocks([ancient])
        self.assertEqual(blocks, [], "远古事件距真实 now 必然超 12h → 全部过滤不发消息")

        # 5) ⏳ 标注退役：新鲜高优标的渲染中不得再出现 ⏳
        joined = _report([_sweep_outcome()])
        self.assertNotIn("⏳", joined, "⏳ 补推标注已退役（(X前) 已表达陈旧度）")

    # ------------------------------------------------------------------
    # T41 现价偏离度：高优区 ▸ 行以 (±X.X%) 形式呈现，正负号恒显，紧跟现价
    # ------------------------------------------------------------------
    def test_t41_last_close_deviation(self):
        # BULL 池 @100（ref=池价），顺向逼近 100.5（+0.5% NEAR，A 级）
        joined = _report([_sweep_outcome("xyz:TSLA", direction=Direction.BULL,
                                         daily_trend=Direction.BULL, last_close=100.5)])
        self.assertIn("| +0.5%）", joined, "现价 100.5 vs ref=100 必须显示 +0.5%，正号恒显")
        self.assertIn("<code>100.5</code>", joined, "现价必须与价格等宽格式一致（<code> 套裹）")
        self.assertIn("（现 <code>100.5</code> | +0.5%）", joined,
                      "偏离度必须紧跟现价（▸ 行头部结构）")

        # 负偏离：BEAR 池 @100，顺向逼近 99.5（-0.5% NEAR）
        joined2 = _report([_sweep_outcome("xyz:TSLA", direction=Direction.BEAR,
                                          daily_trend=Direction.BEAR, last_close=99.5)])
        self.assertIn("| -0.5%）", joined2, "现价 99.5 vs ref=100 必须显示 -0.5%，负号恒显")

    # ------------------------------------------------------------------
    # T42 触发边语义：models.ref_price 四组合直测——MITIGATION BULL→bottom /
    # BEAR→top；SWEEP→池价（bottom==top，方向无关）
    # ------------------------------------------------------------------
    def test_t42_ref_price_trigger_edge(self):
        bull_gap = make_box(Direction.BULL, bottom=100, top=110)
        bear_gap = make_box(Direction.BEAR, bottom=100, top=110)
        pool_bull = make_pool(Direction.BULL, 176.56)
        pool_bear = make_pool(Direction.BEAR, 176.56)

        self.assertEqual(
            ref_price(FvgEvent(EventType.MITIGATION, bull_gap, BASE_TIME)), 100.0,
            "MITIGATION BULL 触发边 = bottom（价格回踩下方缺口）",
        )
        self.assertEqual(
            ref_price(FvgEvent(EventType.MITIGATION, bear_gap, BASE_TIME)), 110.0,
            "MITIGATION BEAR 触发边 = top（价格回抽上方缺口）",
        )
        self.assertEqual(
            ref_price(FvgEvent(EventType.SWEEP, pool_bull, BASE_TIME)), 176.56,
            "SWEEP BULL 参考位 = 池价",
        )
        self.assertEqual(
            ref_price(FvgEvent(EventType.SWEEP, pool_bear, BASE_TIME)), 176.56,
            "SWEEP BEAR 参考位 = 池价",
        )

    # ------------------------------------------------------------------
    # T46 日线排列门槛：高优区只渲染顺日线排列标注（✅）；
    # 逆日线排列 / 缠绕（None）被门槛拦截 → 整轮不发消息
    # ------------------------------------------------------------------
    def test_t46_trend_tag_alignment_gate(self):
        # 顺日线：✅ 排列标注展示（贴池 A 级）
        j = _report([_sweep_outcome(direction=Direction.BULL, daily_trend=Direction.BULL)])
        self.assertIn("✅多头排列", j, "多头排列 + 扫 EQL 看涨 → 同向排列标注")
        j = _report([_sweep_outcome(direction=Direction.BEAR, daily_trend=Direction.BEAR)])
        self.assertIn("✅空头排列", j, "空头排列 + 扫 EQH 看跌 → 同向排列标注")

        # 逆日线 / 缠绕：门槛拦截（不折叠不展示 → 整轮不发消息）
        self.assertEqual(
            build_blocks([_sweep_outcome(direction=Direction.BEAR,
                                         daily_trend=Direction.BULL)], tz=TZ, now=_at(NOW)),
            [], "多头排列 + 扫 EQH 看跌 → 逆日线排列，门槛拦截不发消息",
        )
        self.assertEqual(
            build_blocks([_sweep_outcome(direction=Direction.BULL, daily_trend=None)],
                         tz=TZ, now=_at(NOW)),
            [], "缠绕/数据不足 → 门槛拦截不发消息",
        )

    # ------------------------------------------------------------------
    # T47 MITIGATION 永不进高优区：理念只约束扫荡交易方向，
    # MITIGATION 无日线语义 → 不满足高优 SWEEP 门槛
    # ------------------------------------------------------------------
    def test_t47_mitigation_never_in_hero(self):
        outcome = _outcome("xyz:TSLA", 1, EventType.MITIGATION,
                           daily_trend=Direction.BULL)  # 排列已知也无济于事
        self.assertEqual(
            build_blocks([outcome], tz=TZ, now=_at(NOW)), [],
            "MITIGATION 不进高优狙击区（门槛仅收录 SWEEP）",
        )

    # ------------------------------------------------------------------
    # T48 zone_status 四态直测：MITIGATION 区间内/逼近/穿破/远离 +
    # SWEEP 贴池/反向失败穿破/顺向远离（models 纯函数，无渲染）
    # ------------------------------------------------------------------
    def test_t48_zone_status_four_states(self):
        bull_gap = make_box(Direction.BULL, bottom=100, top=110)
        bear_gap = make_box(Direction.BEAR, bottom=100, top=110)
        pool_bear = make_pool(Direction.BEAR, 100.0)
        pool_bull = make_pool(Direction.BULL, 100.0)
        mit, sweep = EventType.MITIGATION, EventType.SWEEP

        # MITIGATION BULL（区间 100~110，预期踩 lo=100）
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 105.0), ZoneStatus.IN_ZONE)
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 99.8), ZoneStatus.NEAR,
                      "区间下方距边界 0.2% ≤ 0.6% → 逼近")
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 110.5), ZoneStatus.NEAR,
                      "区间上方距边界 0.45% ≤ 0.6% → 逼近（距最近边界口径）")
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 99.0), ZoneStatus.BREAK,
                      "完整穿破 lo 且超 0.3%（99 < 99.7）→ 失效")
        self.assertIs(zone_status(FvgEvent(mit, bull_gap, BASE_TIME), 112.0), ZoneStatus.AWAY,
                      "距边界 1.8% > 0.6% → 已远离")

        # MITIGATION BEAR（区间 100~110，预期抽 hi=110）
        self.assertIs(zone_status(FvgEvent(mit, bear_gap, BASE_TIME), 105.0), ZoneStatus.IN_ZONE)
        self.assertIs(zone_status(FvgEvent(mit, bear_gap, BASE_TIME), 110.2), ZoneStatus.NEAR,
                      "越过 hi 未超 0.3%（110.2 < 110.33）→ 逼近")
        self.assertIs(zone_status(FvgEvent(mit, bear_gap, BASE_TIME), 110.5), ZoneStatus.BREAK,
                      "完整穿破 hi 且超 0.3% → 失效")
        self.assertIs(zone_status(FvgEvent(mit, bear_gap, BASE_TIME), 89.5), ZoneStatus.AWAY)

        # SWEEP BEAR（池 @100，预期方向 = 看跌；反向 = 价格在池上方）
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 100.1), ZoneStatus.IN_ZONE,
                      "|偏离| 0.1% ≤ 0.15% → 贴池狙击窗")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 100.2), ZoneStatus.NEAR,
                      "反向侧 0.2% ≤ 0.3% → 逼近")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 100.4), ZoneStatus.BREAK,
                      "反向侧 > 0.3% → 扫荡失败")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 99.5), ZoneStatus.NEAR,
                      "顺向侧 0.5% ≤ 0.6% → 逼近")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bear, BASE_TIME), 99.0), ZoneStatus.AWAY,
                      "顺向侧 > 0.6% → 错过最佳盈亏比")

        # SWEEP BULL 镜像（反向 = 价格在池下方）
        self.assertIs(zone_status(FvgEvent(sweep, pool_bull, BASE_TIME), 99.6), ZoneStatus.BREAK,
                      "BULL 反向侧 0.4% > 0.3% → 扫荡失败")
        self.assertIs(zone_status(FvgEvent(sweep, pool_bull, BASE_TIME), 100.5), ZoneStatus.NEAR,
                      "BULL 顺向侧 0.5% → 逼近")

    # ------------------------------------------------------------------
    # T49 评分细则：基础 40（顺20+⚡10+SWEEP10）/ 共振 20+10+10 / 位置 12+8 /
    # 半分极差 +5 / 共振共享（MITIGATION / 逆日线）/ 扣分路径（AWAY、BREAK、dev>5%）
    # ------------------------------------------------------------------
    def test_t49_score_breakdown(self):
        t0 = NOW
        pool_bear = make_pool(Direction.BEAR, 100.0)
        ev_ma = make_event(EventType.SWEEP, pool_bear, now_ms=t0, ma_cluster=True)
        out_bear = SymbolOutcome("xyz:DRAM", [ev_ma], Direction.BEAR, last_close=100.1)

        # 基础 40 + 位置 20（贴池 IN_ZONE +12、dev 0.1%≤1% +8），ctx 空 → 共振 0 → 60
        self.assertEqual(
            score_event(ev_ma, out_bear, SectorContext((), 1)), 60,
            "顺20+⚡10+SWEEP10+贴池12+贴价8 = 60",
        )

        # 满分 100：板块内另一顺向 SWEEP 标的（≥2 标的 +20、同时刻极差 +10、广度 100% +10）
        ctx_full = SectorContext((
            SweepRef("xyz:DRAM", Direction.BEAR, t0),
            SweepRef("xyz:SMSN", Direction.BEAR, t0),
        ), 2)
        self.assertEqual(score_event(ev_ma, out_bear, ctx_full), 100, "满分框架 1:1")

        # 极差 31~60min → 半分 +5 → 95；仅自己一个顺向 → 极差 0 分、无 +20、广度 50% +10 → 70
        ctx_part = SectorContext((
            SweepRef("xyz:DRAM", Direction.BEAR, t0),
            SweepRef("xyz:SMSN", Direction.BEAR, t0 + 45 * 60_000),
        ), 2)
        self.assertEqual(score_event(ev_ma, out_bear, ctx_part), 95, "极差 45min → +5")
        ctx_single = SectorContext((SweepRef("xyz:DRAM", Direction.BEAR, t0),), 2)
        self.assertEqual(score_event(ev_ma, out_bear, ctx_single), 70,
                         "仅 1 个顺向标的：无 +20、无极差分、广度 1/2=50% → +10")

        # MITIGATION 无日线语义：基础 0，仅位置（IN_ZONE 12；dev 5% 不含边界无加分）
        gap = make_box(Direction.BULL, bottom=100, top=110)
        mit = make_event(EventType.MITIGATION, gap, now_ms=t0)
        out_mit = SymbolOutcome("xyz:DRAM", [mit], Direction.BULL, last_close=105.0)
        self.assertEqual(
            score_event(mit, out_mit, SectorContext((), 1)), 12,
            "MITIGATION 无顺日线/⚡/SWEEP 分 → 仅 IN_ZONE +12",
        )

        # 逆日线 SWEEP：基础缺 +20（10+10），板块共振环境共享（20+10+10），位置 20 → 80
        ctx_r2 = SectorContext((
            SweepRef("xyz:DRAM", Direction.BEAR, t0),
            SweepRef("xyz:SMSN", Direction.BEAR, t0),
        ), 2)
        self.assertEqual(score_event(ev_ma, out_bear, ctx_r2), 100)  # 顺日线对照组
        pool_bull = make_pool(Direction.BULL, 100.0)
        ev_rev = make_event(EventType.SWEEP, pool_bull, now_ms=t0, ma_cluster=True)
        out_rev = SymbolOutcome("xyz:DRAM", [ev_rev], Direction.BEAR, last_close=100.1)
        self.assertEqual(
            score_event(ev_rev, out_rev, ctx_r2), 80,
            "逆日线 SWEEP：基础20+共振40+位置20 = 80（自然沉底于 S 门槛之下）",
        )

        # 扣分路径：AWAY −10（顺向 1%>0.6%，dev≤1% +8）→ 38
        ev_away = make_event(EventType.SWEEP, pool_bear, now_ms=t0, ma_cluster=True)
        out_away = SymbolOutcome("xyz:DRAM", [ev_away], Direction.BEAR, last_close=99.0)
        self.assertEqual(score_event(ev_away, out_away, SectorContext((), 1)), 38)
        # BREAK −10（反向 0.5% > 0.3% 扫荡失败）→ 38
        out_break = SymbolOutcome("xyz:DRAM", [ev_away], Direction.BEAR, last_close=100.5)
        self.assertEqual(score_event(ev_away, out_break, SectorContext((), 1)), 38)
        # 极端行情：顺向 |dev| 6% > 5% → AWAY −10 再额外 −10 → 20
        out_extreme = SymbolOutcome("xyz:DRAM", [ev_away], Direction.BEAR, last_close=94.0)
        self.assertEqual(score_event(ev_away, out_extreme, SectorContext((), 1)), 20)

    # ------------------------------------------------------------------
    # T50 分级阈值 + 高优狙击区收录：≥80 S / ≥60 A / 其余 B；
    # B 级顺日线与逆日线 S 分均不得进高优区（分数 + 顺日线双重门槛）
    # ------------------------------------------------------------------
    def test_t50_grade_and_hero_zone(self):
        self.assertEqual(grade(80), "S")
        self.assertEqual(grade(79), "A")
        self.assertEqual(grade(60), "A")
        self.assertEqual(grade(59), "B")

        # 正例：2 个 semis 顺日线 SWEEP（⚡+贴池+同时刻共振）= 各 100 分 S 级 → 进高优区
        def sweep_sym(symbol: str) -> SymbolOutcome:
            pool = make_pool(Direction.BEAR, 100.0)
            ev = make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True)
            return SymbolOutcome(symbol, [ev], Direction.BEAR, last_close=100.1)

        joined = _report([sweep_sym("xyz:DRAM"), sweep_sym("xyz:SMSN")])
        self.assertIn("🔥 <b>【高优狙击区】</b>（S/A 级 · 顺日线排列）", joined, "S 级顺日线排列必须进高优区")
        self.assertIn("▸ <b><a href=", joined, "高优区必须用 ▸ 概览行版式")

        # B 级顺日线（孤立 SWEEP，AWAY 拉低分数）→ 不进高优区 → 不发消息
        pool = make_pool(Direction.BEAR, 176.56)
        ev_b = make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True)
        out_b = SymbolOutcome("xyz:GOLD", [ev_b], Direction.BEAR, last_close=175.0)
        self.assertNotIn("高优狙击区", _report([out_b]), "B 级分数门槛拦截")

        # 逆日线 S 分不进高优区：逆日线标的 A 级（共振共享）但无 ✅顺日线；
        # 板块内 2 个顺向标的错峰 2h 互拉共振 → 各 58 分 B 级也不进 → 整轮不发消息
        pool_a = make_pool(Direction.BULL, 100.0)   # 逆日线标的：扫 EQL 看涨 vs 空头排列
        ev_a = make_event(EventType.SWEEP, pool_a, now_ms=NOW, ma_cluster=True)
        out_a = SymbolOutcome("xyz:DRAM", [ev_a], Direction.BEAR, last_close=100.1)

        def bear_sym(symbol: str, at_ms: int) -> SymbolOutcome:
            p = make_pool(Direction.BEAR, 100.0)
            e = make_event(EventType.SWEEP, p, now_ms=at_ms)  # 无 ⚡、远离（顺向 1%）→ 58 分
            return SymbolOutcome(symbol, [e], Direction.BEAR, last_close=99.0)

        out_b1 = bear_sym("xyz:SMSN", NOW)
        out_b2 = bear_sym("xyz:KIOXIA", NOW - 2 * 3_600_000)
        joined3 = _report([out_a, out_b1, out_b2])
        self.assertEqual(joined3, "",
                         "逆日线 A 级 + B 级顺日线 → 门槛全部拦截，整轮不发消息")

    # ------------------------------------------------------------------
    # T54 价格叛逃警示：信号方向与价格相对日线 MA20 位置矛盾 → 追加警示
    #（EWY 实案回归：空头排列 MA20<MA60 但价格已站上 MA20 +7.17% → 排列滞后）
    # ------------------------------------------------------------------
    def test_t54_trend_tag_price_defection_warning(self):
        pool_bear = make_pool(Direction.BEAR, 100.0)
        pool_bull = make_pool(Direction.BULL, 100.0)

        # 空头排列 + 扫 EQH 看跌 + 价格站上 MA20（+7.17%）→ 同向排列 + 叛逃警示
        #（顺向逼近 NEAR 可入场 + ⚡ → A 级 → 进高优区）
        ev_bear = make_event(EventType.SWEEP, pool_bear, now_ms=NOW, ma_cluster=True)
        out = SymbolOutcome("xyz:EWY", [ev_bear], Direction.BEAR,
                            ma20_dev_pct=7.17, last_close=99.5)
        j = _report([out])
        self.assertIn("✅空头排列 ⚠️价格在MA20上方", j,
                      "空头排列做空 + 价格站上日线 MA20 → 排列滞后警示")

        # 镜像：多头排列 + 扫 EQL 看涨 + 价格跌破 MA20 → 叛逃警示
        ev_bull = make_event(EventType.SWEEP, pool_bull, now_ms=NOW, ma_cluster=True)
        out2 = SymbolOutcome("xyz:FOO", [ev_bull], Direction.BULL,
                             ma20_dev_pct=-3.0, last_close=100.5)
        j2 = _report([out2])
        self.assertIn("✅多头排列 ⚠️价格在MA20下方", j2,
                      "多头排列做多 + 价格跌破日线 MA20 → 排列滞后警示")

        # 价格位置与信号方向一致 → 无警示（可入场进高优区，仅无警示后缀）
        out3 = SymbolOutcome("xyz:BAR", [ev_bear], Direction.BEAR,
                             ma20_dev_pct=-2.0, last_close=99.5)
        self.assertNotIn("价格在MA20", _report([out3]), "价格在 MA20 下方做空 → 位置一致无警示")

        # ma20_dev_pct=None（未拉日线/数据不足）→ 无警示（诚实降级）
        out4 = SymbolOutcome("xyz:BAZ", [ev_bear], Direction.BEAR, last_close=99.5)
        self.assertNotIn("价格在MA20", _report([out4]), "无 MA20 偏离数据 → 不臆测警示")

    # ------------------------------------------------------------------
    # T55 高优狙击区入场时机门槛：AWAY/BREAK 无狙击价值 → 整轮不发消息
    #（KORU 实案回归：A 级顺日线排列但顺向偏离 1% 已远离 → 拦截）
    # ------------------------------------------------------------------
    def test_t55_hero_zone_requires_entry_timing(self):
        # 2 个 semis 顺日线排列 SWEEP，现价顺向偏离 1% → AWAY：
        # 顺20+⚡10+SWEEP10+共振40（≥2+极差+广度）+贴价8+AWAY(-10) = 78 分 A 级
        # → 分数/排列门槛均过，仅入场时机拦截（v4 会进高优区）
        out1 = _sweep_outcome("xyz:DRAM", daily_trend=Direction.BEAR, last_close=99.0)
        out2 = _sweep_outcome("xyz:SMSN", daily_trend=Direction.BEAR, last_close=99.0)
        joined = _report([out1, out2])
        self.assertEqual(joined, "", "AWAY（错过最佳盈亏比）→ 门槛拦截 → 整轮不发消息")

    # ------------------------------------------------------------------
    # T56 板块字典完整性与归属：SECTOR_MAP value 均在展示序内；
    # 关键标的归属抽查（2025-12 官方 metaAndAssetCtxs 全宇宙校验后重组）；
    # 未入典标的 → other 兜底（动态上新诚实降级）
    # ------------------------------------------------------------------
    def test_t56_sector_map_integrity_and_coverage(self):
        from ict_scanner.ranking import SECTOR_MAP, SECTOR_ORDER, sector_of

        order_keys = {k for k, _, _ in SECTOR_ORDER}
        self.assertTrue(set(SECTOR_MAP.values()) <= order_keys,
                        "所有映射 value 必须是 SECTOR_ORDER 已定义板块（渲染序完整性）")

        # 关键归属抽查：产业相关性优先，地域映射独立成板块
        cases = {
            "xyz:SKHX": "semis",      # SK 海力士：韩股按产业属性归半导体
            "xyz:SOXL": "semis",      # 半导体主题 ETF 与产业共振
            "xyz:MSTR": "crypto",     # BTC 财库 → 加密板块（自 frontier 迁出）
            "xyz:HOOD": "crypto",     # 金融科技 → 加密
            "xyz:EWY": "frontier",    # 区域 ETF → 前沿与新经济
            "xyz:TQQQ": "idx",        # 杠杆指数 ETF → 股指
            "xyz:EUR": "macro",       # 外汇与商品合并宏观板块（美元-商品联动）
            "xyz:CAMBRICON": "asia",  # 寒武纪 → 亚太映射（地域资金联动优先）
            "xyz:LLY": "health",      # 药企 → 医药健康
            "bn:XAU": "macro",        # BN 现货金命名 → 宏观贵金属
            "bn:XAUUSD": "macro",     # BN 贵金属对命名变体 → 宏观
            "bn:EURUSD": "macro",     # BN 外汇货币对 → 宏观
            "bn:QQQ": "idx",          # BN 独有指数 ETF → 股指
            "bn:SPY": "idx",          # BN 独有指数 ETF → 股指
        }
        for sym, want in cases.items():
            self.assertEqual(sector_of(sym), want, f"{sym} 板块归属")

        # 动态上新未入典 → other 兜底（防误归板块污染共振评分）
        self.assertEqual(sector_of("xyz:NEWCOIN"), "other")

    # ------------------------------------------------------------------
    # T53 分片进度契约：块1 全头 [1/N]（含高优门槛口径行），续块（续）[i/N]
    # ------------------------------------------------------------------
    def test_t53_chunk_progress_headers(self):
        outcomes = [_sweep_outcome(f"xyz:SYM{i}", daily_trend=Direction.BEAR)
                    for i in range(30)]
        blocks = build_blocks(outcomes, tz=TZ, now=_at(NOW))
        self.assertGreater(len(blocks), 1, "需要多块才能验证进度头")
        self.assertIn("📡 <b>ICT 流动性雷达</b> · ", blocks[0], "块1 全头标题")
        self.assertIn("过滤口径：S/A 级", blocks[0], "块1 必须带高优门槛口径行")
        self.assertIn("[1/", blocks[0], "块1 必须带 [i/N] 进度标号")
        self.assertRegex(blocks[1], r"（续）\[\d+/\d+\]",
                         "续块短头必须带（续）与 [i/N] 进度标号")
        for b in blocks:
            self.assertLessEqual(len(b), TELEGRAM_LIMIT)

    # ------------------------------------------------------------------
    # T57 双周期代表行：同标的 1h/4h 各 1 条达标 SWEEP → 2 行
    # （每周期独立选代表 + 四重门槛逐行判定；头部统计 = 行数）
    # ------------------------------------------------------------------
    def test_t57_dual_timeframe_two_rows(self):
        pool = make_pool(Direction.BEAR, 100.0)
        ev_h1 = replace(make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True),
                        interval="1h")
        ev_h4 = replace(make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True),
                        interval="4h")
        o = SymbolOutcome("xyz:TSLA", [ev_h1, ev_h4], Direction.BEAR, last_close=100.05)
        joined = _report([o])
        self.assertEqual(joined.count("▸ "), 2, "同标的 1h/4h 各 1 行代表事件")
        self.assertIn("🕐1h", joined, "1h 代表行必须带周期标注")
        self.assertIn("🕐4h", joined, "4h 代表行必须带周期标注")
        self.assertIn("· 2 高优信号", joined, "头部统计口径 = 达标代表行数")

    # ------------------------------------------------------------------
    # T58 单周期：同标的仅 4h 事件 → 1 行（未涉及的周期无行、无 🕐1h 标注）
    # ------------------------------------------------------------------
    def test_t58_single_timeframe_one_row(self):
        o = _sweep_outcome("xyz:TSLA", direction=Direction.BEAR,
                           daily_trend=Direction.BEAR, interval="4h")
        joined = _report([o])
        self.assertEqual(joined.count("▸ "), 1, "单周期事件 → 仅 1 行代表")
        hero_line = next(ln for ln in joined.splitlines() if ln.startswith("▸ "))
        self.assertIn("🕐4h 独立狙击", hero_line,
                      "行标必须为独立狙击语义（v6.1）")
        self.assertNotIn("🕐1h", hero_line,
                         "无 1h 事件 → 代表行不得出现 1h 标注")

    # ------------------------------------------------------------------
    # T59 BN 标的链接：bn: → Binance 合约页 + TV BINANCE:*.P；
    # HL 分支回归（market_url 改名后语义不变）
    # ------------------------------------------------------------------
    def test_t59_binance_links(self):
        self.assertEqual(market_url("bn:TSLA"),
                         "https://www.binance.com/en/futures/TSLAUSDT")
        self.assertEqual(tv_chart_symbol("bn:TSLA"), "BINANCE:TSLAUSDT.P")

        # 推送内嵌（顺日线 SWEEP 进高优区）
        o = _sweep_outcome("bn:TSLA", direction=Direction.BEAR,
                           daily_trend=Direction.BEAR)
        joined = _report([o])
        self.assertIn("https://www.binance.com/en/futures/TSLAUSDT", joined,
                      "bn: 标的必须链接到 Binance 合约页")
        self.assertIn(
            "https://www.tradingview.com/chart/?symbol=BINANCE%3ATSLAUSDT.P",
            joined,
            "bn: 标的 TV 后缀必须指向 BINANCE:*.P",
        )

    # ------------------------------------------------------------------
    # T60 头部文案：统计口径改"高优信号"（行数），口径行 = 独立雷达（v6.1：
    # 独立周期并行监控语义，弃用"双周期"避免"须两档同时达标"误读）
    # ------------------------------------------------------------------
    def test_t60_header_signal_count_and_dual_tf_label(self):
        o = _sweep_outcome("xyz:TSLA", direction=Direction.BEAR,
                           daily_trend=Direction.BEAR)
        joined = _report([o])
        self.assertIn("· 1 高优信号", joined, "头部统计 = 达标代表行数（非标的数）")
        self.assertNotIn("高优标的", joined, "v5 标的口径文案退役")
        self.assertIn("· 1H & 4H 独立雷达", joined, "口径行必须带独立雷达标注")
        self.assertNotIn("双周期", joined, "'双周期'文案退役（易误读为两档同时达标门槛）")

    # ------------------------------------------------------------------
    # T61 同周期冷却抑制（v6.1）：冷却游标距本次事件 < 周期×2 → 行被抑制；
    # 该周期无其他达标行 → 整轮空（不发消息、refs 为空）
    # ------------------------------------------------------------------
    def test_t61_cooldown_suppresses_row(self):
        o = _sweep_outcome("xyz:TSLA", direction=Direction.BEAR,
                           daily_trend=Direction.BEAR, interval="1h")
        cooldowns = {("xyz:TSLA", "1h"): NOW}   # 事件 open_time == 上次推送 → 差 0 < 2h 窗
        blocks, refs = build_report([o], tz=TZ, now=_at(NOW), cooldowns=cooldowns)
        self.assertEqual(blocks, [], "冷却窗内同标的同周期不得重复占行")
        self.assertEqual(refs, [], "被抑制行不得进 pushed_refs（游标不推进）")

    # ------------------------------------------------------------------
    # T62 冷却过期放行（v6.1）：上次推送距本次事件 ≥ 周期×2 → 正常占行
    # ------------------------------------------------------------------
    def test_t62_cooldown_expired_passes(self):
        o = _sweep_outcome("xyz:TSLA", direction=Direction.BEAR,
                           daily_trend=Direction.BEAR, interval="1h")
        three_h_ago = NOW - 3 * 3_600_000       # 3h > 1h×2 冷却窗 → 放行
        blocks, refs = build_report([o], tz=TZ, now=_at(NOW), cooldowns={
            ("xyz:TSLA", "1h"): three_h_ago,
        })
        self.assertEqual(len(blocks), 1, "冷却已过期 → 行正常收录")
        self.assertEqual(refs, [("xyz:TSLA", "1h", o.events[0].candle_open_time)],
                         "pushed_refs 必须携带 (symbol, interval, open_time) 供游标落盘")
        self.assertIn("🕐1h 独立狙击", "\n".join(blocks))

    # ------------------------------------------------------------------
    # T63 冷却按周期独立（v6.1）：1h 被抑制不影响 4h 同标的行（独立触发各自成立）
    # ------------------------------------------------------------------
    def test_t63_cooldown_per_interval_independent(self):
        pool = make_pool(Direction.BEAR, 100.0)
        ev_h1 = replace(make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True),
                        interval="1h")
        ev_h4 = replace(make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True),
                        interval="4h")
        o = SymbolOutcome("xyz:TSLA", [ev_h1, ev_h4], Direction.BEAR, last_close=100.05)
        # 1h 冷却窗内（抑制），4h 无冷却（放行）→ 仅 4h 行
        blocks, refs = build_report([o], tz=TZ, now=_at(NOW), cooldowns={
            ("xyz:TSLA", "1h"): NOW,
        })
        joined = "\n".join(blocks)
        self.assertEqual(joined.count("▸ "), 1, "1h 抑制 + 4h 放行 → 仅 4h 行")
        self.assertIn("🕐4h 独立狙击", joined)
        self.assertNotIn("🕐1h 独立狙击", joined, "1h 冷却窗内不得占行")
        self.assertEqual(refs, [("xyz:TSLA", "4h", ev_h4.candle_open_time)])

    # ------------------------------------------------------------------
    # T64 同向高周期共振标注（v6.1）：同标的 1h/4h 双行同向 → └ 行尾 🔗 标注
    # （纯加分展示，非门槛；逆日线行被四重门槛拦截 → 异向双行不可能同现）
    # ------------------------------------------------------------------
    def test_t64_resonance_tag_same_direction(self):
        pool = make_pool(Direction.BEAR, 100.0)
        ev_h1 = replace(make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True),
                        interval="1h")
        ev_h4 = replace(make_event(EventType.SWEEP, pool, now_ms=NOW, ma_cluster=True),
                        interval="4h")
        o = SymbolOutcome("xyz:TSLA", [ev_h1, ev_h4], Direction.BEAR, last_close=100.05)
        joined = _report([o])
        self.assertEqual(joined.count("🔗 同向高周期共振"), 2,
                         "共振标注追加在两行 └ 尾（同向双行）")

        # 逆日线方向行（4h BULL vs 日线 BEAR）被门槛拦截 → 单行无共振
        ev_h4_bull = replace(make_event(
            EventType.SWEEP, make_pool(Direction.BULL, 100.0),
            now_ms=NOW, ma_cluster=True), interval="4h")
        o_mixed = SymbolOutcome("xyz:TSLA", [ev_h1, ev_h4_bull], Direction.BEAR,
                                last_close=100.05)
        joined_mixed = _report([o_mixed])
        self.assertEqual(joined_mixed.count("▸ "), 1,
                         "逆日线 4h 行被门槛拦截 → 仅 1h 行")
        self.assertNotIn("🔗", joined_mixed, "非同向双行不得出现共振标注")

    # ------------------------------------------------------------------
    # T65 📌 FVG 缺口定位行（v6.3）：该周期活跃缺口取距现价最近者，
    # 标注区间 + 缺口相对现价方位与距离（基差环境下的合约价格结构锚点）
    # ------------------------------------------------------------------
    def test_t65_fvg_range_annotation(self):
        from ict_scanner.scanner import IntervalResult

        # 4h 缺口在现价上方（BEAR 缺口典型）：[3800~3810]，现价 100 → 距下沿很远；
        # 1h 缺口 [96~98] 距现价更近 → 1h 行应显示 1h 缺口（各自周期独立）
        ev = replace(make_event(EventType.SWEEP, make_pool(Direction.BEAR, 100.0),
                                now_ms=NOW, ma_cluster=True), interval="4h")
        o = SymbolOutcome("xyz:TSLA", [ev], Direction.BEAR, last_close=100.05,
                          rounds={"4h": IntervalResult(
                              "4h", NOW, 100.05,
                              [make_box(Direction.BEAR, 3800, 3810, formed_at_index=1)],
                              [])})
        joined = _report([o])
        self.assertIn("📌 FVG 🔴 [3800~3810] · 缺口在现价上方", joined,
                      "现价 100 在缺口 [3800~3810] 下方 → 方位=上方")

        # 缺口在现价下方（BULL 缺口典型）：[96~98]，现价 100 → 缺口在下方 2.0%
        ev2 = replace(ev, interval="1h")
        o2 = SymbolOutcome("xyz:TSLA", [ev2], Direction.BEAR,
                           last_close=100.05,
                           rounds={"1h": IntervalResult(
                               "1h", NOW, 100.05,
                               [make_box(Direction.BULL, 96, 98, formed_at_index=1)], [])})
        joined2 = _report([o2])
        self.assertIn("📌 FVG 🟢 [96~98] · 缺口在现价下方 2.1%", joined2,
                      "现价 100.05 距缺口上沿 98 → (100.05-98)/98 = 2.1%")

    # ------------------------------------------------------------------
    # T66 无缺口/无周期结果 → 不渲染 📌 行（诚实降级）；多缺口取距现价最近者
    # ------------------------------------------------------------------
    def test_t66_fvg_note_absent_or_nearest(self):
        from ict_scanner.scanner import IntervalResult

        # 无 rounds（未注入）→ 无 📌 行
        o = _sweep_outcome("xyz:TSLA", direction=Direction.BEAR,
                           daily_trend=Direction.BEAR)
        self.assertNotIn("📌 FVG", _report([o]), "无周期结果 → 缺口定位行缺席")

        # 多缺口：取距离最小者（现价 100：[101~102] 距 1.0% 近于 [96~98] 距 2.0%）
        ev = replace(make_event(EventType.SWEEP, make_pool(Direction.BEAR, 100.0),
                                now_ms=NOW, ma_cluster=True), interval="1h")
        o2 = SymbolOutcome("xyz:TSLA", [ev], Direction.BEAR, last_close=100.05,
                           rounds={"1h": IntervalResult(
                               "1h", NOW, 100.05,
                               [make_box(Direction.BULL, 96, 98, formed_at_index=0),
                                make_box(Direction.BULL, 101, 102, formed_at_index=1)],
                               [])})
        joined = _report([o2])
        self.assertIn("[101~102]", joined, "必须取距现价最近的缺口")
        self.assertNotIn("[96~98]", joined, "更远的缺口不渲染（行宽约束）")

    # ------------------------------------------------------------------
    # T67 现价位于缺口区间内 → 区间内语义（距离 0）
    # ------------------------------------------------------------------
    def test_t67_fvg_price_inside(self):
        from ict_scanner.scanner import IntervalResult

        ev = replace(make_event(EventType.SWEEP, make_pool(Direction.BEAR, 100.0),
                                now_ms=NOW, ma_cluster=True), interval="1h")
        o = SymbolOutcome("xyz:TSLA", [ev], Direction.BEAR, last_close=99.5,
                          rounds={"1h": IntervalResult(
                              "1h", NOW, 99.5,
                              [make_box(Direction.BEAR, 99, 100, formed_at_index=1)], [])})
        self.assertIn("📌 FVG 🔴 [99~100] · 现价位于区间内", _report([o]))


if __name__ == "__main__":
    unittest.main()
