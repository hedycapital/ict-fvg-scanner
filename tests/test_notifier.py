"""notifier 单测（T15~T20, T30, T40~T42）：推送白名单过滤 / 4000 字符分片 / TV 图表链接 /
版式要素 / 显式时区与 ⏳ 延迟标注 / 现价偏离度与触发边语义。"""

from __future__ import annotations

import datetime as dt
import os
import sys
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fixtures import BASE_TIME, STEP_MS, make_box, make_pool

from ict_scanner.models import Direction, EventType, FvgEvent
from ict_scanner.notifier import TELEGRAM_LIMIT, _fmt_ts, _ref_price, build_blocks
from ict_scanner.scanner import SymbolOutcome


def _outcome(symbol: str, n_events: int, event_type=EventType.MITIGATION,
             last_close: float = 100.0, daily_trend=None) -> SymbolOutcome:
    events = [
        FvgEvent(
            event_type,
            make_box(Direction.BULL, bottom=100 + i, top=110 + i, formed_at_index=i),
            BASE_TIME + i * STEP_MS,
        )
        for i in range(n_events)
    ]
    return SymbolOutcome(symbol, events, BASE_TIME, events and [events[-1].box] or [], [],
                         last_close, daily_trend)


class TestNotifier(unittest.TestCase):
    def test_t15_formation_evicted_not_pushed(self):
        outcome = _outcome("xyz:BTC", 0)
        outcome.events = [
            FvgEvent(EventType.FORMATION, make_box(Direction.BULL, 100, 104), BASE_TIME),
            FvgEvent(EventType.EVICTED, make_box(Direction.BEAR, 90, 95), BASE_TIME),
        ]
        blocks = build_blocks([outcome])
        joined = "\n".join(blocks)
        self.assertNotIn("100–104", joined, "FORMATION 仅后台记录，不得推送")
        self.assertNotIn("90–95", joined, "EVICTED 事件不得出现在推送内容中")

    def test_t20_layout_elements(self):
        """版式：分组事件数统计、动作词、方向色标、树状缩进、标题统计行。"""
        outcome = _outcome("xyz:TSLA", 2, EventType.MITIGATION)
        blocks = build_blocks([outcome])
        joined = "\n".join(blocks)
        self.assertIn(" · 2 事件", joined, "标的行必须带事件数统计")
        self.assertIn(" · 1 标的 · 2 事件", joined, "标题行必须带轮次统计")
        self.assertIn("<b>回补</b>", joined, "动作词必须加粗")
        self.assertIn("🟢多头区", joined, "MITIGATION BULL 必须显示 🟢多头区（缺口侧别语义）")
        self.assertIn("├ 🎯", joined, "非末行事件必须用 ├ 缩进")
        self.assertIn("└ 🎯", joined, "末行事件必须用 └ 缩进")
        self.assertIn("<code>100–110</code>", joined, "价格区间必须等宽高亮")

    def test_t16_chunking_over_limit(self):
        # 30 个标的 × 30 事件 ≈ 远超 4000 字符 → 必然分片且每片 ≤ 上限
        outcomes = [_outcome(f"xyz:SYM{i}", 30) for i in range(30)]
        blocks = build_blocks(outcomes)
        self.assertGreater(len(blocks), 1, "超长内容必须分片")
        for b in blocks:
            self.assertLessEqual(len(b), TELEGRAM_LIMIT)

    # ------------------------------------------------------------------
    # T19 链接：标的名 → HL 交易页，📊TV 后缀 → TV 图表，均可点击
    # ------------------------------------------------------------------
    def test_t19_hyperliquid_and_tv_links(self):
        from ict_scanner.notifier import hyperliquid_url, tv_chart_symbol, tv_chart_url

        self.assertEqual(
            hyperliquid_url("xyz:TSLA"),
            "https://app.hyperliquid.xyz/trade/xyz:TSLA",
        )
        self.assertEqual(tv_chart_symbol("xyz:TSLA"), "HIP3XYZ:TSLAUSDC.P")
        self.assertEqual(tv_chart_symbol("xyz:GOLD"), "HIP3XYZ:GOLDUSDC.P")

        outcome = _outcome("xyz:TSLA", 1)
        blocks = build_blocks([outcome])
        joined = "\n".join(blocks)
        self.assertIn(
            "https://app.hyperliquid.xyz/trade/xyz:TSLA",
            joined,
            "标的名必须链接到 HL 交易页",
        )
        self.assertIn(
            "https://www.tradingview.com/chart/?symbol=HIP3XYZ%3ATSLAUSDC.P",
            joined,
            "推送必须保留可点击的 TV 图表后缀链接",
        )
        self.assertIn(">TSLA</a>", joined, "链接显示名应为去除 dex 前缀的资产名")
        self.assertIn("📊TV</a>", joined, "TV 后缀链接必须带 📊TV 标识")

    # ------------------------------------------------------------------
    # T30 扫荡版式：🔥动作词 + 池价单值显示 + ⚡均线簇标注 + 树状缩进
    # ------------------------------------------------------------------
    def test_t30_sweep_layout(self):
        pool = make_pool(Direction.BEAR, 176.56, formed_at_index=0)
        sweep = FvgEvent(EventType.SWEEP, pool, BASE_TIME, ma_cluster=True)
        # 空头排列（BEAR）vs 扫 EQH 看跌（BEAR）→ ✅顺日线
        outcome = SymbolOutcome("xyz:GOLD", [sweep], BASE_TIME, [], [pool],
                                last_close=175.0, daily_trend=Direction.BEAR)

        blocks = build_blocks([outcome])
        joined = "\n".join(blocks)
        self.assertIn("🔥 <b>扫荡</b>", joined, "扫荡动作词必须加粗且带 🔥 图标")
        self.assertIn("🔴做空 <code>176.56</code>", joined,
                      "池价必须单值显示（扫 EQH → 🔴做空 交易方向语义）")
        self.assertNotIn("176.56–176.56", joined, "池（bottom==top）不得显示区间格式")
        self.assertIn("⚡均线簇", joined, "ma_cluster=True 必须带均线簇标注")
        self.assertIn("✅顺日线", joined, "空头排列 + 扫 EQH 看跌 → 顺大势标注")
        self.assertIn("└ 🔥", joined, "末行事件必须用 └ 缩进")

        # 无均线簇标注时不出现 ⚡
        sweep2 = FvgEvent(EventType.SWEEP, pool, BASE_TIME, ma_cluster=False)
        outcome2 = SymbolOutcome("xyz:GOLD", [sweep2], BASE_TIME, [], [pool],
                                 last_close=175.0, daily_trend=Direction.BEAR)
        joined2 = "\n".join(build_blocks([outcome2]))
        self.assertNotIn("⚡", joined2, "ma_cluster=False 不得出现均线簇标注")

    # ------------------------------------------------------------------
    # T40 时区与延迟标注：显式时区转换（不依赖系统时区）+ ⏳ 补推标注 + 跨日前缀
    # ------------------------------------------------------------------
    def test_t40_timezone_and_staleness(self):
        tz = ZoneInfo("Asia/Shanghai")
        # BASE_TIME = 1_000_000_000_000 ms = 2001-09-09 01:46:40 UTC → GMT+8 显示 09:46
        event_dt = dt.datetime.fromtimestamp(BASE_TIME / 1000, tz)

        # 1) 显式时区转换 + 新鲜事件（delay < 40min）无 ⏳
        now_fresh = event_dt + dt.timedelta(minutes=35)  # 距确认时刻（开盘+30m）仅 5 分钟
        s = _fmt_ts(BASE_TIME, tz, now_fresh)
        self.assertEqual(s, "09:46", "GMT+8 下 BASE_TIME 必须显示 09:46（显式时区，与系统时区无关）")
        self.assertNotIn("⏳", s, "新鲜事件不得带 ⏳ 延迟标注")

        # 2) 分钟级陈旧（40 < delay < 60）→ ⏳+45m
        s45 = _fmt_ts(BASE_TIME, tz, event_dt + dt.timedelta(minutes=75))  # delay = 45min
        self.assertIn("⏳+45m", s45, "分钟级延迟必须显示 ⏳+45m")

        # 3) 小时级陈旧（delay ≥ 60）→ ⏳+2h（int 向下取整）
        s2h = _fmt_ts(BASE_TIME, tz, event_dt + dt.timedelta(hours=2, minutes=30))  # delay = 120min
        self.assertIn("⏳+2h", s2h, "小时级延迟必须显示 ⏳+2h")

        # 4) 跨日事件带 MM-DD 前缀（保留既有行为）
        next_day = event_dt + dt.timedelta(days=1)
        s_cross = _fmt_ts(BASE_TIME, tz, next_day, today=next_day.strftime("%m-%d"))
        self.assertRegex(
            s_cross.replace(" ⏳", "").strip().split(" ")[0],
            r"^\d{2}-\d{2}$",
            "跨日事件必须带 MM-DD 日期前缀",
        )

        # 5) staleness 生效性：真实 now 跑 2001 年旧 fixture → 输出必含 ⏳
        joined = "\n".join(build_blocks([_outcome("xyz:TSLA", 1)]))
        self.assertIn("⏳", joined, "远古 fixture（BASE_TIME=2001）距真实 now 必然陈旧，必须带 ⏳ 标注")

    # ------------------------------------------------------------------
    # T41 现价偏离度：📌现价(偏离%) 位于价格与时间戳之间，正负号恒显
    # ------------------------------------------------------------------
    def test_t41_last_close_deviation(self):
        # BULL 缺口区间 100–110，触发边 = bottom = 100（_ref_price 语义）
        joined = "\n".join(build_blocks([_outcome("xyz:TSLA", 1, last_close=110.0)]))
        self.assertIn("📌现价 <code>110</code>（+10.0%）", joined,
                      "现价 110 vs ref=100 必须显示（+10.0%），正号恒显")
        self.assertIn("<code>110</code>", joined, "现价必须与区间等宽格式一致（<code> 套裹）")
        line = next(l for l in joined.split("\n") if "📌现价" in l)
        self.assertLess(line.find("📌现价"), line.rfind(" · "),
                        "现价必须位于时间戳之前（事件行最后一个 · 分隔段为时间戳）")

        joined2 = "\n".join(build_blocks([_outcome("xyz:TSLA", 1, last_close=90.0)]))
        self.assertIn("📌现价 <code>90</code>（-10.0%）", joined2,
                      "现价 90 vs ref=100 必须显示（-10.0%），负号恒显")

    # ------------------------------------------------------------------
    # T42 触发边语义：_ref_price 四组合直测——MITIGATION BULL→bottom /
    # BEAR→top；SWEEP→池价（bottom==top，方向无关）
    # ------------------------------------------------------------------
    def test_t42_ref_price_trigger_edge(self):
        bull_gap = make_box(Direction.BULL, bottom=100, top=110)
        bear_gap = make_box(Direction.BEAR, bottom=100, top=110)
        pool_bull = make_pool(Direction.BULL, 176.56)
        pool_bear = make_pool(Direction.BEAR, 176.56)

        self.assertEqual(
            _ref_price(FvgEvent(EventType.MITIGATION, bull_gap, BASE_TIME)), 100.0,
            "MITIGATION BULL 触发边 = bottom（价格回踩下方缺口）",
        )
        self.assertEqual(
            _ref_price(FvgEvent(EventType.MITIGATION, bear_gap, BASE_TIME)), 110.0,
            "MITIGATION BEAR 触发边 = top（价格回抽上方缺口）",
        )
        self.assertEqual(
            _ref_price(FvgEvent(EventType.SWEEP, pool_bull, BASE_TIME)), 176.56,
            "SWEEP BULL 参考位 = 池价",
        )
        self.assertEqual(
            _ref_price(FvgEvent(EventType.SWEEP, pool_bear, BASE_TIME)), 176.56,
            "SWEEP BEAR 参考位 = 池价",
        )

    # ------------------------------------------------------------------
    # T46 顺大势标注四态：日线排列 vs SWEEP 预期交易方向（box.direction）
    #   多头+BULL → ✅顺 / 多头+BEAR → ⚠️逆 / None → ➖缠绕 / 空头+BEAR → ✅顺
    # ------------------------------------------------------------------
    def test_t46_trend_tag_four_states(self):
        pool_bull = make_pool(Direction.BULL, 100.0)
        pool_bear = make_pool(Direction.BEAR, 100.0)

        def sweep_outcome(trend, pool) -> SymbolOutcome:
            ev = FvgEvent(EventType.SWEEP, pool, BASE_TIME)
            return SymbolOutcome("xyz:GOLD", [ev], BASE_TIME, [], [pool], 99.0, trend)

        j = "\n".join(build_blocks([sweep_outcome(Direction.BULL, pool_bull)]))
        self.assertIn("✅顺日线", j, "多头排列 + 扫 EQL 看涨 → 顺大势")
        j = "\n".join(build_blocks([sweep_outcome(Direction.BULL, pool_bear)]))
        self.assertIn("⚠️逆日线", j, "多头排列 + 扫 EQH 看跌 → 逆大势")
        j = "\n".join(build_blocks([sweep_outcome(None, pool_bull)]))
        self.assertIn("➖缠绕", j, "缠绕/数据不足 → 诚实标注缠绕")
        j = "\n".join(build_blocks([sweep_outcome(Direction.BEAR, pool_bear)]))
        self.assertIn("✅顺日线", j, "空头排列 + 扫 EQH 看跌 → 顺大势")

    # ------------------------------------------------------------------
    # T47 MITIGATION 行不带顺大势标注：理念只约束扫荡交易方向，
    # MITIGATION 方向标签是缺口侧别语义，无交易方向含义
    # ------------------------------------------------------------------
    def test_t47_mitigation_no_trend_tag(self):
        outcome = _outcome("xyz:TSLA", 1, EventType.MITIGATION,
                           daily_trend=Direction.BULL)  # 排列已知也不标注
        joined = "\n".join(build_blocks([outcome]))
        self.assertNotIn("顺日线", joined, "MITIGATION 行不得出现顺/逆日线标注")
        self.assertNotIn("缠绕", joined, "MITIGATION 行不得出现缠绕标注")
        self.assertIn("🟢多头区", joined, "MITIGATION 保持缺口侧别语义标签")


if __name__ == "__main__":
    unittest.main()
