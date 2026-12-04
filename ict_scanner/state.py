"""扫描状态持久化。

关键设计（防静默漏检）：
  state 必须保存【活跃盒子 + 活跃流动性池】而不只是时间戳——窗口外形成的
  "悬空缺口 / 悬空池"不在重算窗口内，若只存时间戳，其被触及/扫荡的
  那一轮会漏检。重算时把 state 盒子/池注入对应检测器。

结构（每标的独立）：
  {
    "version": 3,
    "symbols": {
      "xyz:TSLA": {
        "last_candle_open_utc": 1699999999000,   # 最后已处理 K 线 open_time ms
        "boxes": [                                # 活跃 FVG 盒子（老→新序）
          {"direction": "BULL", "bottom": 101.0, "top": 104.0,
           "formed_at_open_time": 1699999999000}
        ],
        "pools": [                                # 活跃流动性池（bottom==top=池价）
          {"direction": "BEAR", "bottom": 176.56, "top": 176.56,
           "formed_at_open_time": 1699999999000}
        ]
      }
    }
  }

写盘原子性：tmp 文件 + os.replace（同目录，进程崩溃不留半个文件）。
读取容错：文件缺失/损坏/版本不符 → 返回空 state（冷启动降级，宁重勿漏）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .models import Box, Direction

# v3：周期 1h → 30m（时间刻度失配）+ 新增流动性池持久化，强制全量冷启动重建
_STATE_VERSION = 3


def _box_from_json(b: dict) -> Box:
    return Box(
        direction=Direction(b["direction"]),
        bottom=float(b["bottom"]),
        top=float(b["top"]),
        formed_at_open_time=int(b["formed_at_open_time"]),
    )


def _box_to_json(b: Box) -> dict:
    return {
        "direction": b.direction.value,
        "bottom": b.bottom,
        "top": b.top,
        "formed_at_open_time": b.formed_at_open_time,
    }


class ScanState:
    """内存态：symbol → (last_candle_open_utc, boxes, pools)。"""

    def __init__(self) -> None:
        self._data: dict[str, dict] = {}

    def get(self, symbol: str) -> tuple[int, list[Box], list[Box]] | None:
        """返回 (最后K线时间, 活跃盒子, 活跃池)；无记录返回 None。"""
        entry = self._data.get(symbol)
        if entry is None:
            return None
        boxes = [_box_from_json(b) for b in entry.get("boxes", [])]
        pools = [_box_from_json(p) for p in entry.get("pools", [])]
        return int(entry["last_candle_open_utc"]), boxes, pools

    def set(
        self,
        symbol: str,
        last_candle_open_utc: int,
        boxes: list[Box],
        pools: list[Box] | None = None,
    ) -> None:
        self._data[symbol] = {
            "last_candle_open_utc": last_candle_open_utc,
            "boxes": [_box_to_json(b) for b in boxes],
            "pools": [_box_to_json(p) for p in (pools or [])],
        }

    @property
    def symbol_count(self) -> int:
        return len(self._data)

    def clamp(self, cutoff_open: int) -> int:
        """游标钳制：落后于 cutoff_open 的标的推进游标到 cutoff_open（盒子/池保留）。

        昼夜切换场景（本地↔CI 交替接管）：接手方游标落后对方一整个停机周期，
        直接追赶会重推全部积压事件。钳制后只扫 cutoff 之后的近期 K 线，
        检测上下文由重算窗口下限（min_analysis_window）保证完整。
        cutoff_open 必须为周期边界对齐值（调用方保证）。返回被钳制的标的数。
        """
        clamped = 0
        for entry in self._data.values():
            if int(entry["last_candle_open_utc"]) < cutoff_open:
                entry["last_candle_open_utc"] = cutoff_open
                clamped += 1
        return clamped


def load_state(path: Path) -> ScanState:
    """加载 state；缺失/损坏/版本不符一律降级为空 state（冷启动）。"""
    state = ScanState()
    if not path.is_file():
        return state
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("version") != _STATE_VERSION:
            return state
        for symbol, entry in raw.get("symbols", {}).items():
            if not isinstance(entry, dict) or "last_candle_open_utc" not in entry:
                continue
            state.set(
                symbol,
                int(entry["last_candle_open_utc"]),
                [_box_from_json(b) for b in entry.get("boxes", [])],
                [_box_from_json(p) for p in entry.get("pools", [])],
            )
    except (json.JSONDecodeError, KeyError, ValueError, TypeError, AttributeError):
        return ScanState()  # 损坏 → 冷启动
    return state


def save_state(path: Path, state: ScanState) -> None:
    """原子落盘：tmp + os.replace。"""
    payload = {
        "version": _STATE_VERSION,
        "symbols": state._data,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
