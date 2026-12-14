"""扫描状态持久化（v4：多周期嵌套结构）。

关键设计（防静默漏检）：
  state 必须保存【活跃盒子 + 活跃流动性池】而不只是时间戳——窗口外形成的
  "悬空缺口 / 悬空池"不在重算窗口内，若只存时间戳，其被触及/扫荡的
  那一轮会漏检。重算时把 state 盒子/池注入对应检测器。

结构（标的 × 周期 双维度，v4 起每标的每周期独立游标/盒子/池）：
  {
    "version": 4,
    "symbols": {
      "xyz:TSLA": {
        "intervals": {
          "1h": {
            "last_candle_open_utc": 1699999999000,   # 该周期最后已处理 K 线 open_time ms
            "boxes": [                                # 活跃 FVG 盒子（老→新序）
              {"direction": "BULL", "bottom": 101.0, "top": 104.0,
               "formed_at_open_time": 1699999999000}
            ],
            "pools": [                                # 活跃流动性池（bottom==top=池价）
              {"direction": "BEAR", "bottom": 176.56, "top": 176.56,
               "formed_at_open_time": 1699999999000}
            ]
          },
          "4h": {
            "last_candle_open_utc": 1700000000000,
            "boxes": [...],
            "pools": [...],
            "last_pushed_open_utc": 1700000000000   # 可选：冷却游标（该周期
                                                    # 最后一次推送事件 open_time）
          }
        }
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

# v4：1h/4h 双周期（v3 单周期扁平结构 → 按周期嵌套分桶），强制全量冷启动重建
_STATE_VERSION = 4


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
    """内存态：symbol → {interval → (last_candle_open_utc, boxes, pools)}。"""

    def __init__(self) -> None:
        self._data: dict[str, dict] = {}

    def get(self, symbol: str, interval: str) -> tuple[int, list[Box], list[Box]] | None:
        """返回 (最后K线时间, 活跃盒子, 活跃池)；该标的该周期无记录返回 None。"""
        entry = self._data.get(symbol)
        if entry is None:
            return None
        unit = entry.get("intervals", {}).get(interval)
        if unit is None:
            return None
        boxes = [_box_from_json(b) for b in unit.get("boxes", [])]
        pools = [_box_from_json(p) for p in unit.get("pools", [])]
        return int(unit["last_candle_open_utc"]), boxes, pools

    def get_pushed(self, symbol: str, interval: str) -> int | None:
        """冷却游标：该 (标的, 周期) 最后一次推送事件的 open_time；从未推送 → None。"""
        entry = self._data.get(symbol)
        if entry is None:
            return None
        unit = entry.get("intervals", {}).get(interval)
        if unit is None:
            return None
        pushed = unit.get("last_pushed_open_utc")
        return int(pushed) if pushed is not None else None

    def set(
        self,
        symbol: str,
        interval: str,
        last_candle_open_utc: int,
        boxes: list[Box],
        pools: list[Box] | None = None,
        last_pushed_open: int | None = None,
    ) -> None:
        """写入单 (标的, 周期) 单元；同标的异周期互不影响。

        last_pushed_open（冷却游标）：None = 保留旧值（本轮该周期未推送，
        scanner 常规写回路径）；int = 本轮该周期推送成功，覆盖游标。
        """
        entry = self._data.setdefault(symbol, {"intervals": {}})
        old_pushed = entry["intervals"].get(interval, {}).get("last_pushed_open_utc")
        unit = {
            "last_candle_open_utc": last_candle_open_utc,
            "boxes": [_box_to_json(b) for b in boxes],
            "pools": [_box_to_json(p) for p in (pools or [])],
        }
        pushed = old_pushed if last_pushed_open is None else last_pushed_open
        if pushed is not None:
            unit["last_pushed_open_utc"] = pushed
        entry["intervals"][interval] = unit

    def symbols(self) -> list[str]:
        """全部标的键（仪表盘全量展示等只读遍历用）。"""
        return list(self._data)

    def intervals_of(self, symbol: str) -> list[str]:
        """该标的已记录的周期列表；无记录 → []。"""
        entry = self._data.get(symbol)
        return list(entry.get("intervals", {})) if entry else []

    @property
    def symbol_count(self) -> int:
        """标的数（推送统计口径：与宇宙标的对齐）。"""
        return len(self._data)

    @property
    def unit_count(self) -> int:
        """(标的, 周期) 单元数（钳制日志/进度口径）。"""
        return sum(len(e.get("intervals", {})) for e in self._data.values())

    def clamp(self, cutoff_by_interval: dict[str, int]) -> int:
        """游标钳制：落后于所属周期 cutoff 的单元推进游标（盒子/池保留）。

        昼夜切换场景（本地↔CI 交替接管）：接手方游标落后对方一整个停机周期，
        直接追赶会重推全部积压事件。每周期独立 cutoff（1h/4h 边界刻度不同），
        单元按自身 interval 查表钳制；cutoff_by_interval 缺该周期 → 跳过不钳制。
        cutoff_open 必须为该周期边界对齐值（调用方保证）。返回被钳制的单元数。
        """
        clamped = 0
        for entry in self._data.values():
            for tf, unit in entry.get("intervals", {}).items():
                cutoff = cutoff_by_interval.get(tf)
                if cutoff is None:
                    continue
                if int(unit["last_candle_open_utc"]) < cutoff:
                    unit["last_candle_open_utc"] = cutoff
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
            intervals = entry.get("intervals", {}) if isinstance(entry, dict) else {}
            for tf, unit in intervals.items():
                if not isinstance(unit, dict) or "last_candle_open_utc" not in unit:
                    continue
                state.set(
                    symbol,
                    tf,
                    int(unit["last_candle_open_utc"]),
                    [_box_from_json(b) for b in unit.get("boxes", [])],
                    [_box_from_json(p) for p in unit.get("pools", [])],
                    last_pushed_open=(
                        int(unit["last_pushed_open_utc"])
                        if unit.get("last_pushed_open_utc") is not None else None
                    ),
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
