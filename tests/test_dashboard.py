"""dashboard 单测：全量快照 / state 补全静态标的 / 未推主因标注 /
已推送与冷却标注 / 评分与 TG 推送同源 / 成交额与 hero·trigger 标记 / 冷却游标标签。

与 notifier 测试的关键差异：dashboard._collect 用真实时钟做时效判定
（无 now 注入点），事件构造一律用 int(time.time()*1000) 而非 BASE_TIME。
S/A 级达标需板块共振（≥2 同板块同向 SWEEP）→ 达标场景固定用
xyz:GOLD + bn:XAU（macro 板块）双标的。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fixtures import make_box, make_event, make_pool

from ict_scanner.config import AppConfig
from ict_scanner.dashboard import render_dashboard
from ict_scanner.models import Direction, EventType
from ict_scanner.ranking import SectorContext, SweepRef, score_event, sector_of
from ict_scanner.scanner import IntervalResult, SymbolOutcome
from ict_scanner.state import ScanState

NOW_MS = int(time.time() * 1000)


def _config(tmp: Path) -> AppConfig:
    return AppConfig(
        symbols=["xyz:GOLD", "bn:XAU"],
        timeframes=["1h", "4h"],
        timezone="Asia/Shanghai",
        dry_run=False,
        state_path=tmp / "state.json",
    )


def _sweep(symbol: str, direction: Direction = Direction.BEAR,
           pool_price: float = 100.0, last_close: float = 100.05,
           trend: Direction | None = Direction.BEAR, tf: str = "1h",
           at_ms: int = NOW_MS) -> SymbolOutcome:
    """单 SWEEP 高优候选（贴池 IN_ZONE；trend=BEAR 顺日线；interval=tf）。"""
    ev = make_event(EventType.SWEEP, make_pool(direction, pool_price),
                    now_ms=at_ms, ma_cluster=False)
    ev = replace(ev, interval=tf)
    return SymbolOutcome(symbol, [ev], trend, None, last_close)


def _render(tmp: Path, outcomes, state, pushed_refs=None, volumes=None) -> dict:
    """渲染到临时文件 → 提取内嵌 JSON → 解析返回（页面唯一数据源）。"""
    path = tmp / "dashboard.html"
    render_dashboard(outcomes, state, _config(tmp), pushed_refs or [], path, volumes)
    html = path.read_text(encoding="utf-8")
    match = re.search(r"const DATA = (.+?);\s*\n", html, re.DOTALL)
    assert match, "HTML 缺少内嵌 DATA"
    return json.loads(match.group(1).replace("<\\/", "</"))


class TestDashboard(unittest.TestCase):
    # T-D1 产物结构：JSON 可解析、统计口径正确、静态 HTML 骨架齐备
    def test_t_d1_product_structure(self):
        with tempfile.TemporaryDirectory() as tmp:
            outcomes = [_sweep("xyz:GOLD"), _sweep("bn:XAU")]
            data = _render(Path(tmp), outcomes, ScanState())
            self.assertEqual(data["universe"]["total"], 2)
            self.assertEqual(data["universe"]["hl"], 1)
            self.assertEqual(data["universe"]["bn"], 1)
            self.assertEqual(data["universe"]["fresh"], 2)
            self.assertEqual(data["stats"]["pushable"], 2)
            self.assertEqual(len(data["entries"]), 2)
            self.assertIn("ICT 流动性雷达", Path(tmp, "dashboard.html").read_text(encoding="utf-8"))

    # T-D2 state 补全：本轮无新 K 线的标的以静态条目出现（fresh=False、无现价）
    def test_t_d2_state_backfill(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = ScanState()
            state.set("bn:STATIC", "1h", NOW_MS,
                      [make_box(Direction.BULL, 90, 95, formed_at_index=0)], [])
            data = _render(Path(tmp), [_sweep("xyz:GOLD")], state)
            self.assertEqual(data["universe"]["total"], 2)
            static = next(e for e in data["entries"] if e["symbol"] == "bn:STATIC")
            self.assertFalse(static["fresh"])
            self.assertIsNone(static["close"])
            self.assertEqual(static["events"], [])
            self.assertEqual(static["rounds"]["1h"]["boxes"][0]["lo"], 90)

    # T-D3 未推主因：逆日线（aligned 按 trend 过滤为空 → 共振/广度分全无，
    # 仅 SWEEP 10 + IN_ZONE 12 + 贴池 8 = 30 分 B 级）；FORMATION → 后台事件
    def test_t_d3_block_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = make_box(Direction.BULL, 100, 110, formed_at_index=0)
            formation = make_event(EventType.FORMATION, box, now_ms=NOW_MS, ma_cluster=False)
            formation = replace(formation, interval="4h")
            outcome = _sweep("xyz:GOLD", trend=Direction.BULL)  # BEAR 扫荡 vs BULL 日线
            outcome.events.append(formation)
            data = _render(Path(tmp), [outcome], ScanState())
            by_type = {e["type"]: e for e in data["entries"][0]["events"]}
            self.assertTrue(by_type["SWEEP"]["why"].startswith("B级·"))
            self.assertEqual(by_type["SWEEP"]["score"], 30)
            self.assertEqual(by_type["FORMATION"]["why"], "后台事件")
            self.assertIsNone(by_type["FORMATION"]["score"])

    # T-D4 已推送标注：pushed_refs 命中 → why="已推送"（双标的共振达标 S/A 级）
    def test_t_d4_pushed_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = _sweep("xyz:GOLD"), _sweep("bn:XAU")
            open_time = a.events[0].candle_open_time
            data = _render(Path(tmp), [a, b], ScanState(),
                           pushed_refs=[("xyz:GOLD", "1h", open_time)])
            gold = next(e for e in data["entries"] if e["symbol"] == "xyz:GOLD")
            self.assertEqual(gold["events"][0]["why"], "已推送")
            self.assertEqual(data["stats"]["pushed"], 1)

    # T-D5 评分同源：仪表盘 score == ranking.score_event 手工复算（同 ctx 公式）
    def test_t_d5_score_consistency(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = _sweep("xyz:GOLD"), _sweep("bn:XAU")
            data = _render(Path(tmp), [a, b], ScanState())
            gold = next(e for e in data["entries"] if e["symbol"] == "xyz:GOLD")
            sweeps = tuple(SweepRef(o.symbol, o.events[0].box.direction,
                                    o.events[0].candle_open_time)
                           for o in (a, b))
            manual = score_event(a.events[0], a, SectorContext(sweeps, 2))
            self.assertEqual(gold["events"][0]["score"], manual)
            self.assertEqual(gold["events"][0]["grade"], "S")  # 90 分：共振齐备

    # T-D6 冷却标注：游标 = 事件时间（差 0 < 周期×2）→ why="冷却中"；未推送标注不出现
    def test_t_d6_cooldown_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = _sweep("xyz:GOLD"), _sweep("bn:XAU")
            state = ScanState()
            state.set("xyz:GOLD", "1h", NOW_MS, [], [],
                      last_pushed_open=a.events[0].candle_open_time)
            data = _render(Path(tmp), [a, b], state)
            gold = next(e for e in data["entries"] if e["symbol"] == "xyz:GOLD")
            self.assertEqual(gold["events"][0]["why"], "冷却中")
            xau = next(e for e in data["entries"] if e["symbol"] == "bn:XAU")
            self.assertNotEqual(xau["events"][0]["why"], "冷却中")  # 异标的冷却互不影响

    # T-D7 板块归属：GOLD/XAU 同 macro 组，页面板块计数正确
    def test_t_d7_sector_grouping(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = _render(Path(tmp), [_sweep("xyz:GOLD"), _sweep("bn:XAU")], ScanState())
            self.assertEqual(data["sectors"]["counts"].get("macro"), 2)
            self.assertTrue(all(e["sector"] == sector_of("xyz:GOLD")
                                for e in data["entries"]))

    # T-D8 占位符零残留：Python 侧变量必须全部注入（T-D1 首版 bug：JS 引用
    # 未注入的 _REFRESH_SECONDS → ReferenceError → 整页空白）
    def test_t_d8_no_placeholder_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "dashboard.html")
            render_dashboard([_sweep("xyz:GOLD")], ScanState(),
                             _config(Path(tmp)), [], path)
            html = path.read_text(encoding="utf-8")
            for token in ("__DATA__", "__REFRESH_S__"):
                self.assertNotIn(token, html)
            self.assertIn("const REFRESH_S = 60;", html)

    # T-D9 成交额注入：volumes 按 canonical 名对齐（未提供/缺失 → None）
    def test_t_d9_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            outcomes = [_sweep("xyz:GOLD"), _sweep("bn:XAU")]
            data = _render(Path(tmp), outcomes, ScanState(),
                           volumes={"xyz:GOLD": 1.5e8, "bn:XAU": 2.3e7})
            by = {e["symbol"]: e for e in data["entries"]}
            self.assertEqual(by["xyz:GOLD"]["volume"], 1.5e8)
            self.assertEqual(by["bn:XAU"]["volume"], 2.3e7)
            # 未提供 volumes → 全部留空（排序降级）
            data2 = _render(Path(tmp), outcomes, ScanState())
            self.assertTrue(all(e["volume"] is None for e in data2["entries"]))

    # T-D10 hero/trigger 标记：S 级共振 → hero+top_grade+max_score；
    # 静态条目（无事件）恒 False/None
    def test_t_d10_hero_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = ScanState()
            state.set("bn:STATIC", "1h", NOW_MS,
                      [make_box(Direction.BULL, 90, 95, formed_at_index=0)], [])
            data = _render(Path(tmp), [_sweep("xyz:GOLD"), _sweep("bn:XAU")], state)
            gold = next(e for e in data["entries"] if e["symbol"] == "xyz:GOLD")
            self.assertTrue(gold["hero"])
            self.assertTrue(gold["trigger"])
            self.assertEqual(gold["top_grade"], "S")
            self.assertEqual(gold["max_score"], 90)
            self.assertEqual(data["stats"]["hero_syms"], 2)
            static = next(e for e in data["entries"] if e["symbol"] == "bn:STATIC")
            self.assertFalse(static["hero"])
            self.assertFalse(static["trigger"])
            self.assertIsNone(static["max_score"])
            self.assertIsNone(static["top_grade"])

    # T-D11 冷却游标标签：rounds[tf].pushed 本地时间短标签（详情弹层"上次触发"）
    def test_t_d11_rounds_pushed_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = _sweep("xyz:GOLD"), _sweep("bn:XAU")
            # fixture 默认空 rounds → 补 1h 单元以便断言 pushed 标签
            a.rounds = {"1h": IntervalResult("1h", NOW_MS, 100.05, [], [])}
            b.rounds = {"1h": IntervalResult("1h", NOW_MS, 100.05, [], [])}
            state = ScanState()
            state.set("xyz:GOLD", "1h", NOW_MS, [], [],
                      last_pushed_open=a.events[0].candle_open_time)
            data = _render(Path(tmp), [a, b], state)
            gold = next(e for e in data["entries"] if e["symbol"] == "xyz:GOLD")
            self.assertIsNotNone(gold["rounds"]["1h"]["pushed"])
            self.assertRegex(gold["rounds"]["1h"]["pushed"], r"^\d{2}-\d{2} \d{2}:\d{2}$")
            xau = next(e for e in data["entries"] if e["symbol"] == "bn:XAU")
            self.assertIsNone(xau["rounds"]["1h"]["pushed"])

    # T-D12 断档警示：alert/hint 元素 + 本机责任窗口常量 + generated 新鲜度逻辑
    # （夜班窗口 >40min → 红色警示；白班窗口 → 中性提示不误报——纯 JS 运行时行为，
    # 模板断言防元素/引用缺失回归，同 T-D8 教训）
    def test_t_d12_staleness_alert(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "dashboard.html")
            render_dashboard([_sweep("xyz:GOLD")], ScanState(),
                             _config(Path(tmp)), [], path)
            html = path.read_text(encoding="utf-8")
            for frag in ('id="alert"', 'id="hint"', "LOCAL_FROM", "inLocalWindow",
                         "分钟未成功扫描", "CI 白班接管中"):
                self.assertIn(frag, html)
            ids_needed = set(re.findall(r'getElementById\("(\w+)"\)', html))
            ids_have = set(re.findall(r'id="(\w+)"', html))
            self.assertFalse(ids_needed - ids_have, f"缺失元素 id: {ids_needed - ids_have}")


if __name__ == "__main__":
    unittest.main()
