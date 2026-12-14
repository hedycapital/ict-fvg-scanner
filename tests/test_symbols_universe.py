"""symbols 双源解析单测 T70~T76 — 重叠去重 / 门槛截断 / 白名单透传 / 降级 / 域判定。

不触网：FakeHl/FakeBn 鸭子类型注入 resolve_symbols。
"""

from __future__ import annotations

import os
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO

sys.path.insert(0, os.path.dirname(__file__))

from ict_scanner.binance_client import BinanceError
from ict_scanner.config import AppConfig
from ict_scanner.symbols import BN_PREFIX, is_binance, normalize_symbol, resolve_symbols


class FakeHl:
    """鸭子类型替代 HyperliquidClient（仅 get_dex_markets）。"""

    def __init__(self, markets=None, error=False):
        self._markets = markets or []
        self._error = error

    def get_dex_markets(self, dex):
        if self._error:
            raise RuntimeError("hl down")
        return self._markets  # [(name, dayNtlVlm, isDelisted)]


class FakeBn:
    """鸭子类型替代 BinanceClient（仅 get_tradfi_markets）。"""

    def __init__(self, markets=None, error=False):
        self._markets = markets or []
        self._error = error

    def get_tradfi_markets(self):
        if self._error:
            raise BinanceError("bn down")
        return self._markets  # [(base, fapiSymbol, quoteVolume)]


def _config(**kw) -> AppConfig:
    return AppConfig(min_volume_usdc=kw.pop("min_volume_usdc", 1_000_000),
                     top_n=kw.pop("top_n", 0), **kw)


HL_MARKETS = [
    ("xyz:TSLA", 5e6, False),
    ("xyz:GOLD", 4e6, False),
    ("xyz:DEAD", 9e6, True),      # 已下架 → 剔除
    ("xyz:LOW", 0.5e6, False),    # 低于门槛 → 剔除
]
BN_MARKETS = [
    ("TSLA", "TSLAUSDT", 9e6),    # HL 重叠 → 去重剔除
    ("XAU", "XAUUSDT", 8e6),      # HL 无（GOLD≠XAU）→ 保留
    ("QQQ", "QQQUSDT", 7e6),
    ("LOWBN", "LOWBNUSDT", 0.5e6),  # 低于门槛 → 剔除
]


class TestSymbolsUniverse(unittest.TestCase):
    # ------------------------------------------------------------------
    # T70 全宇宙合并：HL 过滤链不变 + BN 门槛/截断 + base 去重（HL 优先）
    # ------------------------------------------------------------------
    def test_t70_universe_merge_dedup_by_base(self):
        syms = resolve_symbols(_config(), FakeHl(HL_MARKETS), FakeBn(BN_MARKETS))

        self.assertIn("xyz:TSLA", syms)
        self.assertIn("xyz:GOLD", syms)
        self.assertNotIn("xyz:DEAD", syms, "已下架剔除")
        self.assertNotIn("xyz:LOW", syms, "HL 门槛剔除")
        self.assertIn(f"{BN_PREFIX}XAU", syms, "GOLD≠XAU：无别名映射各自保留")
        self.assertIn(f"{BN_PREFIX}QQQ", syms)
        self.assertNotIn(f"{BN_PREFIX}TSLA", syms, "base 重叠 → 只留 HL")
        self.assertNotIn(f"{BN_PREFIX}LOWBN", syms, "BN 门槛剔除")
        self.assertEqual(len(syms), len(set(syms)), "合并结果无重复")

    # ------------------------------------------------------------------
    # T71 BN Top N 独立截断：截断先于去重（计划决策序：门槛→截断→HL 去重），
    # 名额可能被 HL 重叠吃掉；HL 集合不受 BN Top N 影响
    # ------------------------------------------------------------------
    def test_t71_bn_top_n_independent(self):
        # top_n=2 → bn:TSLA(9M)+bn:XAU(8M) 入选 → TSLA 被 HL 去重 → 恰剩 bn:XAU
        syms = resolve_symbols(_config(top_n=2), FakeHl(HL_MARKETS), FakeBn(BN_MARKETS))

        bn_part = [s for s in syms if is_binance(s)]
        self.assertEqual(bn_part, [f"{BN_PREFIX}XAU"],
                         "Top N 截断在去重前执行：重叠名额被 HL 吃掉，补集仅剩 XAU")
        self.assertIn("xyz:TSLA", syms, "HL 集合不受 BN Top N 影响")

        # top_n=1 → 恰 bn:TSLA 入选 → 被 HL 去重 → BN 部分为空（诚实呈现截断语义）
        syms1 = resolve_symbols(_config(top_n=1), FakeHl(HL_MARKETS), FakeBn(BN_MARKETS))
        self.assertEqual([s for s in syms1 if is_binance(s)], [])

    # ------------------------------------------------------------------
    # T72 白名单短路：bn: 前缀透传，裸名默认 xyz 域，双域混合可用
    # ------------------------------------------------------------------
    def test_t72_whitelist_passthrough(self):
        cfg = _config(symbols=["bn:TSLA", "GOLD"])

        syms = resolve_symbols(cfg, FakeHl(error=True), FakeBn(error=True))

        self.assertEqual(syms, ["bn:TSLA", "xyz:GOLD"],
                         "白名单短路：不触网（双源故障也不影响）；bn: 透传 + 裸名补 xyz")

    # ------------------------------------------------------------------
    # T73 BN 降级：BinanceError → warn + HL-only；HL 失败维持抛异常
    # ------------------------------------------------------------------
    def test_t73_bn_failure_degrades_to_hl_only(self):
        buf = StringIO()
        with redirect_stdout(buf):
            syms = resolve_symbols(_config(), FakeHl(HL_MARKETS), FakeBn(error=True))

        self.assertEqual(syms, ["xyz:TSLA", "xyz:GOLD"], "BN 故障 → 降级 HL-only")
        self.assertIn("降级 HL-only", buf.getvalue(), "降级必须显式告警")

        with self.assertRaises(RuntimeError):
            resolve_symbols(_config(), FakeHl(error=True), FakeBn(BN_MARKETS))

    # ------------------------------------------------------------------
    # T74 normalize_symbol：前缀小写 + asset 大写 + bn: 域透传
    # ------------------------------------------------------------------
    def test_t74_normalize_symbol(self):
        self.assertEqual(normalize_symbol("tsla", "xyz"), "xyz:TSLA")
        self.assertEqual(normalize_symbol("BN:tsla", "xyz"), "bn:TSLA")
        self.assertEqual(normalize_symbol("xyz:gold", "xyz"), "xyz:GOLD")

    # ------------------------------------------------------------------
    # T75 is_binance 域判定 + BN_PREFIX 契约
    # ------------------------------------------------------------------
    def test_t75_is_binance(self):
        self.assertTrue(is_binance("bn:TSLA"))
        self.assertFalse(is_binance("xyz:TSLA"))
        self.assertFalse(is_binance("TSLAUSDT"))
        self.assertEqual(BN_PREFIX, "bn:")

    # ------------------------------------------------------------------
    # T76 HL Top N 与门槛联合：top_n 截断发生在门槛过滤之后（语义与 v5 一致）
    # ------------------------------------------------------------------
    def test_t76_hl_threshold_then_top_n(self):
        markets = [(f"xyz:S{i}", (10 - i) * 1e6, False) for i in range(5)]
        syms = resolve_symbols(_config(min_volume_usdc=3e6, top_n=2),
                               FakeHl(markets), FakeBn(error=True))

        self.assertEqual(syms, ["xyz:S0", "xyz:S1"],
                         "门槛（≥3M 剔除 S3/S4）先于 Top N 截断")


if __name__ == "__main__":
    unittest.main()
