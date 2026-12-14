"""state v4 单测 T77~T81 — 嵌套结构 roundtrip / v3 冷启动 / 按周期 clamp / 损坏容错。

不触网：临时目录落盘。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))

from fixtures import make_box, make_pool

from ict_scanner.models import Direction
from ict_scanner.state import ScanState, load_state, save_state

T0 = 1_000_000_000_000
T1 = T0 + 3_600_000       # 1h 后
T4 = T0 + 14_400_000      # 4h 后


class TestStateV4(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "state.json"

    def tearDown(self):
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # T77 同标的异周期隔离写入 + roundtrip（落盘/加载后逐单元还原）
    # ------------------------------------------------------------------
    def test_t77_nested_set_get_roundtrip(self):
        state = ScanState()
        box_1h = make_box(Direction.BULL, 101, 104, formed_at_index=1)
        pool_4h = make_pool(Direction.BEAR, 176.56, formed_at_index=2)

        state.set("xyz:TSLA", "1h", T1, [box_1h], [])
        state.set("xyz:TSLA", "4h", T4, [], [pool_4h])
        state.set("bn:XAU", "1h", T1, [], [])

        # 异周期互不影响
        self.assertEqual(state.get("xyz:TSLA", "1h")[0], T1)
        self.assertEqual(state.get("xyz:TSLA", "4h")[0], T4)
        self.assertEqual(len(state.get("xyz:TSLA", "1h")[1]), 1, "1h 盒子独立")
        self.assertEqual(state.get("xyz:TSLA", "4h")[1], [], "4h 盒子独立")
        self.assertIsNone(state.get("xyz:TSLA", "30m"), "未写入周期 → None")
        self.assertIsNone(state.get("xyz:NOPE", "1h"), "未写入标的 → None")
        self.assertEqual(state.symbol_count, 2, "标的口径：TSLA + XAU")
        self.assertEqual(state.unit_count, 3, "单元口径：TSLA×2 + XAU×1")

        save_state(self.path, state)
        loaded = load_state(self.path)
        self.assertEqual(loaded.get("xyz:TSLA", "4h"),
                         (T4, [], [pool_4h]), "roundtrip 逐单元还原（盒子/池保真）")
        self.assertEqual(loaded.get("xyz:TSLA", "1h"), (T1, [box_1h], []))
        self.assertEqual((loaded.symbol_count, loaded.unit_count), (2, 3))

    # ------------------------------------------------------------------
    # T78 v3 旧文件 / 版本不符 → 冷启动空 state
    # ------------------------------------------------------------------
    def test_t78_v3_file_cold_start(self):
        v3_payload = {
            "version": 3,
            "symbols": {
                "xyz:TSLA": {
                    "last_candle_open_utc": T0,
                    "boxes": [],
                    "pools": [],
                },
            },
        }
        self.path.write_text(json.dumps(v3_payload), encoding="utf-8")

        loaded = load_state(self.path)

        self.assertEqual(loaded.symbol_count, 0, "v3 扁平结构 → 版本不符 → 冷启动")
        self.assertEqual(loaded.unit_count, 0)

    # ------------------------------------------------------------------
    # T79 按周期 clamp：各单元按自身 interval 的 cutoff 钳制；缺周期跳过
    # ------------------------------------------------------------------
    def test_t79_clamp_per_interval(self):
        state = ScanState()
        state.set("xyz:TSLA", "1h", T0, [], [])   # 1h 落后（< cutoff_1h）→ 钳制
        state.set("xyz:TSLA", "4h", T4, [], [])   # 4h 已最新（≥ cutoff_4h）→ 不动
        state.set("bn:XAU", "4h", T0, [], [])     # cutoff 缺 4h 之外周期才跳过；此处命中 → 钳制

        cutoffs = {"1h": T1, "4h": T4}
        clamped = state.clamp(cutoffs)

        self.assertEqual(clamped, 2, "TSLA/1h 与 XAU/4h 各钳制一次")
        self.assertEqual(state.get("xyz:TSLA", "1h")[0], T1, "1h 游标推进到自身周期 cutoff")
        self.assertEqual(state.get("xyz:TSLA", "4h")[0], T4, "已达 cutoff 不回退")
        self.assertEqual(state.get("bn:XAU", "4h")[0], T4)
        # 缺周期 cutoff → 该周期单元跳过
        state.set("bn:XAU", "1h", T0, [], [])
        self.assertEqual(state.clamp({"4h": T4}), 0, "cutoff 表缺 1h → 1h 单元跳过")

    # ------------------------------------------------------------------
    # T80 损坏 JSON / 结构残缺 → 冷启动降级（宁重勿漏）
    # ------------------------------------------------------------------
    def test_t80_corrupt_file_cold_start(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(load_state(self.path).symbol_count, 0, "JSON 损坏 → 冷启动")

        self.path.write_text(json.dumps({"version": 4, "symbols": {
            "xyz:TSLA": {"intervals": {"1h": {"boxes": []}}}  # 缺 last_candle_open_utc
        }}), encoding="utf-8")
        loaded = load_state(self.path)
        self.assertEqual(loaded.symbol_count, 0, "单元残缺（缺游标）→ 跳过该单元")

        self.path.write_text(json.dumps({"version": 4, "symbols": {
            "xyz:TSLA": {"intervals": "not-a-dict"}  # intervals 结构非法
        }}), encoding="utf-8")
        self.assertEqual(load_state(self.path).symbol_count, 0, "intervals 非法 → 冷启动")

    # ------------------------------------------------------------------
    # T81 盒子/池 JSON 保真：direction 枚举 / float / int roundtrip
    # ------------------------------------------------------------------
    def test_t81_box_pool_json_fidelity(self):
        state = ScanState()
        box = make_box(Direction.BEAR, 100.5, 110.25, formed_at_index=3)
        pool = make_pool(Direction.BULL, 176.56, formed_at_index=4)
        state.set("xyz:GOLD", "4h", T4, [box], [pool])

        save_state(self.path, state)
        raw = json.loads(self.path.read_text(encoding="utf-8"))

        self.assertEqual(raw["version"], 4, "落盘版本号 = 4")
        unit = raw["symbols"]["xyz:GOLD"]["intervals"]["4h"]
        self.assertEqual(unit["boxes"][0]["direction"], "BEAR")
        self.assertEqual(unit["pools"][0]["bottom"], 176.56)

        loaded = load_state(self.path)
        got_boxes, got_pools = loaded.get("xyz:GOLD", "4h")[1:]
        self.assertEqual(got_boxes, [box])
        self.assertEqual(got_pools, [pool])


if __name__ == "__main__":
    unittest.main()
