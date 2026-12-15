"""可视化仪表盘 v2 —— 每轮扫描生成自包含 dashboard.html（数据内嵌监控矩阵）。

形态契约（KISS/YAGNI）：零依赖（纯标准库）、零常驻进程（静态文件覆盖更新）、
浏览器固定标签页 JS 每 60s location.reload() 自刷新即最新（file:// 禁 fetch，
防闪烁走 localStorage 上轮快照 diff：变化卡片 1.2s 边框过渡 + 顶栏"本轮变动 N"）。
展示全量标的与全部事件——含 TG 四重门槛（S/A 级 · 顺日线 · SWEEP · 可入场）
滤除的部分，每个可推送事件标注未推送主因，回答"为什么这条没推给我"。

数据契约：
  outcomes     本轮动态（事件/现价/日线/rounds；仅本轮有新 K 线的标的）
  state        全量静态（本轮未刷新标的的 boxes/pools 快照 + 冷却游标）
  pushed_refs  本轮实际推送行 [(symbol, tf, open_time)]（标注"已推送"）
  volumes      24h 成交额 {symbol: usd}（排序用；缺省 None → 量列留空、量排序降级）

评分与 TG 推送同源（ranking.score_event / grade / zone_status / is_stale）——
仪表盘分数与推送门槛判定可互证。共振上下文构建与 notifier.build_report
第 2 步同构（板块内新鲜 SWEEP → SectorContext）。

v2 交互：顶栏倒计时+暂停自刷新；快捷筛选 chips + 关键词搜索；排序四模式
（默认/成交额/信号优先/来源）；板块手风琴（有触发/S·A 的板块自动展开）；
卡片三行极简（标的行 / 1h 行 / 4h 行，无数据行不渲染）；点击卡片弹详情
（价位区间/共振得分/未推主因/上次触发时间/复制代号）。

页面为纯展示层，深色护眼；方向语义与推送一致：BULL=绿 / BEAR=红。
倒计时假设浏览器本地时区 == config.timezone（生成时间按本地解析）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .config import AppConfig
from .models import EventType, FvgEvent, PUSHABLE_EVENT_TYPES, interval_to_ms, zone_status
from .notifier import PUSH_COOLDOWN_FACTOR
from .ranking import (
    SECTOR_MAP,
    SECTOR_ORDER,
    SectorContext,
    SweepRef,
    grade,
    is_stale,
    score_event,
    sector_of,
)
from .state import ScanState
from .symbols import is_binance

if TYPE_CHECKING:
    from .scanner import SymbolOutcome  # 仅供注解；运行时经 scanner 局部导入本模块，避免循环

_REFRESH_SECONDS = 60  # 页面自刷新周期（扫描周期 30min，60s 轮询足够实时）


# ── 数据收集 ─────────────────────────────────────────────────────────────────


def _sector_ctxs(entries: list[tuple[SymbolOutcome, list[FvgEvent]]]) -> dict[str, SectorContext]:
    """板块共振上下文（与 notifier.build_report 第 2 步同构，评分输入一致）。"""
    by_sector: dict[str, list[tuple[SymbolOutcome, list[FvgEvent]]]] = {}
    for o, fresh in entries:
        by_sector.setdefault(sector_of(o.symbol), []).append((o, fresh))
    ctxs: dict[str, SectorContext] = {}
    for key, group in by_sector.items():
        sweeps = [
            SweepRef(o.symbol, e.box.direction, e.candle_open_time)
            for o, fresh in group
            for e in fresh
            if e.event_type is EventType.SWEEP
        ]
        ctxs[key] = SectorContext(tuple(sweeps), len(group))
    return ctxs


def _block_reason(
    ev: FvgEvent, o: SymbolOutcome, score: int, now_ms: int,
    last_pushed: int | None, tf_ms: int, pushed_keys: set[tuple[str, str, int]],
    cooldown_factor: int,
) -> str:
    """未推送主因（单选，按 TG 四重门槛 + 冷却的判定顺序取第一个命中的）。"""
    if ev.event_type not in PUSHABLE_EVENT_TYPES:
        return "后台事件"
    if is_stale(ev, o.last_close, now_ms):
        return "已陈旧"
    if grade(score) not in ("S", "A"):
        return f"B级·{score}分"
    if o.daily_trend is None:
        return "日线缠绕"
    if o.daily_trend is not ev.box.direction:
        return "逆日线"
    if ev.event_type is not EventType.SWEEP:
        return "非扫荡"
    z = zone_status(ev, o.last_close)
    if z.value.endswith("已失效"):
        return "已失效"
    if z.value.endswith("已远离"):
        return "已远离"
    if (o.symbol, ev.interval, ev.candle_open_time) in pushed_keys:
        return "已推送"
    if last_pushed is not None and ev.candle_open_time - last_pushed < tf_ms * cooldown_factor:
        return "冷却中"
    return "✓待推"


def _event_row(
    ev: FvgEvent, o: SymbolOutcome, ctx: SectorContext | None, state: ScanState,
    now_ms: int, pushed_keys: set[tuple[str, str, int]], tz: ZoneInfo,
) -> dict:
    """单事件 → 展示行（可推送事件带评分与未推主因；后台事件仅记录）。"""
    row = {
        "type": ev.event_type.value,
        "dir": ev.box.direction.value,
        "tf": ev.interval,
        "lo": ev.box.bottom,
        "hi": ev.box.top,
        "t": datetime.fromtimestamp(ev.candle_open_time / 1000, tz).strftime("%m-%d %H:%M"),
        "ma": ev.ma_cluster,
    }
    if ev.event_type not in PUSHABLE_EVENT_TYPES:
        row.update(score=None, grade=None, zone="", why="后台事件")
        return row
    tf_ms = interval_to_ms(ev.interval)  # 可推送事件必有周期标注（scanner 打标）
    last_pushed = state.get_pushed(o.symbol, ev.interval)
    score = score_event(ev, o, ctx) if ctx is not None else 0
    row.update(
        score=score,
        grade=grade(score),
        zone=zone_status(ev, o.last_close).value,
        why=_block_reason(ev, o, score, now_ms, last_pushed, tf_ms,
                          pushed_keys, PUSH_COOLDOWN_FACTOR),
    )
    return row


def _pushed_label(symbol: str, tf: str, state: ScanState, tz: ZoneInfo) -> str | None:
    """该 (标的, 周期) 冷却游标 → 本地时间短标签；从未推送 → None。"""
    t = state.get_pushed(symbol, tf)
    return datetime.fromtimestamp(t / 1000, tz).strftime("%m-%d %H:%M") if t is not None else None


def _rounds_view(rounds_items, symbol: str, state: ScanState, tz: ZoneInfo) -> dict:
    """(周期 → IntervalResult) 或 (周期 → state 单元) → 统一 rounds 视图。

    两种来源同构：动态 (tf, r) 带 last_open/boxes/pools；静态 (tf, unit) 三元组。
    附冷却游标标签（详情弹层"上次触发"展示）。
    """
    view = {}
    for tf, unit in rounds_items:
        last_open, boxes, pools = (
            (unit.last_open, unit.boxes, unit.pools)
            if hasattr(unit, "last_open") else unit
        )
        view[tf] = {
            "lo": last_open,
            "boxes": [{"dir": b.direction.value, "lo": b.bottom, "hi": b.top} for b in boxes],
            "pools": [p.bottom for p in pools],
            "pushed": _pushed_label(symbol, tf, state, tz),
        }
    return view


def _outcome_entry(o: SymbolOutcome, ctxs: dict[str, SectorContext], state: ScanState,
                   now_ms: int, pushed_keys: set[tuple[str, str, int]], tz: ZoneInfo,
                   volumes: dict[str, float] | None) -> dict:
    """本轮动态标的 → 完整条目（事件评分 + 周期快照 + hero/trigger 标记）。"""
    ctx = ctxs.get(sector_of(o.symbol))
    events = [
        _event_row(e, o, ctx, state, now_ms, pushed_keys, tz)
        for e in o.events
    ]
    entry = {
        "symbol": o.symbol,
        "sector": sector_of(o.symbol),
        "source": "BN" if is_binance(o.symbol) else "HL",
        "fresh": True,
        "close": o.last_close,
        "trend": o.daily_trend.value if o.daily_trend else "",
        "ma20": o.ma20_dev_pct,
        "volume": volumes.get(o.symbol) if volumes else None,
        "rounds": _rounds_view(o.rounds.items(), o.symbol, state, tz),
        "events": events,
    }
    entry.update(_signal_flags(events))
    return entry


def _stale_entry(symbol: str, state: ScanState, tz: ZoneInfo,
                 volumes: dict[str, float] | None) -> dict:
    """本轮未刷新标的 → 静态条目（state 快照；无现价/事件，缺口距离留空）。"""
    rounds_items = []
    for tf in state.intervals_of(symbol):
        unit = state.get(symbol, tf)
        if unit is not None:
            rounds_items.append((tf, unit))
    entry = {
        "symbol": symbol,
        "sector": sector_of(symbol),
        "source": "BN" if is_binance(symbol) else "HL",
        "fresh": False,
        "close": None,
        "trend": "",
        "ma20": None,
        "volume": volumes.get(symbol) if volumes else None,
        "rounds": _rounds_view(rounds_items, symbol, state, tz),
        "events": [],
    }
    entry.update(_signal_flags([]))
    return entry


def _signal_flags(events: list[dict]) -> dict:
    """卡片级信号标记（数据层一次算好，JS 只渲染不重复判定）。

    trigger：存在可推送事件（score 非 None）→ 触发筛选/板块展开依据。
    hero：存在 S/A 级事件 → 色条/S·A 筛选/胶囊。
    max_score/top_grade：最高分事件摘要（胶囊文本）。
    """
    scored = [e for e in events if e["grade"] in ("S", "A")]
    top = max(scored, key=lambda e: e["score"]) if scored else None
    return {
        "trigger": any(e["score"] is not None for e in events),
        "hero": bool(scored),
        "max_score": top["score"] if top else None,
        "top_grade": top["grade"] if top else None,
    }


def _next_scan_label(tz: ZoneInfo) -> str:
    """下轮任务计划扫描时点（:05/:35 边界，本地时区展示）。"""
    now = datetime.now(tz)
    slot = (now.replace(second=0, microsecond=0) + timedelta(minutes=1))
    minute = slot.minute
    if minute < 5:
        target = slot.replace(minute=5)
    elif minute < 35:
        target = slot.replace(minute=35)
    else:
        target = (slot + timedelta(hours=1)).replace(minute=5)
    return target.strftime("%H:%M")


def _collect(outcomes: list[SymbolOutcome], state: ScanState, config: AppConfig,
             pushed_refs: list[tuple[str, str, int]],
             volumes: dict[str, float] | None = None) -> dict:
    """全部数据 → JSON 可序列化 dict（页面唯一数据源）。"""
    tz = ZoneInfo(config.timezone)
    now_ms = int(datetime.now(tz).timestamp() * 1000)
    pushed_keys = {ref for ref in pushed_refs}

    fresh_filtered = [
        (o, [e for e in o.events
             if e.event_type in PUSHABLE_EVENT_TYPES and not is_stale(e, o.last_close, now_ms)])
        for o in outcomes
    ]
    ctxs = _sector_ctxs([x for x in fresh_filtered if x[1]])

    entries = [
        _outcome_entry(o, ctxs, state, now_ms, pushed_keys, tz, volumes)
        for o in outcomes
    ]
    shown = {o.symbol for o in outcomes}
    entries.extend(_stale_entry(s, state, tz, volumes) for s in state.symbols() if s not in shown)

    # 板块排序：SECTOR_ORDER 序；组内按 标的名 排（确定性；量/信号排序由 JS 运行时切换）
    rank = {key: i for i, (key, _, _) in enumerate(SECTOR_ORDER)}
    entries.sort(key=lambda e: (rank.get(e["sector"], 99), e["symbol"]))

    ev_rows = [e for en in entries for e in en["events"]]
    sector_counts: dict[str, int] = {}
    for en in entries:
        sector_counts[en["sector"]] = sector_counts.get(en["sector"], 0) + 1

    return {
        "generated": datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S"),
        "tz": config.timezone,
        "mode": "DRY_RUN" if config.dry_run else "LIVE",
        "next_scan": _next_scan_label(tz),
        "universe": {
            "total": len(entries),
            "fresh": sum(1 for e in entries if e["fresh"]),
            "hl": sum(1 for e in entries if e["source"] == "HL"),
            "bn": sum(1 for e in entries if e["source"] == "BN"),
        },
        "stats": {
            "events": len(ev_rows),
            "pushable": sum(1 for e in ev_rows if e["score"] is not None),
            "s_or_a": sum(1 for e in ev_rows if e["grade"] in ("S", "A")),
            "pushed": len(pushed_refs),
            "trigger_syms": sum(1 for e in entries if e["trigger"]),
            "hero_syms": sum(1 for e in entries if e["hero"]),
        },
        "sectors": {"order": [k for k, _, _ in SECTOR_ORDER],
                    "labels": {k: v for k, v, _ in SECTOR_ORDER},
                    "counts": sector_counts,
                    "map": SECTOR_MAP},
        "entries": entries,
    }


# ── 页面模板（v2 监控矩阵：顶栏/筛选 chips/手风琴网格/三行卡片/详情弹层）──────

_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ICT 流动性雷达 · 全量仪表盘</title>
<style>
:root{
  --bg:#0B0E14;--card:#121722;--card2:#182030;
  --line:rgba(255,255,255,.07);--fg:#E6EDF3;--dim:#6E7B8B;
  --up:#3FB950;--dn:#F85149;--s:#F0883E;--a:#E5534B;
  --gold:#E3B341;--pool:#39C5CF;--hl:#A371F7;--bn:#D29922;
}
html{background:var(--bg)}  /* reload 白闪消除 */
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
  font:13px/1.45 "Segoe UI",system-ui,sans-serif;padding:12px 14px 24px}
.num{font-variant-numeric:tabular-nums}
button{background:var(--card2);color:var(--fg);border:1px solid var(--line);
  border-radius:6px;padding:2px 8px;cursor:pointer;font-size:12px}
button:hover{background:#1F2937}
input,select{background:var(--card2);color:var(--fg);border:1px solid var(--line);
  border-radius:6px;padding:3px 8px;font-size:12px}
input:focus,select:focus{outline:1px solid var(--hl)}
.dim{color:var(--dim)}.up{color:var(--up)}.dn{color:var(--dn)}

/* ── 顶栏单行 ── */
header{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px}
.brand{font-size:16px;font-weight:700;white-space:nowrap}
.mode{font-size:11px;padding:1px 8px;border-radius:10px;margin-left:6px;vertical-align:2px}
.mode.live{background:#12261E;color:var(--up);border:1px solid #1E4634}
.mode.dry{background:#2B2410;color:var(--gold);border:1px solid #4D3F14}
.kpis{display:flex;gap:6px;flex-wrap:wrap}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:6px;
  padding:2px 9px;font-size:12px;white-space:nowrap}
.kpi b{font-weight:600}
.kpi.hot b{color:var(--s)}
.chg{font-size:12px;color:var(--s);min-width:88px}
.clock{display:flex;align-items:center;gap:8px;margin-left:auto}
.cbar{width:110px;height:5px;background:var(--card2);border-radius:3px;overflow:hidden}
.cbar i{display:block;height:100%;background:var(--hl);width:0%}
#cd{font-size:12px;color:var(--dim);min-width:52px;text-align:right}
.alert{display:none;background:rgba(229,83,75,.14);border:1px solid rgba(229,83,75,.4);
  color:var(--a);border-radius:8px;padding:6px 12px;margin-bottom:10px;font-size:13px;font-weight:600}
.hint{display:none;color:var(--dim);font-size:12px;margin:-4px 0 10px}

/* ── 筛选栏 ── */
.fl{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:12px}
.chip{background:var(--card);border:1px solid var(--line);border-radius:14px;
  padding:2px 11px;font-size:12px;cursor:pointer;color:var(--dim)}
.chip:hover{color:var(--fg)}
.chip.on{background:#1C2536;color:var(--fg);border-color:var(--hl)}
.fl input{width:150px}
.fl .lb{color:var(--dim);font-size:12px}

/* ── 板块手风琴 ── */
details.sec{margin-bottom:10px;background:var(--card);border:1px solid var(--line);border-radius:8px}
details.sec summary{cursor:pointer;padding:7px 12px;font-size:14px;font-weight:600;
  list-style:none;display:flex;align-items:center;gap:8px}
details.sec summary::-webkit-details-marker{display:none}
details.sec summary::before{content:"▸";color:var(--dim);transition:transform .15s}
details.sec[open] summary::before{transform:rotate(90deg)}
details.sec summary .n{color:var(--dim);font-weight:400;font-size:12px}
details.sec summary .tt{color:var(--s);font-weight:400;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:8px;padding:4px 12px 12px}

/* ── 三行卡片 ── */
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;
  padding:7px 10px;cursor:pointer;min-height:68px}
.card:hover{background:var(--card2);border-color:rgba(255,255,255,.16)}
.card.heroS{border-left:3px solid var(--s)}
.card.heroA{border-left:3px solid var(--a)}
@keyframes chg{0%{border-color:var(--s);box-shadow:0 0 0 1px rgba(240,136,62,.35)}
  100%{border-color:var(--line)}}
.card.chg{animation:chg 1.2s ease-out}
.l1{display:flex;align-items:center;gap:6px;white-space:nowrap;overflow:hidden}
.l1 b{font-size:14px}
.src{font-size:10px;padding:0 5px;border-radius:4px;font-weight:600}
.src.bn{background:rgba(210,153,34,.16);color:var(--bn)}
.src.hl{background:rgba(163,113,247,.16);color:var(--hl)}
.tr{font-size:11px;padding:0 5px;border-radius:4px}
.tr.up{background:rgba(63,185,80,.12)}.tr.dn{background:rgba(248,81,73,.12)}
.tr.na{background:rgba(110,123,139,.12);color:var(--dim)}  /* 缠绕弱化暗灰 */
.px{font-size:13px;margin-left:auto}
.vol{font-size:11px;color:var(--dim)}
.st{font-size:10px;color:var(--dim);border:1px solid var(--line);border-radius:4px;padding:0 4px}
.pill{font-size:11px;font-weight:700;padding:0 6px;border-radius:4px}
.pill.ps{background:rgba(240,136,62,.18);color:var(--s)}
.pill.pa{background:rgba(229,83,75,.18);color:var(--a)}
.lr{display:flex;align-items:center;gap:5px;margin-top:4px;font-size:11px;
  white-space:nowrap;overflow:hidden}
.tfk{color:var(--dim);font-size:10px;min-width:16px}
.tag{padding:0 5px;border-radius:4px;font-size:10.5px}
.tag.fvg{border:1px solid rgba(227,179,65,.35);color:var(--gold)}
.tag.fvg.up{border-color:rgba(63,185,80,.4);color:var(--up)}
.tag.fvg.dn{border-color:rgba(248,81,73,.4);color:var(--dn)}
.tag.pool{background:rgba(57,197,207,.13);color:var(--pool)}
.pt{font-size:10px}

/* ── 详情弹层 ── */
.modal{position:fixed;inset:0;background:rgba(0,0,0,.6);display:flex;
  align-items:flex-start;justify-content:center;padding:8vh 16px;z-index:9}
.modal.hidden{display:none}
.mb{background:var(--card);border:1px solid rgba(255,255,255,.14);border-radius:10px;
  max-width:720px;width:100%;max-height:80vh;overflow:auto;padding:14px 16px}
.mh{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.mh b{font-size:17px}
.mh .tr{font-size:12px}
.mh .sp{margin-left:auto;display:flex;gap:6px}
table.ev{width:100%;border-collapse:collapse;margin:8px 0;font-size:12px}
table.ev th{text-align:left;color:var(--dim);font-weight:400;padding:3px 6px;
  border-bottom:1px solid var(--line);white-space:nowrap}
table.ev td{padding:3px 6px;border-bottom:1px solid var(--line);white-space:nowrap}
a{color:var(--hl);text-decoration:none}a:hover{text-decoration:underline}
</style>
</head>
<body>
<header>
  <div class="brand">📡 ICT 流动性雷达<span id="mode" class="mode"></span></div>
  <div class="kpis" id="kpis"></div>
  <div class="chg num" id="chg"></div>
  <div class="clock">
    <div class="cbar"><i id="pbar"></i></div>
    <span id="cd" class="num"></span>
    <button id="rf" title="立即刷新">⟳</button>
    <button id="pz" title="暂停/恢复自动刷新">⏸</button>
  </div>
</header>
<div class="fl" id="fl"></div>
<div id="alert" class="alert"></div>
<div id="hint" class="hint">CI 白班接管中（08:05–21:05）· 本机夜班 21:05 起跑，此处展示最近一轮本地快照</div>
<main id="app"></main>
<div id="modal" class="modal hidden"><div class="mb" id="mb"></div></div>
<script>
const DATA = __DATA__;
const REFRESH_S = __REFRESH_S__;   // 自刷新秒数（Python 侧注入，勿硬编码）
const LS_PREV = "ict_dash_prev";   // 上轮快照签名（防闪烁 diff 源）
const esc = s => String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
const fmtN = v => v==null ? "—" : (Math.round(v*100)/100).toString();
function fmtV(v){
  if(v==null) return "";
  if(v>=1e9) return (v/1e9).toFixed(1)+"B";
  if(v>=1e6) return (v/1e6).toFixed(1)+"M";
  if(v>=1e3) return (v/1e3).toFixed(0)+"K";
  return String(Math.round(v));
}
const rank = k => DATA.sectors.order.indexOf(k) < 0 ? 99 : DATA.sectors.order.indexOf(k);

/* ── 筛选/排序状态（reload 后重置默认；file:// 无 fetch，一切以本轮快照为准）── */
let SRC = "all", ACT = "all", Q = "", SORT = "def";

/* ── 防闪烁：与 localStorage 上轮签名 diff → 变化卡片 flash + 顶栏计数 ── */
const sigOf = en => en.symbol+"|"+en.fresh+"|"+en.close+"|"+
  en.events.map(e=>e.why+(e.score==null?"":e.score)).join(",");
function diffPrev(list){
  let prev = null;
  try{ prev = JSON.parse(localStorage.getItem(LS_PREV) || "null"); }catch(e){ prev = null; }
  if(!prev){ savePrev(list); return 0; }   // 首次打开不闪（避免全量误报）
  let n = 0;
  for(const en of list){
    const s = sigOf(en);
    if(prev[en.symbol] !== s){ en._chg = true; n++; }
  }
  savePrev(list);
  return n;
}
function savePrev(list){
  const m = {};
  for(const en of list) m[en.symbol] = sigOf(en);
  try{ localStorage.setItem(LS_PREV, JSON.stringify(m)); }catch(e){ /* 隐私模式等：静默降级 */ }
}

/* ── 卡片构件 ── */
const trTag = en => en.trend==="BULL" ? '<span class="tr up">多</span>'
  : en.trend==="BEAR" ? '<span class="tr dn">空</span>' : '<span class="tr na">缠</span>';
function boxTag(b){
  const cls = b.dir==="BULL" ? "up" : "dn";
  const ar  = b.dir==="BULL" ? "▲" : "▼";
  return `<span class="tag fvg ${cls}">${ar}[${fmtN(b.lo)}~${fmtN(b.hi)}]</span>`;
}
function tfLine(en, tf){
  const r = en.rounds[tf];
  if(!r) return "";   // 该周期无数据 → 整行不渲染（降噪）
  const tags = r.boxes.map(boxTag).join("")
    + (r.pools.length ? `<span class="tag pool">池×${r.pools.length}</span>` : "");
  const pushed = r.pushed ? ` <span class="dim pt num">推 ${esc(r.pushed)}</span>` : "";
  return `<div class="lr"><span class="tfk">${esc(tf)}</span>${tags ||
    '<span class="dim">无缺口</span>'}${pushed}</div>`;
}
function card(en){
  const heroCls = en.top_grade==="S" ? "heroS" : en.top_grade==="A" ? "heroA" : "";
  const pill = en.hero ? `<span class="pill ${en.top_grade==="S"?"ps":"pa"} num">` +
    `${en.top_grade} ${en.max_score}</span>` : "";
  const vol = en.volume!=null ? `<span class="vol num">${fmtV(en.volume)}</span>` : "";
  const px = en.close!=null ? `<span class="px num">${fmtN(en.close)}</span>` :
    '<span class="px dim">—</span>';
  const st = en.fresh ? "" : '<span class="st">静</span>';
  return `<div class="card ${heroCls}${en._chg?" chg":""}" onclick="show('${esc(en.symbol)}')">` +
    `<div class="l1"><b>${esc(en.symbol)}</b>` +
    `<span class="src ${en.source==="BN"?"bn":"hl"}">${en.source}</span>` +
    trTag(en) + st + px + vol + pill + `</div>` +
    tfLine(en, "1h") + tfLine(en, "4h") + `</div>`;
}

/* ── 排序四模式 ── */
const bySym = (a,b) => a.symbol.localeCompare(b.symbol);
function sortEntries(list){
  if(SORT==="vol") return [...list].sort((a,b) =>
    rank(a.sector)-rank(b.sector) || (b.volume||0)-(a.volume||0) || bySym(a,b));
  if(SORT==="sig"){
    const tri = {};
    list.forEach(e => tri[e.sector]=(tri[e.sector]||0)+(e.trigger?1:0));
    return [...list].sort((a,b) =>
      (tri[b.sector]||0)-(tri[a.sector]||0) || rank(a.sector)-rank(b.sector) ||
      (b.hero?1:0)-(a.hero?1:0) || (b.max_score||0)-(a.max_score||0) || (b.volume||0)-(a.volume||0));
  }
  if(SORT==="src") return [...list].sort((a,b) =>
    rank(a.sector)-rank(b.sector) || (a.source==="HL"?0:1)-(b.source==="HL"?0:1) || bySym(a,b));
  return list;   // def：数据层已按 板块序+名 排好
}

/* ── 筛选 ── */
const pass = en => (SRC==="all"||en.source===SRC)
  && (ACT==="all" || (ACT==="trig"&&en.trigger) || (ACT==="sa"&&en.hero))
  && (!Q || en.symbol.toLowerCase().includes(Q));

/* ── 主渲染 ── */
function render(){
  document.getElementById("mode").textContent = DATA.mode;
  document.getElementById("mode").className = "mode " + (DATA.mode==="LIVE"?"live":"dry");
  document.getElementById("kpis").innerHTML =
    `<span class="kpi num">标的 <b>${DATA.universe.total}</b></span>` +
    `<span class="kpi num hot">⚡触发 <b>${DATA.stats.trigger_syms}</b></span>` +
    `<span class="kpi num hot">🔥S·A <b>${DATA.stats.hero_syms}</b></span>` +
    `<span class="kpi num">事件 <b>${DATA.stats.events}</b></span>` +
    `<span class="kpi num">已推 <b>${DATA.stats.pushed}</b></span>`;

  const changed = diffPrev(DATA.entries);
  document.getElementById("chg").textContent = changed ? `本轮变动 ${changed} 项` : "";

  // 筛选栏（chips + 搜索 + 排序）
  const chip = (k,label,on) => `<span class="chip${on?" on":""}" onclick="setF('${k}')">${label}</span>`;
  document.getElementById("fl").innerHTML =
    chip("all","全部",SRC==="all"&&ACT==="all") +
    chip("trig","⚡ 仅触发",ACT==="trig") +
    chip("sa","🔥 仅S·A",ACT==="sa") +
    chip("hl","HL",SRC==="hl") + chip("bn","BN",SRC==="bn") +
    `<input id="q" placeholder="搜索标的…" value="${esc(Q)}">` +
    `<span class="lb">排序</span><select id="so">` +
    [["def","默认"],["vol","成交额"],["sig","信号优先"],["src","来源"]].map(([v,t]) =>
      `<option value="${v}" ${SORT===v?"selected":""}>${t}</option>`).join("") +
    `</select><span class="lb num">${DATA.universe.fresh}/${DATA.universe.total} 本轮刷新</span>`;
  document.getElementById("q").oninput = e => { Q = e.target.value.trim().toLowerCase(); renderApp(); };
  document.getElementById("so").onchange = e => { SORT = e.target.value; renderApp(); };

  renderApp();
}
function setF(k){
  if(k==="all"){ SRC="all"; ACT="all"; }
  else if(k==="trig"){ ACT = ACT==="trig" ? "all" : "trig"; }
  else if(k==="sa"){ ACT = ACT==="sa" ? "all" : "sa"; }
  else if(k==="hl"){ SRC = SRC==="hl" ? "all" : "hl"; }
  else if(k==="bn"){ SRC = SRC==="bn" ? "all" : "bn"; }
  render();
}
function renderApp(){
  const list = DATA.entries.filter(pass);
  let html = "";
  let keys = DATA.sectors.order.filter(k => DATA.sectors.counts[k]);
  if(SORT==="sig"){   // 信号优先：板块按触发数降序重排
    const tri = {};
    list.forEach(e => tri[e.sector]=(tri[e.sector]||0)+(e.trigger?1:0));
    keys = [...keys].sort((a,b) => (tri[b]||0)-(tri[a]||0));
  }
  for(const key of keys){
    const items = sortEntries(list.filter(en => en.sector===key));
    if(!items.length) continue;
    const tt = items.filter(e=>e.trigger).length;
    const open = items.some(e => e.hero || e.trigger) ? " open" : "";  // 有信号板块默认展开
    html += `<details class="sec"${open}><summary>` +
      `${esc(DATA.sectors.labels[key]||key)} <span class="n">· ${items.length}</span>` +
      (tt ? `<span class="tt">⚡${tt}</span>` : "") + `</summary>` +
      `<div class="grid">${items.map(card).join("")}</div></details>`;
  }
  document.getElementById("app").innerHTML =
    html || '<div class="dim" style="padding:30px;text-align:center">无匹配条目</div>';
}

/* ── 详情弹层 ── */
function copyTxt(t){
  if(navigator.clipboard && navigator.clipboard.writeText){ navigator.clipboard.writeText(t); return; }
  const x = document.createElement("textarea"); x.value = t;
  document.body.appendChild(x); x.select();
  try{ document.execCommand("copy"); }catch(e){}
  x.remove();
}
function show(sym){
  const en = DATA.entries.find(e => e.symbol===sym);
  if(!en) return;
  const close = en.close;
  const dist = (lo,hi) => {
    if(close==null) return '<span class="dim">—</span>';
    const p = +close;
    if(p>=lo && p<=hi) return '<span class="up">区间内</span>';
    if(p<lo) return `<span class="num">上方 ${((lo-p)/lo*100).toFixed(1)}%</span>`;
    return `<span class="num">下方 ${((p-hi)/hi*100).toFixed(1)}%</span>`;
  };
  const evRows = en.events.length ? en.events.map(e =>
    `<tr><td>${e.grade?`<b class="${e.grade==="S"||e.grade==="A"?"":"dim"}" `+
      `style="color:${e.grade==="S"?"var(--s)":e.grade==="A"?"var(--a)":"var(--dim)"}">${e.grade}</b>`:
      '<span class="dim">后台</span>'}</td>` +
    `<td class="${e.dir==="BULL"?"up":"dn"}">${e.dir==="BULL"?"▲涨":"▼跌"}</td>` +
    `<td>${e.type==="SWEEP"?"扫荡":e.type==="MITIGATION"?"回补":"形成"}</td>` +
    `<td class="num">${esc(e.tf||"?")}</td>` +
    `<td class="num">[${fmtN(e.lo)}~${fmtN(e.hi)}]</td>` +
    `<td>${dist(+e.lo,+e.hi)}</td>` +
    `<td class="num">${e.score!=null?e.score:"—"}</td>` +
    `<td class="dim">${esc(e.zone||"")}</td>` +
    `<td>${esc(e.why)}</td><td class="dim num">${esc(e.t)}</td>` +
    `<td>${e.ma?'<span class="dim">⚡</span>':""}</td></tr>`).join("")
    : '<tr><td colspan="11" class="dim">本轮无事件</td></tr>';
  const roundRows = Object.entries(en.rounds).map(([tf,r]) =>
    `<div class="lr"><span class="tfk">${esc(tf)}</span>` +
    (r.boxes.map(boxTag).join("") || '<span class="dim">无缺口</span>') +
    (r.pools.length?`<span class="tag pool">池×${r.pools.length}</span>`:"") +
    `<span class="dim pt num" style="margin-left:auto">上次触发 ${esc(r.pushed||"—")}</span></div>`).join("");
  const link = en.source==="BN"
    ? `https://www.binance.com/en/futures/${esc(sym.slice(3))}USDT`
    : `https://app.hyperliquid.xyz/trade/${esc(sym)}`;
  document.getElementById("mb").innerHTML =
    `<div class="mh"><b>${esc(sym)}</b>` +
    `<span class="src ${en.source==="BN"?"bn":"hl"}">${en.source}</span>` +
    `<span class="kpi">${esc(DATA.sectors.labels[en.sector]||en.sector)}</span>` +
    trTag(en) +
    `<span class="px num" style="font-size:15px">${fmtN(close)}</span>` +
    (en.volume!=null?`<span class="vol num">24h ${fmtV(en.volume)}</span>`:"") +
    (en.ma20!=null?`<span class="dim num">MA20 ${en.ma20>0?"+":""}${en.ma20.toFixed(2)}%</span>`:"") +
    `<span class="sp"><a href="${link}" target="_blank">交易页 ↗</a>` +
    `<button onclick="copyTxt('${esc(sym)}')">复制代号</button>` +
    `<button onclick="hide()">✕</button></span></div>` +
    `<table class="ev"><tr><th>级</th><th>向</th><th>类型</th><th>周期</th><th>缺口区间</th>` +
    `<th>现距</th><th>得分</th><th>位置</th><th>未推主因</th><th>时间</th><th>簇</th></tr>${evRows}</table>` +
    roundRows + (en.fresh?"":'<div class="dim" style="margin-top:8px">本轮未刷新（静态快照）</div>');
  document.getElementById("modal").classList.remove("hidden");
}
function hide(){ document.getElementById("modal").classList.add("hidden"); }
document.getElementById("modal").addEventListener("click", e => {
  if(e.target === e.currentTarget) hide();
});

/* ── 倒计时 + 进度条（扫描周期 30min；next_scan 过期则顺延一轮防负值）── */
/* 本机责任窗口 21:05 → 次日 08:05（与 register_task.ps1 夜班窗口同步；其余时段 CI 白班）*/
const LOCAL_FROM = 21*60+5, LOCAL_TO = 8*60+5;
const inLocalWindow = d => { const m = d.getHours()*60+d.getMinutes();
  return m >= LOCAL_FROM || m < LOCAL_TO; };
const SCAN_MS = 30*60*1000;
function target(){
  const [h,m] = DATA.next_scan.split(":").map(Number);
  const t = new Date(); t.setHours(h,m,0,0);
  if(t.getTime() < Date.now()) t.setTime(t.getTime()+SCAN_MS);
  return t;
}
const TARGET = target();
function tick(){
  /* 断档监测：本文件仅在扫描成功后覆盖写 → generated 即最近成功扫描时间。
     本机责任窗口内 >40min 未更新（30min 周期 + 10min 容忍）→ 红色警示；
     白班窗口 CI 接管、本文件自然停更 → 中性提示，不误报。 */
  const ageMin = Math.floor((Date.now() -
    new Date(DATA.generated.replace(" ","T")).getTime()) / 60000);
  const alertEl = document.getElementById("alert");
  const hintEl = document.getElementById("hint");
  if(inLocalWindow(new Date())){
    hintEl.style.display = "none";
    alertEl.style.display = ageMin >= 40 ? "block" : "none";
    if(ageMin >= 40) alertEl.textContent =
      `⚠ 本机已 ${ageMin} 分钟未成功扫描（上次 ${DATA.generated.slice(11,16)}` +
      `）— 疑似数据源/代理/计划任务故障，TG 推送同断`;
  } else {
    alertEl.style.display = "none";
    hintEl.style.display = "block";
    document.getElementById("cd").textContent = "CI 白班";   // 白班倒计时归 CI，本机不误导
    document.getElementById("pbar").style.width = "100%";
    return;
  }
  const ms = TARGET.getTime() - Date.now();
  if(ms <= 0){ document.getElementById("cd").textContent = "扫描中…";
    document.getElementById("pbar").style.width = "100%"; return; }
  const mm = String(Math.floor(ms/60000)).padStart(2,"0");
  const ss = String(Math.floor(ms%60000/1000)).padStart(2,"0");
  document.getElementById("cd").textContent = mm+":"+ss;
  const pct = Math.max(0, Math.min(1, 1 - ms/SCAN_MS));
  document.getElementById("pbar").style.width = (pct*100).toFixed(1)+"%";
}
setInterval(tick, 1000); tick();

/* ── 刷新控制 ── */
let timer = setInterval(() => location.reload(), REFRESH_S*1000);
document.getElementById("rf").onclick = () => location.reload();
document.getElementById("pz").onclick = function(){
  if(timer){ clearInterval(timer); timer = null; this.textContent = "▶"; this.title = "恢复自动刷新"; }
  else{ timer = setInterval(() => location.reload(), REFRESH_S*1000); this.textContent = "⏸"; this.title = "暂停自动刷新"; }
};

render();
</script>
</body>
</html>
"""


def render_dashboard(outcomes: list[SymbolOutcome], state: ScanState, config: AppConfig,
                     pushed_refs: list[tuple[str, str, int]], path: Path,
                     volumes: dict[str, float] | None = None) -> Path:
    """生成自包含仪表盘 HTML（覆盖写）。返回写入路径。"""
    data = _collect(outcomes, state, config, pushed_refs, volumes)
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = (_TEMPLATE
            .replace("__DATA__", payload)
            .replace("__REFRESH_S__", str(_REFRESH_SECONDS)))
    path.write_text(html, encoding="utf-8")
    return path
