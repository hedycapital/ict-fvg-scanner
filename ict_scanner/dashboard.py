"""可视化仪表盘 —— 每轮扫描生成自包含 dashboard.html（数据内嵌）。

形态契约（KISS/YAGNI）：零依赖（纯标准库）、零常驻进程（静态文件覆盖更新）、
浏览器固定标签页 JS 每 60s 自刷新即最新。展示全量标的与全部事件——含 TG
四重门槛（S/A 级 · 顺日线 · SWEEP · 可入场）滤除的部分，每个可推送事件标注
未推送主因，回答"为什么这条没推给我"。

数据契约：
  outcomes     本轮动态（事件/现价/日线/rounds；仅本轮有新 K 线的标的）
  state        全量静态（本轮未刷新标的的 boxes/pools 快照 + 冷却游标）
  pushed_refs  本轮实际推送行 [(symbol, tf, open_time)]（标注"已推送"）

评分与 TG 推送同源（ranking.score_event / grade / zone_status / is_stale）——
仪表盘分数与推送门槛判定可互证。共振上下文构建与 notifier.build_report
第 2 步同构（板块内新鲜 SWEEP → SectorContext）。

页面为纯展示层（无交互写回），深色护眼；方向语义与推送一致：BULL=绿 / BEAR=红。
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


def _outcome_entry(o: SymbolOutcome, ctxs: dict[str, SectorContext], state: ScanState,
                   now_ms: int, pushed_keys: set[tuple[str, str, int]], tz: ZoneInfo) -> dict:
    """本轮动态标的 → 完整条目（事件评分 + 周期快照 + 冷却游标）。"""
    ctx = ctxs.get(sector_of(o.symbol))
    events = [
        _event_row(e, o, ctx, state, now_ms, pushed_keys, tz)
        for e in o.events
    ]
    return {
        "symbol": o.symbol,
        "sector": sector_of(o.symbol),
        "source": "BN" if is_binance(o.symbol) else "HL",
        "fresh": True,
        "close": o.last_close,
        "trend": o.daily_trend.value if o.daily_trend else "",
        "ma20": o.ma20_dev_pct,
        "rounds": {
            tf: {"lo": r.last_open, "boxes": [
                {"dir": b.direction.value, "lo": b.bottom, "hi": b.top} for b in r.boxes],
                "pools": [p.bottom for p in r.pools]}
            for tf, r in o.rounds.items()
        },
        "events": events,
    }


def _stale_entry(symbol: str, state: ScanState, tz: ZoneInfo) -> dict:
    """本轮未刷新标的 → 静态条目（state 快照；无现价/事件，缺口距离留空）。"""
    rounds = {}
    for tf in state.intervals_of(symbol):
        unit = state.get(symbol, tf)
        if unit is None:
            continue
        last_open, boxes, pools = unit
        rounds[tf] = {"lo": last_open, "boxes": [
            {"dir": b.direction.value, "lo": b.bottom, "hi": b.top} for b in boxes],
            "pools": [p.bottom for p in pools]}
    return {
        "symbol": symbol,
        "sector": sector_of(symbol),
        "source": "BN" if is_binance(symbol) else "HL",
        "fresh": False,
        "close": None,
        "trend": "",
        "ma20": None,
        "rounds": rounds,
        "events": [],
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
             pushed_refs: list[tuple[str, str, int]]) -> dict:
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
        _outcome_entry(o, ctxs, state, now_ms, pushed_keys, tz)
        for o in outcomes
    ]
    shown = {o.symbol for o in outcomes}
    entries.extend(_stale_entry(s, state, tz) for s in state.symbols() if s not in shown)

    # 板块排序：SECTOR_ORDER 序；组内按 标的名 排（确定性）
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
        },
        "sectors": {"order": [k for k, _, _ in SECTOR_ORDER],
                    "labels": {k: v for k, v, _ in SECTOR_ORDER},
                    "counts": sector_counts,
                    "map": SECTOR_MAP},
        "entries": entries,
    }


# ── 页面模板（深色护眼；内嵌数据 + 渲染/筛选/自刷新 JS）──────────────────────

_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ICT 流动性雷达 · 全量仪表盘</title>
<style>
:root{--bg:#0d1117;--card:#161b22;--line:#30363d;--fg:#c9d1d9;--dim:#8b949e;
--green:#3fb950;--red:#f85149;--blue:#58a6ff;--gold:#d29922}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.5 "Segoe UI",system-ui,sans-serif;padding:16px}
h1{font-size:18px;margin:0 0 4px}.sub{color:var(--dim);font-size:12px;margin-bottom:12px}
.badge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;margin:0 3px}
.bS{background:#1a4d2e;color:var(--green)}.bA{background:#0c2d6b;color:var(--blue)}
.bB{background:#2d333b;color:var(--dim)}.bX{background:#3d2e00;color:var(--gold)}
.up{color:var(--green)}.dn{color:var(--red)}.dim{color:var(--dim)}
.bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:10px 0;
padding:8px;background:var(--card);border:1px solid var(--line);border-radius:8px}
select,button{background:var(--bg);color:var(--fg);border:1px solid var(--line);
border-radius:6px;padding:4px 8px}label{font-size:13px;color:var(--dim)}
.sect{margin:18px 0 8px;font-size:15px;font-weight:600}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:10px 12px;margin-bottom:8px}
.head{display:flex;flex-wrap:wrap;gap:8px;align-items:baseline}
.head b{font-size:15px}.px{font-size:15px}
.tf{margin:4px 0;font-size:13px}
.gap{padding:1px 6px;border-radius:4px;background:#21262d;margin-right:6px}
.evs{margin-top:4px;border-top:1px dashed var(--line);padding-top:4px}
.ev{font-size:13px;margin:2px 0;display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.why{color:var(--dim);font-size:12px}.why.ok{color:var(--green)}
a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
.num{font-variant-numeric:tabular-nums}
</style>
</head>
<body>
<h1>📡 ICT 流动性雷达 · 全量仪表盘</h1>
<div class="sub" id="meta"></div>
<div class="bar" id="filters"></div>
<div id="app"></div>
<script>
const DATA = __DATA__;
const REFRESH_S = __REFRESH_S__;   // 自刷新秒数（Python 侧注入，勿硬编码）
const esc = s => String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
const dirTag = d => d === "BULL" ? '<span class="up">🟢涨</span>' : '<span class="dn">🔴跌</span>';
const gradeBadge = g => g ? `<span class="badge b${g}">${g}</span>` : '<span class="badge bB">后台</span>';
let F = {sector:"all", grade:"all", type:"all", hero:false};

function fmtN(v){return v==null?"—":(Math.round(v*100)/100).toString();}

function distTxt(e, close){
  if(close==null || e.lo==null) return "";
  const lo=+e.lo, hi=+e.hi, p=+close;
  const span = `[${fmtN(lo)}~${fmtN(hi)}]`;
  if(p>=lo && p<=hi) return `<span class="gap">${dirTag(e.dir)} ${span} 区间内</span>`;
  if(p<lo) return `<span class="gap">${dirTag(e.dir)} ${span} 上方 ${( (lo-p)/lo*100).toFixed(1)}%</span>`;
  return `<span class="gap">${dirTag(e.dir)} ${span} 下方 ${( (p-hi)/hi*100).toFixed(1)}%</span>`;
}

function render(){
  const d = DATA;
  document.getElementById("meta").innerHTML =
    `生成 ${esc(d.generated)}（${esc(d.tz)}）· ${esc(d.mode)} · ` +
    `标的 ${d.universe.total}（HL ${d.universe.hl} / BN ${d.universe.bn}，本轮刷新 ${d.universe.fresh}）· ` +
    `事件 ${d.stats.events}（可推 ${d.stats.pushable} / S·A 级 ${d.stats.s_or_a} / 已推 ${d.stats.pushed}）· ` +
    `下轮扫描约 ${esc(d.next_scan)} · ${REFRESH_S}s 自动刷新`;

  const sectors = ["all", ...d.sectors.order.filter(k=>d.sectors.counts[k])];
  document.getElementById("filters").innerHTML =
    `板块 <select id="fSector">${sectors.map(k=>
      `<option value="${k}" ${F.sector===k?"selected":""}>${k==="all"?"全部":esc(d.sectors.labels[k]||k)+" ("+(d.sectors.counts[k]||0)+")"}</option>`).join("")}</select>` +
    ` 级别 <select id="fGrade">${["all","S","A","B"].map(g=>
      `<option value="${g}" ${F.grade===g?"selected":""}>${g==="all"?"全部":g+" 级"}</option>`).join("")}</select>` +
    ` 类型 <select id="fType">${["all","SWEEP","MITIGATION"].map(t=>
      `<option value="${t}" ${F.type===t?"selected":""}>${t==="all"?"全部":t==="SWEEP"?"扫荡":"回补"}</option>`).join("")}</select>` +
    ` <label><input type="checkbox" id="fHero" ${F.hero?"checked":""}> 只看 S/A 级事件</label>`;
  for (const [id,key] of [["fSector","sector"],["fGrade","grade"],["fType","type"]])
    document.getElementById(id).onchange = e => {F[key]=e.target.value; render();};
  document.getElementById("fHero").onchange = e => {F.hero=e.target.checked; render();};

  let html = "";
  for (const key of d.sectors.order){
    const list = d.entries.filter(en => en.sector===key
      && (F.sector==="all" || F.sector===key));
    if(!list.length) continue;
    html += `<div class="sect">${esc(d.sectors.labels[key]||key)} · ${list.length}</div>`;
    for (const en of list){
      const evs = en.events.filter(e =>
        (F.grade==="all" || e.grade===F.grade)
        && (F.type==="all" || e.type===F.type)
        && (!F.hero || (e.grade==="S"||e.grade==="A")));
      const showEvs = evs.length || !F.grade && !F.type && !F.hero;
      const gaps = Object.entries(en.rounds).map(([tf,r])=>{
        const g = r.boxes.map(b=>distTxt(b, en.close)).join(" ");
        const p = r.pools.length?` <span class="dim">池×${r.pools.length}</span>`:"";
        return `<div class="tf">🕐${esc(tf)}: ${g||'<span class="dim">无活跃缺口</span>'}${p}</div>`;
      }).join("");
      const trend = en.trend ? (en.trend==="BULL"
        ? '<span class="up">✅多头排列</span>' : '<span class="dn">✅空头排列</span>')
        : '<span class="dim">缠绕/未知</span>';
      const dev = en.ma20==null ? "" :
        ` <span class="dim">MA20 ${en.ma20>0?"+":""}${en.ma20.toFixed(2)}%</span>`;
      const evHtml = evs.length ? `<div class="evs">${evs.map(e=>{
        const whyOk = e.why==="已推送"||e.why==="✓待推";
        return `<div class="ev">${gradeBadge(e.grade)} ` +
          `${e.dir==="BULL"?'<span class="up">🟢</span>':'<span class="dn">🔴</span>'} ` +
          `${e.type==="SWEEP"?"扫荡":"回补"} · 🕐${esc(e.tf||"?")} · ` +
          `${e.score!=null?e.score+"分 · ":""}${esc(e.zone||"")} · ${esc(e.t)}` +
          `${e.ma?' · <span class="dim">⚡均线簇</span>':''}` +
          ` <span class="why${whyOk?" ok":""}">[${esc(e.why)}]</span></div>`;
      }).join("")}</div>` : (showEvs ? '<div class="evs dim">本轮无事件</div>' : "");
      const src = en.source==="BN" ?
        `<a href="https://www.binance.com/en/futures/${esc(en.symbol.slice(3))}USDT" target="_blank">${esc(en.symbol)} <span class="badge bX">BN</span></a>` :
        `<a href="https://app.hyperliquid.xyz/trade/${esc(en.symbol)}" target="_blank">${esc(en.symbol)} <span class="badge bX">HL</span></a>`;
      html += `<div class="card"><div class="head">${src} ` +
        `<span class="px num">${fmtN(en.close)}</span> ${trend}${dev}` +
        `${en.fresh?"":' <span class="dim">·本轮未刷新</span>'}</div>` +
        `<div>${gaps}</div>${evHtml}</div>`;
    }
  }
  document.getElementById("app").innerHTML = html || '<div class="dim">无匹配条目</div>';
}
render();
setInterval(()=>location.reload(), REFRESH_S*1000);
</script>
</body>
</html>
"""


def render_dashboard(outcomes: list[SymbolOutcome], state: ScanState, config: AppConfig,
                     pushed_refs: list[tuple[str, str, int]], path: Path) -> Path:
    """生成自包含仪表盘 HTML（覆盖写）。返回写入路径。"""
    data = _collect(outcomes, state, config, pushed_refs)
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = (_TEMPLATE
            .replace("__DATA__", payload)
            .replace("__REFRESH_S__", str(_REFRESH_SECONDS)))
    path.write_text(html, encoding="utf-8")
    return path
