"""Static HTML renderer for the AETERNA Visual Diagnostic Lab (zero-build, Plotly CDN)."""

from __future__ import annotations

import json
from typing import Any

PLOTLY_CDN = "https://cdn.plot.ly/plotly-2.35.2.min.js"

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AETERNA Visual Diagnostic Lab</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#090B0E; --surface:#11141A; --elev:#161B22; --border:#1F2633;
  --text:#E6EDF3; --muted:#8B949E;
  --pos:#10B981; --neg:#EF4444; --warn:#F59E0B; --bench:#38BDF8;
  --mono:'JetBrains Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --sans:'Inter',system-ui,-apple-system,'Segoe UI',sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--text);font-family:var(--sans);font-size:13px;line-height:1.45}
body{font-variant-numeric:tabular-nums}
.topbar{position:sticky;top:0;z-index:30;display:flex;align-items:center;gap:14px;flex-wrap:wrap;padding:10px 18px;background:var(--surface);border-bottom:1px solid var(--border)}
.brand{font-family:var(--mono);font-weight:600;letter-spacing:.08em;font-size:12px;white-space:nowrap}
.brand span{color:var(--muted);font-weight:400;margin-left:6px;letter-spacing:.14em}
.tabs{display:flex;gap:4px}
.tab{font-family:var(--mono);font-size:11px;letter-spacing:.08em;padding:7px 14px;border:1px solid var(--border);background:var(--elev);color:var(--muted);cursor:pointer}
.tab:hover{color:var(--text)}
.tab.active{background:var(--warn);border-color:var(--warn);color:#0B0D10;font-weight:600}
select{background:var(--elev);color:var(--text);border:1px solid var(--border);padding:6px 10px;font-family:var(--mono);font-size:12px}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-left:auto}
.chip{font-family:var(--mono);font-size:10px;letter-spacing:.06em;padding:3px 8px;border:1px solid var(--border);border-radius:2px;color:var(--muted);white-space:nowrap}
.chip.pass{color:var(--pos);border-color:var(--pos)}
.chip.reject{color:var(--neg);border-color:var(--neg)}
.chip.warn{color:var(--warn);border-color:var(--warn)}
.chip.bench{color:var(--bench);border-color:var(--bench)}
main{padding:18px;max-width:1680px;margin:0 auto}
.panel{display:none}.panel.active{display:block}
.card{background:var(--surface);border:1px solid var(--border);padding:12px 14px;min-width:0}
.card h3{margin:0 0 8px;font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);font-family:var(--mono);font-weight:500}
.card + .card{margin-top:12px}
.grid{display:grid;gap:12px;margin-bottom:12px}
.grid-2{grid-template-columns:repeat(2,minmax(0,1fr))}
.grid-3{grid-template-columns:repeat(3,minmax(0,1fr))}
.kpi-strip{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:12px;margin-bottom:12px}
.kpi{background:var(--surface);border:1px solid var(--border);padding:10px 12px}
.kpi .l{font-size:10px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);font-family:var(--mono)}
.kpi .v{font-family:var(--mono);font-size:19px;font-weight:600;margin-top:4px}
.kpi .s{font-size:10px;color:var(--muted);font-family:var(--mono);margin-top:2px;white-space:normal}
.num{font-family:var(--mono);font-variant-numeric:tabular-nums}
.pos{color:var(--pos)}.neg{color:var(--neg)}.warn{color:var(--warn)}.bench{color:var(--bench)}.muted{color:var(--muted)}
.chart{width:100%;height:340px}
.chart.tall{height:420px}
.chart.short{height:280px}
.nodata{border:1px dashed var(--border);padding:14px 16px;color:var(--muted);font-family:var(--mono);font-size:11px;line-height:1.6}
.nodata b{color:var(--warn);font-weight:600}
table{width:100%;border-collapse:collapse;font-family:var(--mono);font-size:11px}
th,td{text-align:right;padding:5px 8px;border-bottom:1px solid var(--border);white-space:nowrap}
th{color:var(--muted);font-weight:500;text-transform:uppercase;font-size:10px;letter-spacing:.05em;position:sticky;top:0;background:var(--surface)}
td:first-child,th:first-child{text-align:left}
td.l,th.l{text-align:left}
.table-wrap{max-height:440px;overflow:auto;border:1px solid var(--border)}
.banner{border:1px solid var(--neg);background:rgba(239,68,68,.08);padding:10px 14px;margin-bottom:12px;font-family:var(--mono);font-size:11px}
.banner.ok{border-color:var(--pos);background:rgba(16,185,129,.07)}
.banner.warn{border-color:var(--warn);background:rgba(245,158,11,.07)}
.banner strong{letter-spacing:.06em}
.flag{display:inline-block;font-family:var(--mono);font-size:10px;padding:3px 8px;margin:2px 4px 2px 0;border:1px solid var(--border);color:var(--muted)}
.flag.triggered{border-color:var(--neg);color:var(--neg)}
.flag.clear{border-color:var(--pos);color:var(--pos)}
.flag.unverified{border-color:var(--warn);color:var(--warn)}
.seg{display:inline-flex;border:1px solid var(--border)}
.seg button{font-family:var(--mono);font-size:10px;letter-spacing:.05em;padding:4px 9px;border:0;border-right:1px solid var(--border);background:var(--elev);color:var(--muted);cursor:pointer}
.seg button:last-child{border-right:0}
.seg button.active{background:var(--warn);color:#0B0D10;font-weight:600}
.mode-switch{display:flex;gap:0;margin-bottom:12px;border:1px solid var(--border);width:fit-content}
.mode-btn{font-family:var(--mono);font-size:11px;letter-spacing:.06em;padding:9px 16px;border:0;border-right:1px solid var(--border);background:var(--elev);color:var(--muted);cursor:pointer}
.mode-btn:last-child{border-right:0}
.mode-btn.active.demo{background:var(--warn);color:#0B0D10;font-weight:600}
.mode-btn.active.real{background:var(--neg);color:#0B0D10;font-weight:600}
.subnote{font-family:var(--mono);font-size:10px;color:var(--muted);margin-top:8px;line-height:1.55}
.subnote strong{color:var(--text);font-weight:500}
.inline-chips{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}
.chip2{font-family:var(--mono);font-size:10px;padding:2px 7px;border:1px solid var(--border);color:var(--muted)}
.prov{font-family:var(--mono);font-size:10px;color:var(--muted);line-height:1.7}
.prov code{color:var(--text);background:var(--elev);padding:1px 4px;border:1px solid var(--border)}
footer{padding:16px 18px 30px;color:var(--muted);font-family:var(--mono);font-size:10px;line-height:1.7;border-top:1px solid var(--border);margin-top:18px}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:var(--elev);border:1px solid var(--border)}
::-webkit-scrollbar-track{background:var(--bg)}
@media (max-width:1100px){.grid-2,.grid-3{grid-template-columns:1fr}.kpi-strip{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (max-width:640px){.kpi-strip{grid-template-columns:repeat(2,minmax(0,1fr))}}
.btn-mini{font-family:var(--mono);font-size:10px;letter-spacing:.05em;padding:5px 9px;border:1px solid var(--border);background:var(--elev);color:var(--text);cursor:pointer;white-space:nowrap}
.btn-mini:hover{border-color:var(--warn);color:var(--warn)}
.filter-bar{display:flex;flex-wrap:wrap;gap:8px;align-items:end;margin-bottom:12px}
.filter-bar label{display:flex;flex-direction:column;gap:3px;font-family:var(--mono);font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
.filter-bar input,.filter-bar select{background:var(--elev);color:var(--text);border:1px solid var(--border);padding:5px 8px;font-family:var(--mono);font-size:11px;min-width:130px}
.wp-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:8px}
.wp-item{background:var(--elev);border:1px solid var(--border);padding:8px 10px;font-family:var(--mono)}
.wp-item.ok{border-left:3px solid var(--pos)}
.wp-item.miss{border-left:3px solid var(--warn)}
.wp-id{font-size:11px;font-weight:600;display:flex;justify-content:space-between;align-items:center}
.wp-desc{font-size:10px;color:var(--muted);margin-top:4px;line-height:1.35}
.wp-meta{font-size:9px;color:var(--bench);margin-top:4px}
.svg-wrap{width:100%;overflow-x:auto}
.svg-chart{width:100%;height:auto;display:block}
.delta-pos{color:var(--pos);font-weight:600}
.delta-neg{color:var(--neg);font-weight:600}
.delta-flat{color:var(--muted)}
tr.row-click{cursor:pointer}
tr.row-click:hover td{background:rgba(56,189,248,.07)}
tr.row-sel-a td{background:rgba(56,189,248,.11)}
tr.row-sel-b td{background:rgba(245,158,11,.12)}
.diff-pickers{display:flex;flex-wrap:wrap;gap:10px;align-items:end;margin-bottom:10px}
.diff-pickers label{display:flex;flex-direction:column;gap:3px;font-family:var(--mono);font-size:10px;color:var(--muted);text-transform:uppercase}
.diff-pickers select{min-width:260px;max-width:460px;font-size:11px;padding:6px 8px}
.detail-pre{background:var(--bg);border:1px solid var(--border);padding:10px;font-family:var(--mono);font-size:10px;max-height:260px;overflow:auto;white-space:pre-wrap;color:var(--text)}
.banner-list{margin:6px 0 0;padding-left:16px}
.banner-list li{margin:2px 0}
.toast{font-family:var(--mono);font-size:10px;color:var(--pos);margin-left:6px}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">AETERNA<span>VISUAL DIAGNOSTIC LAB</span></div>
  <nav class="tabs" role="tablist">
    <button class="tab" data-tab="OVERVIEW">OVERVIEW</button>
    <button class="tab" data-tab="HISTORY">HISTORY &amp; DIFF</button>
    <button class="tab" data-tab="PORTFOLIO">PORTFOLIO</button>
    <button class="tab" data-tab="STRATEGY">STRATEGY</button>
    <button class="tab" data-tab="BACKTEST">BACKTEST</button>
  </nav>
  <select id="instrument-select" aria-label="Instrument selector"></select>
  <button class="btn-mini" id="btn-export-json" title="Download inline lab snapshot as JSON">Export JSON</button>
  <button class="btn-mini" id="btn-copy-json" title="Copy latest snapshot summary to clipboard">Copy</button>
  <span class="toast" id="copy-toast"></span>
  <div class="chips" id="status-chips"></div>
</header>
<main>
  <section id="panel-overview" class="panel"></section>
  <section id="panel-history" class="panel"></section>
  <section id="panel-portfolio" class="panel"></section>
  <section id="panel-strategy" class="panel"></section>
  <section id="panel-backtest" class="panel"></section>
</main>
<footer id="footer"></footer>
<script src="__PLOTLY__" charset="utf-8"></script>
<script>window.__AETERNA_LAB_DATA__ = __LAB_DATA__;</script>
<script id="payload" type="application/json">__PAYLOAD__</script>
<script>
(function(){
  const P = JSON.parse(document.getElementById('payload').textContent);
  const LAB = window.__AETERNA_LAB_DATA__ || null;
  const defaultTab = (LAB && (LAB.latest_compare || (LAB.runs && LAB.runs.length))) ? 'OVERVIEW' : 'PORTFOLIO';
  const state = {
    tab: defaultTab,
    instrument: P.meta.instrument_order[0],
    mode: 'DEMO',
    filters: { date: '', venue: '', strategy: '', script: '', commit: '', q: '' },
    diffA: null,
    diffB: null,
    selectedRunId: null
  };
  let ledgerFilter = 'ALL';
  const COLORS = { pos:'#10B981', neg:'#EF4444', warn:'#F59E0B', bench:'#38BDF8', text:'#E6EDF3', muted:'#8B949E', surface:'#11141A', elev:'#161B22', border:'#1F2633' };
  const AX = { gridcolor:'#1F2633', zerolinecolor:'#263042', linecolor:'#1F2633', tickfont:{family:'JetBrains Mono',size:10,color:'#8B949E'} };
  const BASE_LAYOUT = { paper_bgcolor:COLORS.surface, plot_bgcolor:COLORS.surface, font:{family:'JetBrains Mono',size:10,color:COLORS.text}, margin:{l:64,r:24,t:30,b:44}, showlegend:false, hoverlabel:{bgcolor:'#161B22', bordercolor:'#1F2633', font:{family:'JetBrains Mono',size:11,color:'#E6EDF3'}} };
  const $ = (sel, root) => (root || document).querySelector(sel);
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (ch) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  const isNum = (v) => typeof v === 'number' && isFinite(v);
  const fx = (v, d) => isNum(v) ? v.toFixed(d == null ? 2 : d) : '—';
  const fint = (v) => isNum(v) ? Math.round(v).toLocaleString('en-US') : '—';
  const signCls = (v) => !isNum(v) ? 'muted' : (v > 0 ? 'pos' : (v < 0 ? 'neg' : 'muted'));
  const nd = (reason) => '<div class="nodata"><b>NO DATA</b> — ' + esc(reason || 'artifact not present') + '</div>';
  const chip = (text, cls) => '<span class="chip ' + (cls||'') + '">' + esc(text) + '</span>';
  const hasPlotly = () => typeof window.Plotly !== 'undefined';
  function draw(elId, traces, layout, cfg){
    const el = document.getElementById(elId);
    if(!el) return;
    if(!hasPlotly()){
      el.innerHTML = '<div class="nodata"><b>PLOTLY UNAVAILABLE</b> — CDN blocked or offline. Tables/KPIs in this page remain valid.</div>';
      return;
    }
    window.Plotly.react(el, traces, Object.assign({}, BASE_LAYOUT, layout || {}), Object.assign({displaylogo:false, responsive:true, modeBarButtonsToRemove:['lasso2d','select2d']}, cfg || {}));
  }
  function verdictClass(v){
    const s = String(v || '').toUpperCase();
    if(s.indexOf('PASS') >= 0) return 'pass';
    if(s.indexOf('REJECT') >= 0 || s.indexOf('BLOCK') >= 0) return 'reject';
    return 'warn';
  }
  function headerChips(){
    const inst = P.instruments[state.instrument];
    const chips = [];
    if(LAB){
      const wps = LAB.wp_status || [];
      const wpDone = wps.filter((w) => w.status === 'COMMITTED').length;
      if(wps.length) chips.push(chip('WP ' + wpDone + '/' + wps.length, wpDone === wps.length ? 'pass' : 'warn'));
      const fa = LAB.forensic_audit || {};
      if(fa.status === 'OK' && fa.counts){
        const crit = fa.counts.critical || 0;
        const warn = fa.counts.warn || 0;
        chips.push(chip('FORENSIC ' + crit + 'C/' + warn + 'W', crit > 0 ? 'reject' : (warn > 0 ? 'warn' : 'pass')));
      }
      chips.push(chip('RUNS ' + (LAB.runs_count != null ? LAB.runs_count : (LAB.runs || []).length), 'bench'));
    }
    chips.push(chip('VERDICT ' + (inst.status.verdict || 'NO_DATA'), verdictClass(inst.status.verdict)));
    chips.push(chip('SWAP ' + inst.status.swap, inst.status.swap === 'VERIFIED' ? 'pass' : 'warn'));
    if(P.meta.phase) chips.push(chip(String(P.meta.phase).toUpperCase(), 'bench'));
    if(P.meta.mode) chips.push(chip(String(P.meta.mode), 'warn'));
    $('#status-chips').innerHTML = chips.join('');
  }
  function showToast(msg){
    const el = $('#copy-toast');
    if(!el) return;
    el.textContent = msg;
    setTimeout(() => { if(el.textContent === msg) el.textContent = ''; }, 2400);
  }
  function exportSnapshotJson(){
    const blob = new Blob([JSON.stringify({lab_data: LAB, payload_meta: P.meta}, null, 2)], {type: 'application/json'});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'aeterna_lab_snapshot_' + ((LAB && LAB.git_commit) || 'local') + '.json';
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast('exported');
  }
  function copySnapshotJson(){
    const txt = JSON.stringify({
      generated_wib: LAB ? LAB.generated_wib : P.meta.generated_utc,
      git_commit: LAB ? LAB.git_commit : 'N/A',
      runs_count: LAB ? LAB.runs_count : 0,
      forensic_audit: LAB && LAB.forensic_audit ? {verdict: LAB.forensic_audit.verdict, counts: LAB.forensic_audit.counts} : null,
      latest_compare_status: LAB && LAB.latest_compare ? LAB.latest_compare.status : null
    }, null, 2);
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(txt).then(() => showToast('copied'), () => showToast('copy failed'));
    } else {
      showToast('clipboard n/a');
    }
  }
  function initHeader(){
    const sel = $('#instrument-select');
    sel.innerHTML = P.meta.instrument_order.map((k) => '<option value="' + esc(k) + '">' + esc(P.instruments[k].display) + '</option>').join('');
    sel.value = state.instrument;
    sel.addEventListener('change', () => { state.instrument = sel.value; ledgerFilter = 'ALL'; render(); });
    document.querySelectorAll('.tab').forEach((btn) => btn.addEventListener('click', () => setTab(btn.dataset.tab)));
    const expBtn = $('#btn-export-json');
    if(expBtn) expBtn.addEventListener('click', exportSnapshotJson);
    const cpBtn = $('#btn-copy-json');
    if(cpBtn) cpBtn.addEventListener('click', copySnapshotJson);
    const labNote = LAB ? (' · Ledger: <code>' + esc(LAB.history_ledger_path || 'data/lab_history/runs.jsonl') + '</code> (' + esc(LAB.runs_count || 0) + ' runs) · Commit <code>' + esc(LAB.git_commit || 'UNKNOWN') + '</code> (' + esc(LAB.git_branch || 'UNKNOWN') + ') · WIB ' + esc(LAB.generated_wib || 'N/A')) : '';
    $('#footer').innerHTML = 'Generated ' + esc(P.meta.generated_utc) + ' by <code>' + esc(P.meta.generator) + '</code> (read-only). ' + esc(P.meta.disclaimer) + labNote +
      '<br>Bootstrap/MC: paths=' + esc(P.meta.mc_params.paths) + ' block=' + esc(P.meta.mc_params.block) + ' seed=' + esc(P.meta.mc_params.seed) + '. Self-contained file:// HTML — OVERVIEW &amp; HISTORY charts use inline SVG (zero CDN required).';
  }
  function setTab(tab){
    state.tab = tab;
    document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
    document.querySelectorAll('.panel').forEach((p) => p.classList.toggle('active', p.id === 'panel-' + tab.toLowerCase()));
    const sel = $('#instrument-select');
    if(sel) sel.style.display = (tab === 'STRATEGY' || tab === 'BACKTEST') ? '' : 'none';
    render();
  }
  function render(){
    headerChips();
    if(state.tab === 'OVERVIEW') renderOverview();
    else if(state.tab === 'HISTORY') renderHistory();
    else if(state.tab === 'PORTFOLIO') renderPortfolio();
    else if(state.tab === 'STRATEGY') renderStrategy();
    else renderBacktest();
  }
  function kpi(label, value, sub, cls){
    return '<div class="kpi"><div class="l">' + esc(label) + '</div><div class="v ' + (cls||'') + '">' + value + '</div>' + (sub ? '<div class="s">' + esc(sub) + '</div>' : '') + '</div>';
  }

  /* ---------------- OVERVIEW & HISTORY (INLINE SVG, ZERO-CDN) ---------------- */
  const fxNA = (v, d, sfx) => isNum(v) ? v.toFixed(d == null ? 2 : d) + (sfx || '') : 'N/A';
  const fintNA = (v) => isNum(v) ? Math.round(v).toLocaleString('en-US') : 'N/A';
  const naStr = (v) => (v == null || v === '') ? 'N/A' : String(v);
  const wibDate = (run) => (run && run.timestamp_wib) ? String(run.timestamp_wib).slice(0, 10) : '';
  const wibShort = (ts) => ts ? String(ts).replace('T', ' ').replace('+07:00', ' WIB') : 'N/A';
  function weightedSleeveMetric(sleeves, field){
    if(!sleeves) return null;
    let tn = 0, ts = 0;
    Object.keys(sleeves).forEach((k) => {
      const s = sleeves[k];
      if(!s) return;
      const n = s.n_trades;
      const v = s[field];
      if(isNum(n) && n > 0 && isNum(v)){ ts += v * n; tn += n; }
    });
    return tn > 0 ? ts / tn : null;
  }
  function fmtDelta(a, b, d, sfx, lowerBetter){
    if(!isNum(a) || !isNum(b)) return '<span class="delta-flat">N/A</span>';
    const diff = b - a;
    if(Math.abs(diff) < 1e-9) return '<span class="delta-flat">0.00' + (sfx || '') + '</span>';
    const good = lowerBetter ? diff < 0 : diff > 0;
    const cls = good ? 'delta-pos' : 'delta-neg';
    const arrow = diff > 0 ? '▲ +' : '▼ ';
    return '<span class="' + cls + '">' + arrow + diff.toFixed(d == null ? 2 : d) + (sfx || '') + '</span>';
  }
  function runPortfolioMetric(run, key){
    if(!run || !run.metrics) return null;
    const p = run.metrics.portfolio || {};
    if(key === 'mean_r') return isNum(p.mean_r) ? p.mean_r : weightedSleeveMetric(run.metrics.sleeves, 'mean_net_1x_r');
    if(key === 'mean_swap_r') return isNum(p.mean_swap_r) ? p.mean_swap_r : weightedSleeveMetric(run.metrics.sleeves, 'mean_swap_r');
    return isNum(p[key]) ? p[key] : null;
  }
  function svgLineChart(title, points, opts){
    const o = opts || {};
    const valid = points.filter((pt) => isNum(pt.y));
    if(!valid.length) return '<div class="nodata"><b>N/A</b> — no numeric points recorded for ' + esc(title) + '</div>';
    const W = 540, H = 190, L = 48, R = 18, T = 22, B = 42;
    const pw = W - L - R, ph = H - T - B;
    const ys = valid.map((p) => p.y);
    if(isNum(o.refLine)) ys.push(o.refLine);
    let minY = Math.min.apply(null, ys), maxY = Math.max.apply(null, ys);
    if(minY === maxY){ minY -= 1; maxY += 1; }
    const pad = (maxY - minY) * 0.12;
    minY -= pad; maxY += pad;
    const xPos = (i) => valid.length === 1 ? L + pw / 2 : L + (i / (valid.length - 1)) * pw;
    const yPos = (y) => T + (1 - (y - minY) / (maxY - minY)) * ph;
    let svg = '<div class="svg-wrap"><svg class="svg-chart" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="' + esc(title) + '">';
    svg += '<rect x="0" y="0" width="' + W + '" height="' + H + '" fill="#11141A"/>';
    for(let g = 0; g <= 4; g++){
      const gy = T + (g / 4) * ph;
      const gv = maxY - (g / 4) * (maxY - minY);
      svg += '<line x1="' + L + '" y1="' + gy.toFixed(1) + '" x2="' + (W - R) + '" y2="' + gy.toFixed(1) + '" stroke="#1F2633" stroke-width="1"/>';
      svg += '<text x="' + (L - 6) + '" y="' + (gy + 3).toFixed(1) + '" text-anchor="end" fill="#8B949E" font-family="JetBrains Mono,monospace" font-size="9">' + gv.toFixed(o.dec != null ? o.dec : 2) + (o.sfx || '') + '</text>';
    }
    if(isNum(o.refLine)){
      const ry = yPos(o.refLine);
      svg += '<line x1="' + L + '" y1="' + ry.toFixed(1) + '" x2="' + (W - R) + '" y2="' + ry.toFixed(1) + '" stroke="#EF4444" stroke-width="1.2" stroke-dasharray="4,3"/>';
      svg += '<text x="' + (W - R) + '" y="' + (ry - 4).toFixed(1) + '" text-anchor="end" fill="#EF4444" font-family="JetBrains Mono,monospace" font-size="9">' + esc(o.refLabel || ('limit ' + o.refLine)) + '</text>';
    }
    const pathD = valid.map((p, i) => (i === 0 ? 'M' : 'L') + xPos(i).toFixed(1) + ',' + yPos(p.y).toFixed(1)).join(' ');
    svg += '<path d="' + pathD + '" fill="none" stroke="' + (o.color || '#38BDF8') + '" stroke-width="2"/>';
    valid.forEach((p, i) => {
      const cx = xPos(i).toFixed(1), cy = yPos(p.y).toFixed(1);
      const dotColor = p.color || (o.color || '#38BDF8');
      svg += '<circle cx="' + cx + '" cy="' + cy + '" r="3.6" fill="' + dotColor + '" stroke="#090B0E" stroke-width="1"><title>' + esc(p.tip || (p.label + ': ' + p.y)) + '</title></circle>';
      if(i === 0 || i === valid.length - 1 || (valid.length <= 8)){
        svg += '<text x="' + cx + '" y="' + (H - B + 14) + '" text-anchor="middle" fill="#8B949E" font-family="JetBrains Mono,monospace" font-size="8.5">' + esc(p.label) + '</text>';
      }
    });
    svg += '<text x="' + L + '" y="14" fill="#E6EDF3" font-family="JetBrains Mono,monospace" font-size="10" font-weight="600">' + esc(title) + '</text>';
    svg += '</svg></div>';
    return svg;
  }
  function svgGroupedBarChart(title, labels, exVals, fpVals, opts){
    const o = opts || {};
    const all = exVals.concat(fpVals).filter(isNum);
    if(!all.length) return '<div class="nodata"><b>N/A</b> — no sleeve values available</div>';
    const W = 540, H = 200, L = 46, R = 16, T = 26, B = 32;
    const pw = W - L - R, ph = H - T - B;
    let minY = Math.min(0, Math.min.apply(null, all));
    let maxY = Math.max(0, Math.max.apply(null, all));
    if(minY === maxY){ maxY = 1; }
    const pad = (maxY - minY) * 0.14;
    if(maxY > 0) maxY += pad;
    if(minY < 0) minY -= pad;
    const yPos = (y) => T + (1 - (y - minY) / (maxY - minY)) * ph;
    const y0 = yPos(0);
    const groupW = pw / labels.length;
    const barW = Math.min(34, groupW * 0.3);
    let svg = '<div class="svg-wrap"><svg class="svg-chart" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="' + esc(title) + '">';
    svg += '<rect x="0" y="0" width="' + W + '" height="' + H + '" fill="#11141A"/>';
    svg += '<line x1="' + L + '" y1="' + y0.toFixed(1) + '" x2="' + (W - R) + '" y2="' + y0.toFixed(1) + '" stroke="#303846" stroke-width="1"/>';
    for(let g = 0; g <= 3; g++){
      const gy = T + (g / 3) * ph;
      const gv = maxY - (g / 3) * (maxY - minY);
      svg += '<line x1="' + L + '" y1="' + gy.toFixed(1) + '" x2="' + (W - R) + '" y2="' + gy.toFixed(1) + '" stroke="#1F2633" stroke-width="1"/>';
      svg += '<text x="' + (L - 5) + '" y="' + (gy + 3).toFixed(1) + '" text-anchor="end" fill="#8B949E" font-family="JetBrains Mono,monospace" font-size="9">' + gv.toFixed(o.dec != null ? o.dec : 2) + '</text>';
    }
    labels.forEach((lbl, i) => {
      const gx = L + i * groupW + groupW / 2;
      const ev = exVals[i], fv = fpVals[i];
      if(isNum(ev)){
        const y = yPos(Math.max(0, ev)), h = Math.abs(yPos(ev) - y0);
        svg += '<rect x="' + (gx - barW - 2).toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + Math.max(1, h).toFixed(1) + '" fill="#38BDF8"><title>' + esc(lbl + ' Exness: ' + ev) + '</title></rect>';
      }
      if(isNum(fv)){
        const y = yPos(Math.max(0, fv)), h = Math.abs(yPos(fv) - y0);
        svg += '<rect x="' + (gx + 2).toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + Math.max(1, h).toFixed(1) + '" fill="#F59E0B"><title>' + esc(lbl + ' FundingPips: ' + fv) + '</title></rect>';
      }
      svg += '<text x="' + gx.toFixed(1) + '" y="' + (H - 12) + '" text-anchor="middle" fill="#E6EDF3" font-family="JetBrains Mono,monospace" font-size="10">' + esc(lbl) + '</text>';
    });
    svg += '<text x="' + L + '" y="14" fill="#E6EDF3" font-family="JetBrains Mono,monospace" font-size="10" font-weight="600">' + esc(title) + '</text>';
    svg += '<rect x="' + (W - 170) + '" y="6" width="9" height="9" fill="#38BDF8"/><text x="' + (W - 157) + '" y="14" fill="#8B949E" font-family="JetBrains Mono,monospace" font-size="9">Exness</text>';
    svg += '<rect x="' + (W - 108) + '" y="6" width="9" height="9" fill="#F59E0B"/><text x="' + (W - 95) + '" y="14" fill="#8B949E" font-family="JetBrains Mono,monospace" font-size="9">FundingPips</text>';
    svg += '</svg></div>';
    return svg;
  }
  function renderOverview(){
    const panel = $('#panel-overview');
    if(!LAB){
      panel.innerHTML = nd('window.__AETERNA_LAB_DATA__ is absent. Run uv run python scripts/lab_history.py --backfill-existing --rebuild');
      return;
    }
    const th = LAB.thresholds || {};
    const ddLim = isNum(th.p95_dd_target_pct) ? th.p95_dd_target_pct : null;
    const dlLim = isNum(th.daily_loss_cap_pct) ? th.daily_loss_cap_pct : null;
    const fa = LAB.forensic_audit || {};
    const faCrit = fa.counts ? fa.counts.critical : null;
    const faWarn = fa.counts ? fa.counts.warn : null;
    const cmp = LAB.latest_compare;
    const wps = LAB.wp_status || [];
    const wpDone = wps.filter((w) => w.status === 'COMMITTED').length;

    let html = '';
    // Provenance & Warning Banner
    const assumptions = LAB.assumptions || [];
    const hasCrit = assumptions.some((a) => a.level === 'CRITICAL') || (isNum(faCrit) && faCrit > 0);
    html += '<div class="banner ' + (hasCrit ? '' : (assumptions.length ? 'warn' : 'ok')) + '">';
    html += '<strong>PROVENANCE &amp; ACTIVE WARNINGS</strong> — git <code>' + esc(LAB.git_commit || 'UNKNOWN') + '</code> (' + esc(LAB.git_branch || 'UNKNOWN') + ')' +
      ' · Dashboard built: ' + esc(wibShort(LAB.generated_wib)) + ' (' + esc(LAB.generated_utc || 'N/A') + ')' +
      (cmp ? ' · Compare source: <code>' + esc(cmp.source_artifact) + '</code> @ ' + esc(wibShort(cmp.timestamp_wib)) : '') +
      (fa.generated_utc ? ' · Forensic: <code>' + esc(fa.source_artifact) + '</code> @ ' + esc(fa.generated_utc) : '');
    if(assumptions.length){
      html += '<ul class="banner-list">' + assumptions.map((a) => '<li><strong class="' + (a.level === 'CRITICAL' ? 'neg' : 'warn') + '">[' + esc(a.kind) + ']</strong> ' + esc(a.text) + '</li>').join('') + '</ul>';
    }
    html += '</div>';

    // KPI Strip from FundingPips adjusted_012_cons (fallback N/A)
    const fpCons = cmp && cmp.prop_50k && cmp.prop_50k.profiles ? cmp.prop_50k.profiles.adjusted_012_cons : null;
    const fpTgt = cmp && cmp.prop_50k && cmp.prop_50k.profiles ? cmp.prop_50k.profiles.adjusted_012_target : null;
    html += '<div class="kpi-strip">' +
      kpi('FP Cons CAGR', fpCons ? fxNA(fpCons.cagr_pct, 2, '%') : 'N/A', 'target: ' + (fpTgt ? fxNA(fpTgt.cagr_pct, 2, '%') : 'N/A'), fpCons && fpCons.cagr_pct > 0 ? 'pos' : '') +
      kpi('FP Cons PF', fpCons ? fxNA(fpCons.profit_factor, 3) : 'N/A', 'recovery: ' + (fpCons ? fxNA(fpCons.recovery_factor, 2) : 'N/A'), fpCons && fpCons.profit_factor >= 1.2 ? 'pos' : '') +
      kpi('FP Cons MC p95 DD', fpCons ? fxNA(fpCons.mc_p95_max_dd_pct, 2, '%') : 'N/A', 'limit < ' + fxNA(ddLim, 1, '%') + ' · target ' + (fpTgt ? fxNA(fpTgt.mc_p95_max_dd_pct, 2, '%') : 'N/A'), fpCons && isNum(ddLim) && fpCons.mc_p95_max_dd_pct < ddLim ? 'pos' : 'neg') +
      kpi('FP p99 Daily Loss', fpCons ? fxNA(fpCons.mc_p99_daily_loss_pct, 2, '%') : 'N/A', 'limit < ' + fxNA(dlLim, 1, '%') + ' · emp DD ' + (fpCons ? fxNA(fpCons.max_empirical_dd_pct, 2, '%') : 'N/A'), fpCons && isNum(dlLim) && fpCons.mc_p99_daily_loss_pct < dlLim ? 'pos' : 'neg') +
      kpi('Forensic Audit', fa.verdict ? esc(fa.verdict) : 'N/A', 'critical=' + naStr(faCrit) + ' · warn=' + naStr(faWarn), fa.verdict === 'PASS' ? 'pos' : (fa.verdict === 'FAIL' ? 'neg' : 'warn')) +
      kpi('WP-1..WP-7', wpDone + ' / ' + wps.length, 'runs logged: ' + naStr(LAB.runs_count), wpDone === wps.length ? 'pos' : 'warn') +
      '</div>';

    // Overall 4-Sleeve Scorecard: Exness vs FundingPips (adjusted_012_cons & adjusted_012_target)
    html += '<div class="card"><h3>Overall 4-Sleeve Scorecard — FundingPips 50K vs Exness Baseline</h3>';
    if(cmp && cmp.exness && cmp.prop_50k){
      const ec = cmp.exness.profiles.adjusted_012_cons || {};
      const et = cmp.exness.profiles.adjusted_012_target || {};
      const fc = cmp.prop_50k.profiles.adjusted_012_cons || {};
      const ft = cmp.prop_50k.profiles.adjusted_012_target || {};
      const exMeanR = weightedSleeveMetric(cmp.exness.sleeves, 'mean_net_1x_r');
      const fpMeanR = weightedSleeveMetric(cmp.prop_50k.sleeves, 'mean_net_1x_r');
      const exSwapR = weightedSleeveMetric(cmp.exness.sleeves, 'mean_swap_r');
      const fpSwapR = weightedSleeveMetric(cmp.prop_50k.sleeves, 'mean_swap_r');
      const rows = [
        ['CAGR %', ec.cagr_pct, fc.cagr_pct, et.cagr_pct, ft.cagr_pct, 2, '%', false],
        ['Net Profit %', ec.net_profit_pct, fc.net_profit_pct, et.net_profit_pct, ft.net_profit_pct, 2, '%', false],
        ['Profit Factor', ec.profit_factor, fc.profit_factor, et.profit_factor, ft.profit_factor, 3, '', false],
        ['Recovery Factor', ec.recovery_factor, fc.recovery_factor, et.recovery_factor, ft.recovery_factor, 2, '', false],
        ['Emp Max DD %', ec.max_empirical_dd_pct, fc.max_empirical_dd_pct, et.max_empirical_dd_pct, ft.max_empirical_dd_pct, 2, '%', true],
        ['MC p95 DD % (limit < ' + fxNA(ddLim, 1, '%') + ')', ec.mc_p95_max_dd_pct, fc.mc_p95_max_dd_pct, et.mc_p95_max_dd_pct, ft.mc_p95_max_dd_pct, 2, '%', true],
        ['p99 Daily Loss % (limit < ' + fxNA(dlLim, 1, '%') + ')', ec.mc_p99_daily_loss_pct, fc.mc_p99_daily_loss_pct, et.mc_p99_daily_loss_pct, ft.mc_p99_daily_loss_pct, 2, '%', true],
        ['Mean R (weighted)', exMeanR, fpMeanR, exMeanR, fpMeanR, 4, 'R', false],
        ['Swap / Trade (R, weighted)', exSwapR, fpSwapR, exSwapR, fpSwapR, 4, 'R', false],
        ['Green Months (all %)', ec.green_months_pct, fc.green_months_pct, et.green_months_pct, ft.green_months_pct, 2, '%', false],
        ['Trades / Week', ec.trades_per_week, fc.trades_per_week, et.trades_per_week, ft.trades_per_week, 2, '', false],
        ['Total Trades', ec.total_trades, fc.total_trades, et.total_trades, ft.total_trades, 0, '', false]
      ];
      html += '<div class="table-wrap"><table><thead><tr><th class="l">Metric</th><th>Exness Cons</th><th>FP Cons</th><th>Δ Cons</th><th>Exness Target</th><th>FP Target</th><th>Δ Target</th></tr></thead><tbody>';
      rows.forEach((r) => {
        html += '<tr><td class="l">' + esc(r[0]) + '</td>' +
          '<td>' + fxNA(r[1], r[5], r[6]) + '</td><td>' + fxNA(r[2], r[5], r[6]) + '</td><td>' + fmtDelta(r[1], r[2], r[5], r[6], r[7]) + '</td>' +
          '<td>' + fxNA(r[3], r[5], r[6]) + '</td><td>' + fxNA(r[4], r[5], r[6]) + '</td><td>' + fmtDelta(r[3], r[4], r[5], r[6], r[7]) + '</td></tr>';
      });
      html += '</tbody></table></div>';
      html += '<div class="subnote">Status: <strong>' + esc(naStr(cmp.status)) + '</strong> · Profiles: <code>adjusted_012_cons</code> &amp; <code>adjusted_012_target</code> · Source: <code>' + esc(cmp.source_artifact) + '</code>';
      if(cmp.prop_50k_btc_sensitivity){
        const sc = (cmp.prop_50k_btc_sensitivity.profiles || {}).adjusted_012_cons || {};
        const st = (cmp.prop_50k_btc_sensitivity.profiles || {}).adjusted_012_target || {};
        html += '<br>BTC ' + esc(cmp.prop_50k_btc_sensitivity.btc_commission_bps_rt) + ' bps RT sensitivity — Cons: CAGR ' + fxNA(sc.cagr_pct, 2, '%') + ' / PF ' + fxNA(sc.profit_factor, 3) + ' / p95 DD ' + fxNA(sc.mc_p95_max_dd_pct, 2, '%') +
          ' · Target: CAGR ' + fxNA(st.cagr_pct, 2, '%') + ' / PF ' + fxNA(st.profit_factor, 3) + ' / p95 DD ' + fxNA(st.mc_p95_max_dd_pct, 2, '%');
      }
      html += '</div>';
    } else {
      html += nd('data/exness_vs_fundingpips_4sleeve_report.json not present');
    }
    html += '</div>';

    // Per-Sleeve Breakdown & Inline SVG Comparison Charts
    const sleeveOrder = LAB.sleeve_order || ['XAUUSD', 'NDX100', 'BTCUSD', 'USDJPY'];
    html += '<div class="grid grid-2">';
    html += '<div class="card"><h3>Per-Sleeve Breakdown (Exness vs FundingPips)</h3>';
    if(cmp && cmp.exness && cmp.prop_50k){
      html += '<div class="table-wrap"><table><thead><tr><th class="l">Sleeve</th><th>n</th><th>EX bps</th><th>FP bps</th><th>EX MeanR</th><th>FP MeanR</th><th>EX PF</th><th>FP PF</th><th>EX Swap/Tr</th><th>FP Swap/Tr</th></tr></thead><tbody>';
      sleeveOrder.forEach((s) => {
        const es = cmp.exness.sleeves[s] || {};
        const fs = cmp.prop_50k.sleeves[s] || {};
        html += '<tr><td class="l"><strong>' + esc(s) + '</strong></td>' +
          '<td>' + fintNA(fs.n_trades != null ? fs.n_trades : es.n_trades) + '</td>' +
          '<td>' + fxNA(es.rt_bps, 2) + '</td><td>' + fxNA(fs.rt_bps, 2) + '</td>' +
          '<td class="' + signCls(es.mean_net_1x_r) + '">' + fxNA(es.mean_net_1x_r, 4) + '</td>' +
          '<td class="' + signCls(fs.mean_net_1x_r) + '">' + fxNA(fs.mean_net_1x_r, 4) + '</td>' +
          '<td>' + fxNA(es.pf_1x, 3) + '</td><td>' + fxNA(fs.pf_1x, 3) + '</td>' +
          '<td class="' + signCls(es.mean_swap_r) + '">' + fxNA(es.mean_swap_r, 4) + '</td>' +
          '<td class="' + signCls(fs.mean_swap_r) + '">' + fxNA(fs.mean_swap_r, 4) + '</td></tr>';
      });
      html += '</tbody></table></div>';
    } else {
      html += nd('No 4-sleeve comparison artifact');
    }
    html += '</div>';

    html += '<div class="card"><h3>Per-Sleeve Visual Comparison (Inline SVG)</h3>';
    if(cmp && cmp.exness && cmp.prop_50k){
      html += svgGroupedBarChart('Mean Net 1x R per Sleeve', sleeveOrder,
        sleeveOrder.map((s) => (cmp.exness.sleeves[s] || {}).mean_net_1x_r),
        sleeveOrder.map((s) => (cmp.prop_50k.sleeves[s] || {}).mean_net_1x_r),
        {dec: 3});
      html += svgGroupedBarChart('Profit Factor (1x) per Sleeve', sleeveOrder,
        sleeveOrder.map((s) => (cmp.exness.sleeves[s] || {}).pf_1x),
        sleeveOrder.map((s) => (cmp.prop_50k.sleeves[s] || {}).pf_1x),
        {dec: 2});
    } else {
      html += nd('No 4-sleeve comparison artifact');
    }
    html += '</div></div>';

    // Cross-Run Trend Charts (Inline SVG)
    const runs = (LAB.runs || []).filter((r) => r.broker_venue !== 'audit_readonly');
    const makePts = (key, labelFn) => runs.map((r) => {
      const y = runPortfolioMetric(r, key);
      return {
        y: y,
        label: wibDate(r).slice(5) || 'run',
        color: String(r.broker_venue || '').indexOf('fundingpips') >= 0 ? '#F59E0B' : '#38BDF8',
        tip: wibShort(r.timestamp_wib) + ' | ' + r.broker_venue + ' | ' + r.strategy_id + ' | ' + (labelFn ? labelFn(y) : fxNA(y, 3))
      };
    });
    html += '<div class="grid grid-2">' +
      '<div class="card">' + svgLineChart('Trend Antar-Run: Profit Factor', makePts('profit_factor'), {color:'#10B981', dec:2}) + '</div>' +
      '<div class="card">' + svgLineChart('Trend Antar-Run: Mean Net 1x R', makePts('mean_r'), {color:'#38BDF8', dec:3, sfx:'R'}) + '</div>' +
      '</div>';
    html += '<div class="grid grid-2">' +
      '<div class="card">' + svgLineChart('Trend Antar-Run: CAGR %', makePts('cagr_pct'), {color:'#F59E0B', dec:2, sfx:'%'}) + '</div>' +
      '<div class="card">' + svgLineChart('Trend Antar-Run: MC p95 DD %', makePts('mc_p95_max_dd_pct'), {color:'#A78BFA', dec:2, sfx:'%', refLine:ddLim, refLabel:'guardrail < ' + fxNA(ddLim, 1, '%')}) + '</div>' +
      '</div>';

    // Equity/DD series honesty check
    const latestWithSeries = (LAB.runs || []).slice().reverse().find((r) => r.metrics && r.metrics.series && Array.isArray(r.metrics.series.equity) && r.metrics.series.equity.length);
    html += '<div class="card"><h3>Portfolio Equity / Drawdown Series</h3>';
    if(latestWithSeries){
      const ser = latestWithSeries.metrics.series;
      const ePts = ser.equity.map((v, i) => ({y: v, label: (ser.dates && ser.dates[i]) ? String(ser.dates[i]).slice(2, 10) : String(i), tip: ((ser.dates && ser.dates[i]) || i) + ': ' + v}));
      html += svgLineChart('Equity (' + latestWithSeries.strategy_id + ' · ' + latestWithSeries.broker_venue + ')', ePts, {color:'#10B981', dec:0});
    } else {
      html += nd('N/A — no portfolio equity/DD time series embedded in source JSON artifacts. Synthetic curves are strictly forbidden.');
    }
    html += '</div>';

    // WP-1..WP-7 status + Forensic Findings
    html += '<div class="grid grid-2">';
    html += '<div class="card"><h3>WP-1..WP-7 Readiness (from git log)</h3><div class="wp-grid">' +
      wps.map((w) => '<div class="wp-item ' + (w.status === 'COMMITTED' ? 'ok' : 'miss') + '">' +
        '<div class="wp-id"><span>' + esc(w.id) + '</span><span class="' + (w.status === 'COMMITTED' ? 'pos' : 'warn') + '">' + esc(w.status) + '</span></div>' +
        '<div class="wp-desc">' + esc(w.label) + '</div>' +
        '<div class="wp-meta">commit: ' + esc(w.commit) + ' · ' + esc(w.date) + '</div></div>').join('') +
      '</div></div>';

    html += '<div class="card"><h3>Forensic Audit Flags (' + esc(naStr(fa.verdict)) + ' — ' + naStr(faCrit) + ' CRIT / ' + naStr(faWarn) + ' WARN)</h3>';
    if(fa.status === 'OK' && Array.isArray(fa.findings) && fa.findings.length){
      html += '<div class="table-wrap" style="max-height:280px"><table><thead><tr><th class="l">Sev</th><th class="l">Check</th><th class="l">Title</th><th class="l">Evidence</th></tr></thead><tbody>' +
        fa.findings.map((f) => '<tr><td class="l ' + (f.severity === 'CRITICAL' ? 'neg' : 'warn') + '">' + esc(f.severity) + '</td><td class="l">' + esc(f.check) + '</td><td class="l">' + esc(f.title) + '</td><td class="l muted">' + esc(f.evidence) + '</td></tr>').join('') +
        '</tbody></table></div>';
    } else if(fa.status === 'OK'){
      html += '<div class="subnote pos">0 findings reported.</div>';
    } else {
      html += nd('data/forensic_audit.json missing. Run uv run python scripts/forensic_audit.py');
    }
    html += '</div></div>';
    panel.innerHTML = html;
  }

  function filteredRuns(){
    const all = (LAB && Array.isArray(LAB.runs)) ? LAB.runs.slice().reverse() : [];
    const f = state.filters;
    const q = (f.q || '').trim().toLowerCase();
    return all.filter((r) => {
      if(f.date && wibDate(r) !== f.date) return false;
      if(f.venue && r.broker_venue !== f.venue) return false;
      if(f.strategy && r.strategy_id !== f.strategy) return false;
      if(f.script && r.script_name !== f.script) return false;
      if(f.commit && r.git_commit !== f.commit) return false;
      if(q){
        const hay = [r.run_id, r.broker_venue, r.strategy_id, r.script_name, r.verdict, r.git_commit, r.source_artifact, (r.honesty_flags || []).join(' ')].join(' ').toLowerCase();
        if(hay.indexOf(q) < 0) return false;
      }
      return true;
    });
  }
  function ensureDefaultDiff(all){
    if(!all.length) return;
    const ids = {};
    all.forEach((r) => { ids[r.run_id] = r; });
    if(!state.diffB || !ids[state.diffB]) state.diffB = all[0].run_id;
    if(!state.diffA || !ids[state.diffA]){
      const fp = all.find((r) => r.broker_venue === 'fundingpips_50k');
      const ex = all.find((r) => r.broker_venue === 'exness' && r.script_name === 'scripts/compare_exness_vs_prop_4sleeve.py');
      if(fp && ex){ state.diffA = ex.run_id; state.diffB = fp.run_id; }
      else { state.diffA = all.length > 1 ? all[1].run_id : all[0].run_id; }
    }
    if(!state.selectedRunId || !ids[state.selectedRunId]) state.selectedRunId = state.diffB;
  }
  function runOptionLabel(r){
    return wibShort(r.timestamp_wib) + ' | ' + r.broker_venue + ' | ' + r.strategy_id + ' [' + r.verdict + '] (' + r.git_commit + ')';
  }
  function renderHistory(){
    const panel = $('#panel-history');
    if(!LAB){
      panel.innerHTML = nd('window.__AETERNA_LAB_DATA__ is absent.');
      return;
    }
    const allDesc = (LAB.runs || []).slice().reverse();
    ensureDefaultDiff(allDesc);
    const rows = filteredRuns();
    const uniq = (fn) => Array.from(new Set(allDesc.map(fn).filter(Boolean))).sort();
    const optHtml = (vals, cur) => '<option value="">ALL</option>' + vals.map((v) => '<option value="' + esc(v) + '"' + (v === cur ? ' selected' : '') + '>' + esc(v) + '</option>').join('');

    let html = '<div class="card"><h3>History Filters (Append-Only Ledger · ' + allDesc.length + ' total runs)</h3>' +
      '<div class="filter-bar">' +
      '<label>Tanggal (WIB)<select id="flt-date">' + optHtml(uniq(wibDate), state.filters.date) + '</select></label>' +
      '<label>Broker / Venue<select id="flt-venue">' + optHtml(uniq((r) => r.broker_venue), state.filters.venue) + '</select></label>' +
      '<label>Strategi<select id="flt-strategy">' + optHtml(uniq((r) => r.strategy_id), state.filters.strategy) + '</select></label>' +
      '<label>Skrip<select id="flt-script">' + optHtml(uniq((r) => r.script_name), state.filters.script) + '</select></label>' +
      '<label>Git Commit<select id="flt-commit">' + optHtml(uniq((r) => r.git_commit), state.filters.commit) + '</select></label>' +
      '<label>Search<input id="flt-q" type="text" placeholder="id / flag / source" value="' + esc(state.filters.q) + '"></label>' +
      '<button class="btn-mini" id="flt-reset">Reset</button>' +
      '</div></div>';

    // A/B Comparison Diff
    const runA = allDesc.find((r) => r.run_id === state.diffA) || null;
    const runB = allDesc.find((r) => r.run_id === state.diffB) || null;
    const diffOpts = (selId) => allDesc.map((r) => '<option value="' + esc(r.run_id) + '"' + (r.run_id === selId ? ' selected' : '') + '>' + esc(runOptionLabel(r)) + '</option>').join('');
    html += '<div class="card"><h3>A/B Comparison Diff (Baseline A → Target B)</h3>';
    if(allDesc.length){
      html += '<div class="diff-pickers">' +
        '<label>Run A (Baseline)<select id="diff-a">' + diffOpts(state.diffA) + '</select></label>' +
        '<label>Run B (Target)<select id="diff-b">' + diffOpts(state.diffB) + '</select></label>' +
        '<button class="btn-mini" id="btn-diff-latest">Latest vs Prev</button>' +
        '<button class="btn-mini" id="btn-diff-venues">Exness vs FundingPips</button>' +
        '</div>';
      const diffRows = [
        ['CAGR %', 'cagr_pct', 2, '%', false],
        ['Net Profit %', 'net_profit_pct', 2, '%', false],
        ['Profit Factor', 'profit_factor', 3, '', false],
        ['Recovery Factor', 'recovery_factor', 2, '', false],
        ['Emp Max DD %', 'max_empirical_dd_pct', 2, '%', true],
        ['MC p95 DD %', 'mc_p95_max_dd_pct', 2, '%', true],
        ['p99 Daily Loss %', 'mc_p99_daily_loss_pct', 2, '%', true],
        ['Mean Net 1x R', 'mean_r', 4, 'R', false],
        ['Swap / Trade (R)', 'mean_swap_r', 4, 'R', false],
        ['Total Trades', 'total_trades', 0, '', false]
      ];
      html += '<div class="grid grid-2">';
      html += '<div class="table-wrap"><table><thead><tr><th class="l">Portfolio Metric</th><th>Run A</th><th>Run B</th><th>Delta (B−A)</th></tr></thead><tbody>' +
        diffRows.map((dr) => {
          const va = runPortfolioMetric(runA, dr[1]);
          const vb = runPortfolioMetric(runB, dr[1]);
          return '<tr><td class="l">' + esc(dr[0]) + '</td><td>' + fxNA(va, dr[2], dr[3]) + '</td><td>' + fxNA(vb, dr[2], dr[3]) + '</td><td>' + fmtDelta(va, vb, dr[2], dr[3], dr[4]) + '</td></tr>';
        }).join('') + '</tbody></table></div>';

      const sleeveOrder = LAB.sleeve_order || ['XAUUSD', 'NDX100', 'BTCUSD', 'USDJPY'];
      html += '<div class="table-wrap"><table><thead><tr><th class="l">Sleeve</th><th>A MeanR</th><th>B MeanR</th><th>Δ MeanR</th><th>A PF</th><th>B PF</th><th>Δ PF</th><th>Δ Swap</th></tr></thead><tbody>' +
        sleeveOrder.map((s) => {
          const sa = (runA && runA.metrics && runA.metrics.sleeves && runA.metrics.sleeves[s]) || {};
          const sb = (runB && runB.metrics && runB.metrics.sleeves && runB.metrics.sleeves[s]) || {};
          return '<tr><td class="l"><strong>' + esc(s) + '</strong></td>' +
            '<td>' + fxNA(sa.mean_net_1x_r, 4) + '</td><td>' + fxNA(sb.mean_net_1x_r, 4) + '</td><td>' + fmtDelta(sa.mean_net_1x_r, sb.mean_net_1x_r, 4, 'R', false) + '</td>' +
            '<td>' + fxNA(sa.pf_1x, 3) + '</td><td>' + fxNA(sb.pf_1x, 3) + '</td><td>' + fmtDelta(sa.pf_1x, sb.pf_1x, 3, '', false) + '</td>' +
            '<td>' + fmtDelta(sa.mean_swap_r, sb.mean_swap_r, 4, 'R', false) + '</td></tr>';
        }).join('') + '</tbody></table></div></div>';
    } else {
      html += nd('No runs recorded yet.');
    }
    html += '</div>';

    // Timeline Table
    html += '<div class="card"><h3>History Timeline (' + rows.length + ' / ' + allDesc.length + ' shown — click=Target B &amp; detail, Shift+click=Baseline A)</h3>';
    html += '<div class="table-wrap" style="max-height:380px"><table><thead><tr>' +
      '<th class="l">Timestamp WIB</th><th class="l">Venue</th><th class="l">Strategy</th><th class="l">Script</th><th class="l">Verdict</th><th class="l">Commit</th>' +
      '<th>CAGR</th><th>PF</th><th>p95 DD</th><th>Mean R</th><th>Swap/Tr</th><th class="l">Flags</th></tr></thead><tbody>';
    if(!rows.length){
      html += '<tr><td colspan="12" class="l muted">No runs match current filter.</td></tr>';
    } else {
      rows.forEach((r) => {
        const cls = 'row-click' + (r.run_id === state.diffB ? ' row-sel-b' : (r.run_id === state.diffA ? ' row-sel-a' : ''));
        const fl = (r.honesty_flags || []).join(', ') || '—';
        html += '<tr class="' + cls + '" data-run="' + esc(r.run_id) + '">' +
          '<td class="l">' + esc(wibShort(r.timestamp_wib)) + '</td>' +
          '<td class="l">' + esc(r.broker_venue) + '</td>' +
          '<td class="l">' + esc(r.strategy_id) + '</td>' +
          '<td class="l muted">' + esc(String(r.script_name || '').replace('scripts/', '')) + '</td>' +
          '<td class="l ' + verdictClass(r.verdict) + '">' + esc(r.verdict) + '</td>' +
          '<td class="l"><code>' + esc(r.git_commit) + '</code></td>' +
          '<td>' + fxNA(runPortfolioMetric(r, 'cagr_pct'), 2, '%') + '</td>' +
          '<td>' + fxNA(runPortfolioMetric(r, 'profit_factor'), 3) + '</td>' +
          '<td>' + fxNA(runPortfolioMetric(r, 'mc_p95_max_dd_pct'), 2, '%') + '</td>' +
          '<td>' + fxNA(runPortfolioMetric(r, 'mean_r'), 4) + '</td>' +
          '<td>' + fxNA(runPortfolioMetric(r, 'mean_swap_r'), 4) + '</td>' +
          '<td class="l muted">' + esc(fl.slice(0, 72)) + (fl.length > 72 ? '…' : '') + '</td></tr>';
      });
    }
    html += '</tbody></table></div></div>';

    // Selected run detail drawer
    const selRun = allDesc.find((r) => r.run_id === state.selectedRunId) || null;
    if(selRun){
      html += '<div class="card"><h3>Selected Run Snapshot — <code>' + esc(selRun.run_id) + '</code></h3>' +
        '<div class="subnote">Source: <code>' + esc(naStr(selRun.source_artifact)) + '</code> · Cost config: <code>' + esc(naStr(selRun.cost_config)) + '</code> · Hash: <code>' + esc(naStr(selRun.payload_hash)) + '</code></div>' +
        '<pre class="detail-pre">' + esc(JSON.stringify(selRun, null, 2)) + '</pre></div>';
    }

    panel.innerHTML = html;
    const bindFlt = (id, key) => {
      const el = document.getElementById(id);
      if(el) el.addEventListener(id === 'flt-q' ? 'input' : 'change', () => { state.filters[key] = el.value; renderHistory(); });
    };
    bindFlt('flt-date', 'date');
    bindFlt('flt-venue', 'venue');
    bindFlt('flt-strategy', 'strategy');
    bindFlt('flt-script', 'script');
    bindFlt('flt-commit', 'commit');
    bindFlt('flt-q', 'q');
    const rst = document.getElementById('flt-reset');
    if(rst) rst.addEventListener('click', () => { state.filters = {date:'',venue:'',strategy:'',script:'',commit:'',q:''}; renderHistory(); });
    const dA = document.getElementById('diff-a');
    if(dA) dA.addEventListener('change', () => { state.diffA = dA.value; renderHistory(); });
    const dB = document.getElementById('diff-b');
    if(dB) dB.addEventListener('change', () => { state.diffB = dB.value; state.selectedRunId = dB.value; renderHistory(); });
    const bLatest = document.getElementById('btn-diff-latest');
    if(bLatest) bLatest.addEventListener('click', () => {
      if(allDesc.length >= 2){ state.diffB = allDesc[0].run_id; state.diffA = allDesc[1].run_id; state.selectedRunId = state.diffB; renderHistory(); }
    });
    const bVenues = document.getElementById('btn-diff-venues');
    if(bVenues) bVenues.addEventListener('click', () => {
      const fp = allDesc.find((r) => r.broker_venue === 'fundingpips_50k');
      const ex = allDesc.find((r) => r.broker_venue === 'exness' && r.script_name === 'scripts/compare_exness_vs_prop_4sleeve.py');
      if(fp && ex){ state.diffA = ex.run_id; state.diffB = fp.run_id; state.selectedRunId = fp.run_id; renderHistory(); }
    });
    panel.querySelectorAll('tr.row-click').forEach((tr) => tr.addEventListener('click', (ev) => {
      const rid = tr.dataset.run;
      if(ev.shiftKey){ state.diffA = rid; } else { state.diffB = rid; state.selectedRunId = rid; }
      renderHistory();
    }));
  }

  /* ---------------- PORTFOLIO ---------------- */
  function renderPortfolio(){
    const panel = $('#panel-portfolio');
    const pf = P.portfolio;
    const mode = state.mode;
    let html = '';
    html += '<div class="mode-switch">' +
      '<button class="mode-btn demo ' + (mode === 'DEMO' ? 'active' : '') + '" data-mode="DEMO">DEMO (MT5 Trial / Forward Test)</button>' +
      '<button class="mode-btn real ' + (mode === 'REAL' ? 'active' : '') + '" data-mode="REAL">REAL (Live / Funded Account)</button>' +
      '</div>';
    if(mode === 'REAL'){
      const r = pf.real;
      html += '<div class="banner"><strong>' + esc(r.message) + '</strong><br>' + esc(r.reason) + '<br>Source: data/trading.db (read-only). live-tagged rows = ' + esc(r.trades_rows) + '</div>';
      html += '<div class="card"><h3>Real account equity / drawdown</h3>' + nd('REAL ACCOUNT NOT CONNECTED — no live account equity series exists') + '</div>';
    } else {
      const d = pf.demo;
      const k = d.kpis;
      const ss = d.system_state || {};
      const ndr = k.no_data_reasons || {};
      html += '<div class="kpi-strip">' +
        kpi('Net Equity (snapshot)', isNum(k.net_equity_usd) ? '$' + fx(k.net_equity_usd, 2) : '—', 'snapshot UTC ' + (k.equity_snapshot_utc || 'n/a') + ' · not a live mark') +
        kpi('Total Return %', '—', 'NO DATA: ' + (ndr.total_return_pct || '')) +
        kpi('Max Drawdown %', '—', 'NO DATA: ' + (ndr.max_dd_pct || '')) +
        kpi('Open Risk %', '—', 'NO DATA: ' + (ndr.open_risk_pct || '')) +
        kpi('Active Positions', fint(k.active_positions), 'trades rows: ' + fint(d.trades_rows) + ' · closed: ' + fint(d.closed_positions.length)) +
        kpi('Profit Factor', '—', 'NO DATA: ' + (ndr.profit_factor || '')) +
        '</div>';
      html += '<div class="card"><h3>Forward-test mode note</h3><div class="subnote">' + esc(d.note) + '<br>State machine snapshot: <strong>' + esc(ss.state || 'n/a') + '</strong> · spread ' + esc(ss.current_spread == null ? 'n/a' : ss.current_spread) +
        ' · daily_pnl_usd ' + esc(ss.daily_pnl_usd == null ? 'n/a' : ss.daily_pnl_usd) + ' · trades_today ' + esc(ss.trades_today_count == null ? 'n/a' : ss.trades_today_count) + '</div></div>';
      html += '<div class="grid grid-2">' +
        '<div class="card"><h3>Equity Curve vs Underwater Drawdown</h3>' + (d.equity_curve.status === 'OK' ? '<div id="pf-equity" class="chart"></div>' : nd(d.equity_curve.reason)) + '</div>' +
        '<div class="card"><h3>Mismatch Parity — Demo/Forward vs Backtest</h3>' + nd(d.parity.reason) + '</div>' +
        '</div>';
    }
    const corr = pf.correlation;
    html += '<div class="grid grid-2">' +
      '<div class="card"><h3>Daily Return Correlation Matrix — H4 parquet closes (threshold 0.35)</h3>' + (corr.status === 'OK' ? '<div id="corr-chart" class="chart"></div>' + corrTable(corr) : nd(corr.reason)) + '</div>' +
      '<div class="card"><h3>Exposure &amp; Allocation Breakdown</h3>' + exposureHtml(pf.exposure) + '</div>' +
      '</div>';
    panel.innerHTML = html;
    panel.querySelectorAll('.mode-btn').forEach((b) => b.addEventListener('click', () => { state.mode = b.dataset.mode; renderPortfolio(); }));
    if(state.mode === 'DEMO' && pf.demo.equity_curve.status === 'OK') drawEquity('pf-equity', pf.demo.equity_curve);
    if(corr.status === 'OK') drawCorrelation(corr);
  }
  function corrTable(corr){
    const rows = [];
    for(let i = 0; i < corr.labels.length; i++){
      for(let j = i + 1; j < corr.labels.length; j++){
        const v = corr.values[i][j];
        const n = corr.samples[i][j];
        const w = corr.windows[i][j];
        rows.push('<tr><td>' + esc(corr.labels[i]) + ' / ' + esc(corr.labels[j]) + '</td><td class="' + (v != null && v > corr.threshold ? 'warn' : '') + '">' + (v == null ? 'NO DATA' : fx(v, 3)) + '</td><td>' + (n == null ? '—' : fint(n)) + '</td><td class="l">' + esc(w || '—') + '</td></tr>');
      }
    }
    return '<div class="table-wrap" style="max-height:180px;margin-top:8px"><table><thead><tr><th class="l">Pair</th><th>Corr</th><th>n days</th><th class="l">Window</th></tr></thead><tbody>' + rows.join('') + '</tbody></table></div>' +
      '<div class="subnote">' + esc(corr.method) + '<br>Threshold ' + esc(corr.threshold) + ' (cells above threshold flagged ⚠). <strong>Not</strong> live-account results.</div>';
  }
  function drawCorrelation(corr){
    const text = corr.values.map((row) => row.map((v) => v == null ? 'NO DATA' : (v.toFixed(3) + (v > corr.threshold && v !== 1 ? ' ⚠' : ''))));
    draw('corr-chart', [{
      type: 'heatmap', z: corr.values, x: corr.labels, y: corr.labels, zmin: -1, zmax: 1,
      colorscale: [[0,'#0E2A3B'],[0.5,'#161B22'],[1,'#7A4A08']],
      text: text, texttemplate: '%{text}', textfont: {size: 11, family: 'JetBrains Mono', color: '#E6EDF3'},
      hovertemplate: '%{y} × %{x}<br>corr=%{z:.4f}<extra></extra>', colorbar: {thickness: 10, tickfont: {size: 9, color: '#8B949E'}}
    }], {margin: {l: 80, r: 20, t: 10, b: 50}, height: 330}, {});
  }
  function exposureHtml(ex){
    let html = '<div class="table-wrap" style="max-height:220px"><table><thead><tr><th class="l">Trade</th><th class="l">Pair</th><th class="l">Dir</th><th class="l">Tag</th><th class="l">Strategy</th><th>Entry</th><th>SL</th><th>TP</th><th>Lot</th><th class="l">Entry UTC</th></tr></thead><tbody>';
    if(!ex.open_positions.length) html += '<tr><td colspan="10" class="l muted">0 open positions in trading.db</td></tr>';
    ex.open_positions.forEach((t) => {
      html += '<tr><td class="l">' + esc(t.trade_id) + '</td><td class="l">' + esc(t.pair) + '</td><td class="l">' + esc(t.direction) + '</td><td class="l">' + esc(t.data_tag) + '</td><td class="l">' + esc(t.strategy_selected) + '</td><td>' + esc(t.entry_price) + '</td><td>' + esc(t.sl) + '</td><td>' + esc(t.tp) + '</td><td>' + esc(t.lot_size) + '</td><td class="l">' + esc(t.timestamp_entry_utc) + '</td></tr>';
    });
    html += '</tbody></table></div>';
    const rec = ex.recommended || {};
    if(rec.status === 'OK'){
      html += '<div class="subnote"><strong>Research risk split (portfolio simulation, not an instruction):</strong> XAUUSD ' + fx(rec.risk_xau_pct, 2) + '% · NAS100 ' + fx(rec.risk_nas_pct, 2) +
        '% · empirical net ' + fx(rec.empirical_net_pct, 2) + '% · empirical max DD ' + fx(rec.empirical_max_dd_pct, 2) + '% · p95 DD ' + fx(rec.p95_max_dd_pct, 2) + '% · daily corr ' + fx(rec.daily_return_correlation, 3) +
        ' · verdict ' + esc(rec.verdict) + ' (' + esc(rec.era) + ')<br>Source: ' + esc(rec.source) + '</div>';
    } else {
      html += '<div class="subnote">' + nd(rec.reason) + '</div>';
    }
    return html;
  }

  /* ---------------- STRATEGY ---------------- */
  function renderStrategy(){
    const panel = $('#panel-strategy');
    const inst = P.instruments[state.instrument];
    const s = inst.strategy;
    const mm = s.mae_mfe_scatter;
    const rc = mm.report_correlations || {};
    const ax = s.anatomy_exits || { status: 'NO_DATA' };
    const sess = s.session || { status: 'NO_DATA' };
    const roll = s.rolling_expectancy || { status: 'NO_DATA' };
    let html = '<div class="card"><h3>' + esc(inst.display) + ' — Strategy Diagnosis</h3><div class="subnote">Verdict <strong>' + esc(inst.status.verdict) + '</strong> · source <code>' + esc(inst.status.verdict_source) + '</code>' + (mm.status === 'OK' ? ' · anatomy: <code>' + esc(mm.source) + '</code>' : ' · per-trade anatomy NO DATA') + '</div></div>';
    if(mm.status === 'OK'){
      const ch = mm.runner_chokehold || {};
      const m3 = ch.mfe_ge_3r || {};
      const m4 = ch.mfe_ge_4r || {};
      const pc = mm.paired_comparison || {};
      html += '<div class="grid grid-2">' +
        '<div class="card"><h3>MAE vs Net R (SL Tightness Check)</h3><div id="mae-scatter" class="chart"></div><div class="subnote">SL exits hitting &gt;=2R post-exit: <strong>' + fint(ch.sl_then_mfe_ge_2r) + ' / ' + fint(ch.sl_count) + '</strong> (' + fx(ch.sl_then_mfe_ge_2r_pct, 1) + '%)</div></div>' +
        '<div class="card"><h3>MFE (in-trade R) vs Net R (Exit Efficiency)</h3><div id="mfe-scatter" class="chart"></div><div class="subnote">MFE&gt;=3R cut by BE_TRAIL: <strong class="warn">' + fint(m3.cut_by_be_trail) + '/' + fint(m3.count) + '</strong> · MAX_HOLD: ' + fint(m3.cut_by_max_hold) + ' · MFE&gt;=4R BE_TRAIL: ' + fint(m4.cut_by_be_trail) + '/' + fint(m4.count) + (pc.status === 'OK' ? ' · paired BE_TRAIL−FIXED: <strong class="' + signCls(pc.delta_active_minus_fixed_r) + '">' + fx(pc.delta_active_minus_fixed_r, 4) + 'R</strong>' : '') + '</div></div>' +
        '</div>';
    } else {
      html += '<div class="grid grid-2">' +
        '<div class="card"><h3>MAE vs PnL / MFE vs PnL Scatter</h3>' + nd(mm.reason) +
        '<div class="inline-chips">' +
        '<span class="chip2">report corr(Profits,MFE): ' + (isNum(rc.profits_mfe) ? fx(rc.profits_mfe, 2) : 'NO DATA') + '</span>' +
        '<span class="chip2">report corr(Profits,MAE): ' + (isNum(rc.profits_mae) ? fx(rc.profits_mae, 2) : 'NO DATA') + '</span>' +
        '<span class="chip2">report corr(MFE,MAE): ' + (isNum(rc.mfe_mae) ? fx(rc.mfe_mae, 2) : 'NO DATA') + '</span>' +
        '</div></div>' +
        '<div class="card"><h3>MFE Runner Chokehold</h3>' + nd('no trade-level MFE rows') + '</div></div>';
    }
    html += '<div class="grid grid-2">' +
      '<div class="card"><h3>3D Regime–Edge Explorer (Plotly scatter3d)</h3>' + (s.regime_edge_3d.status === 'OK' ? '<div id="regime3d" class="chart tall"></div><div class="subnote">' + esc(s.regime_edge_3d.caveat) + '<br>Source: ' + esc(s.regime_edge_3d.source) + '</div>' : nd(s.regime_edge_3d.reason)) + '</div>' +
      '<div class="card"><h3>Exit Breakdown (TP / SL / BE_TRAIL / MAX_HOLD)</h3>' + (ax.status === 'OK' ? '<div id="ax-exit-bar" class="chart short"></div>' + anatomyExitTable(ax.buckets) : (s.exit_efficiency.status === 'OK' ? '<div id="exit-bar" class="chart short"></div>' + exitTable(s.exit_efficiency.buckets) : nd(s.exit_efficiency.reason))) + '</div>' +
      '</div>';
    html += '<div class="grid grid-2">' +
      '<div class="card"><h3>Session UTC Breakdown</h3>' + (sess.status === 'OK' ? '<div id="sess-bar" class="chart short"></div>' + sessionTable(sess.rows) : nd(sess.reason)) + '</div>' +
      '<div class="card"><h3>Rolling Expectancy (20-trade, ±2σ decay monitor)</h3>' + (roll.status === 'OK' ? '<div id="roll-exp" class="chart short"></div>' + decayHtml(roll.decay_baseline) : nd(roll.reason) + decayHtml(roll.decay_baseline)) + '</div>' +
      '</div>';
    html += '<div class="grid grid-2">' +
      '<div class="card"><h3>Multi-Sleeve Arbitration Audit</h3>' + (s.arbitration.status === 'OK' ? arbitrationTable(s.arbitration) : nd(s.arbitration.reason)) + '</div>' +
      '<div class="card"><h3>Regime Performance — mean R per regime state</h3>' + (s.regime_bars.status === 'OK' ? '<div id="regime-bars" class="chart"></div><div class="subnote">Source: ' + esc(s.regime_bars.source) + '</div>' : nd(s.regime_bars.reason)) + '</div>' +
      '</div>';
    panel.innerHTML = html;
    if(mm.status === 'OK'){ drawMaeMfe('mae-scatter', mm.points, 'mae', 'MAE (R)'); drawMaeMfe('mfe-scatter', mm.points, 'mfe', 'MFE in-trade (R)'); }
    if(s.regime_edge_3d.status === 'OK') drawRegime3d('regime3d', s.regime_edge_3d);
    if(ax.status === 'OK') drawAnatomyExitBar('ax-exit-bar', ax.buckets);
    else if(s.exit_efficiency.status === 'OK') drawExitBar('exit-bar', s.exit_efficiency.buckets);
    if(sess.status === 'OK') drawSessionBar('sess-bar', sess.rows);
    if(roll.status === 'OK') drawRollingExp('roll-exp', roll);
    if(s.regime_bars.status === 'OK') drawRegimeBars('regime-bars', s.regime_bars.stats);
  }
  function anatomyExitTable(buckets){
    let html = '<div class="table-wrap" style="max-height:170px;margin-top:6px"><table><thead><tr><th class="l">Exit</th><th>n</th><th>%</th><th>Sum 1x R</th><th>Mean 1x R</th><th>Avg Hold</th><th>Avg MFE_h</th></tr></thead><tbody>';
    buckets.forEach((b) => { html += '<tr><td class="l">' + esc(b.reason) + '</td><td>' + fint(b.n_positions) + '</td><td>' + fx(b.pct_of_trades, 1) + '%</td><td class="' + signCls(b.net_1x_r_sum) + '">' + fx(b.net_1x_r_sum, 2) + '</td><td class="' + signCls(b.net_1x_r_mean) + '">' + fx(b.net_1x_r_mean, 4) + '</td><td>' + fx(b.avg_hold_bars, 1) + '</td><td>' + fx(b.avg_mfe_horizon_r, 2) + 'R</td></tr>'; });
    return html + '</tbody></table></div>';
  }
  function sessionTable(rows){
    let html = '<div class="table-wrap" style="max-height:140px;margin-top:6px"><table><thead><tr><th class="l">Session UTC</th><th>n</th><th>Gross R</th><th>Net 1x R</th><th>WR %</th></tr></thead><tbody>';
    rows.forEach((r) => { html += '<tr><td class="l">' + esc(r.session) + '</td><td>' + fint(r.n) + '</td><td class="' + signCls(r.mean_gross_r) + '">' + fx(r.mean_gross_r, 4) + '</td><td class="' + signCls(r.mean_net_1x_r) + '">' + fx(r.mean_net_1x_r, 4) + '</td><td>' + fx(r.win_rate_pct, 1) + '%</td></tr>'; });
    return html + '</tbody></table></div>';
  }
  function drawMaeMfe(elId, pts, key, xTitle){
    const cmap = {TP: COLORS.pos, SL: COLORS.neg, BE_TRAIL: COLORS.warn, MAX_HOLD: COLORS.bench};
    const groups = {};
    pts.forEach((p) => { (groups[p.exit] = groups[p.exit] || []).push(p); });
    const traces = Object.keys(groups).map((g) => ({
      name: g, type: 'scatter', mode: 'markers',
      x: groups[g].map((p) => p[key]), y: groups[g].map((p) => p.net_r),
      marker: {size: 5, opacity: 0.78, color: cmap[g] || COLORS.muted},
      hovertemplate: g + '<br>' + xTitle + '=%{x:.2f}R<br>Net R=%{y:.2f}R<extra></extra>'
    }));
    draw(elId, traces, {height: 310, showlegend: true, legend: {orientation:'h', y:1.12, font:{size:9, color:'#8B949E'}}, margin:{l:56,r:18,t:34,b:44}, xaxis: Object.assign({title:xTitle}, AX), yaxis: Object.assign({title:'Net 1x R'}, AX)}, {});
  }
  function drawAnatomyExitBar(elId, buckets){
    draw(elId, [{
      type: 'bar', x: buckets.map((b) => b.reason), y: buckets.map((b) => b.net_1x_r_sum),
      marker: {color: buckets.map((b) => b.net_1x_r_sum >= 0 ? COLORS.pos : COLORS.neg)},
      text: buckets.map((b) => 'n=' + b.n_positions), textposition: 'outside', textfont: {size: 9, color: '#8B949E'},
      hovertemplate: '%{x}<br>Sum Net 1x R=%{y:.2f}<extra></extra>'
    }], {height: 250, yaxis: Object.assign({title:'Sum Net 1x R'}, AX), xaxis: Object.assign({}, AX)}, {});
  }
  function drawSessionBar(elId, rows){
    draw(elId, [{
      type: 'bar', x: rows.map((r) => r.session), y: rows.map((r) => r.mean_net_1x_r),
      marker: {color: rows.map((r) => r.mean_net_1x_r >= 0 ? COLORS.pos : COLORS.neg)},
      text: rows.map((r) => 'n=' + r.n), textposition: 'outside', textfont: {size: 9, color: '#8B949E'},
      hovertemplate: '%{x}<br>Mean Net 1x R=%{y:.4f}<extra></extra>'
    }], {height: 220, yaxis: Object.assign({title:'Mean Net 1x R'}, AX), xaxis: Object.assign({}, AX)}, {});
  }
  function drawRollingExp(elId, roll){
    const n = roll.x.length;
    draw(elId, [
      {name:'Roll 20R', type:'scatter', mode:'lines', x:roll.x, y:roll.y, line:{color:COLORS.bench, width:1.6}},
      {name:'Mean', type:'scatter', mode:'lines', x:[roll.x[0], roll.x[n-1]], y:[roll.mu, roll.mu], line:{color:COLORS.text, width:1, dash:'dash'}},
      {name:'+2σ/√n', type:'scatter', mode:'lines', x:[roll.x[0], roll.x[n-1]], y:[roll.band_hi, roll.band_hi], line:{color:COLORS.pos, width:1, dash:'dot'}},
      {name:'−2σ/√n', type:'scatter', mode:'lines', x:[roll.x[0], roll.x[n-1]], y:[roll.band_lo, roll.band_lo], line:{color:COLORS.neg, width:1, dash:'dot'}}
    ], {height: 250, showlegend: true, legend:{orientation:'h', y:1.15, font:{size:9, color:'#8B949E'}}, margin:{l:56,r:18,t:34,b:40}, xaxis: Object.assign({}, AX), yaxis: Object.assign({title:'Rolling mean R'}, AX)}, {});
  }
  function exitTable(buckets){
    let html = '<div class="table-wrap" style="max-height:170px;margin-top:6px"><table><thead><tr><th class="l">Exit reason</th><th>Positions</th><th>Net USD</th><th>Avg USD</th></tr></thead><tbody>';
    buckets.forEach((b) => { html += '<tr><td class="l">' + esc(b.reason) + '</td><td>' + fint(b.n_positions) + '</td><td class="' + signCls(b.net_usd) + '">' + fx(b.net_usd, 2) + '</td><td class="' + signCls(b.avg_net_usd) + '">' + fx(b.avg_net_usd, 2) + '</td></tr>'; });
    html += '</tbody></table></div>';
    return html;
  }
  function arbitrationTable(a){
    let html = '<div class="table-wrap" style="max-height:260px"><table><thead><tr><th class="l">Arbitration counter</th><th>Count</th></tr></thead><tbody>';
    a.rows.forEach((r) => { html += '<tr><td class="l">' + esc(r.label) + '</td><td>' + esc(r.value) + '</td></tr>'; });
    html += '</tbody></table></div><div class="subnote">Source: ' + esc(a.source) + '</div>';
    return html;
  }
  function decayHtml(b){
    if(!b) return '<div class="subnote">Decay baseline: <strong>NO DATA</strong></div>';
    const mu = b.mu_bt, sd = b.sigma_bt;
    const lo = isNum(mu) && isNum(sd) ? mu - 2 * sd : null;
    const hi = isNum(mu) && isNum(sd) ? mu + 2 * sd : null;
    return '<div class="inline-chips"><span class="chip2">mu_bt ' + fx(mu, 4) + '</span><span class="chip2">sigma_bt ' + fx(sd, 4) + '</span>' +
      '<span class="chip2 warn">mu − 2σ ' + fx(lo, 4) + '</span><span class="chip2 warn">mu + 2σ ' + fx(hi, 4) + '</span></div>' +
      '<div class="subnote">Static baseline only (thresholds derived from mu/sigma). Source: ' + esc(b.source) + '</div>';
  }
  function drawRegime3d(elId, d){
    if(d.mode === 'trade_level'){
      const zs = d.points.map((p) => p.z);
      const cmap = {TP: COLORS.pos, SL: COLORS.neg, BE_TRAIL: COLORS.warn, MAX_HOLD: COLORS.bench};
      draw(elId, [{
        type: 'scatter3d', mode: 'markers',
        x: d.points.map((p) => p.x), y: d.points.map((p) => p.y), z: zs,
        text: d.points.map((p) => p.label),
        marker: {size: 3.5, opacity: 0.8, color: d.points.map((p) => cmap[p.exit] || COLORS.muted)},
        hovertemplate: '%{text}<br>Net R=%{z:.2f}<extra></extra>'
      }], {
        height: 420,
        scene: {
          xaxis: Object.assign({title: d.x_label}, AX),
          yaxis: Object.assign({title: d.y_label}, AX),
          zaxis: Object.assign({title: d.z_label}, AX),
          bgcolor: COLORS.surface
        }
      }, {});
      return;
    }
    const zs = d.points.map((p) => p.z);
    const valid = zs.filter(isNum);
    const zmax = valid.length ? Math.max.apply(null, valid.map((v) => Math.abs(v))) : 0.2;
    draw(elId, [{
      type: 'scatter3d', mode: 'markers+text',
      x: d.points.map((p) => p.x), y: d.points.map((p) => p.y), z: d.points.map((p) => p.z),
      text: d.points.map((p) => p.label + ' · n=' + p.n),
      textposition: 'top center', textfont: {size: 9, color: '#8B949E'},
      marker: {size: 7, color: zs, colorscale: [[0,'#EF4444'],[0.5,'#8B949E'],[1,'#10B981']], cmin: -zmax, cmax: zmax, line: {color: '#1F2633', width: 1}},
      hovertemplate: '%{text}<br>mean R=%{z:.4f}<extra></extra>'
    }], {
      height: 420,
      scene: {
        xaxis: Object.assign({tickvals: d.x_ticks, ticktext: d.x_labels, title: 'Regime family'}, AX),
        yaxis: Object.assign({tickvals: d.y_ticks, ticktext: d.y_labels, title: 'Regime state'}, AX),
        zaxis: Object.assign({title: d.z_label}, AX),
        bgcolor: COLORS.surface
      }
    }, {});
  }
  function drawExitBar(elId, buckets){
    draw(elId, [{
      type: 'bar', x: buckets.map((b) => b.reason), y: buckets.map((b) => b.net_usd),
      marker: {color: buckets.map((b) => b.net_usd >= 0 ? COLORS.pos : COLORS.neg)},
      text: buckets.map((b) => 'n=' + b.n_positions), textposition: 'outside', textfont: {size: 9, color: '#8B949E'},
      hovertemplate: '%{x}<br>net USD=%{y:.2f}<extra></extra>'
    }], {height: 280, yaxis: Object.assign({title: 'net USD'}, AX), xaxis: Object.assign({title: 'exit reason'}, AX)}, {});
  }
  function drawRegimeBars(elId, stats){
    const traces = []; const colors = {vol: COLORS.bench, trend: COLORS.pos, rate: COLORS.warn};
    ['vol','trend','rate'].forEach((fam) => {
      const obj = stats[fam] || {};
      const states = Object.keys(obj);
      traces.push({
        type: 'bar', name: fam, x: states.map((s) => fam + ':' + s), y: states.map((s) => obj[s].mean_r),
        marker: {color: colors[fam]}, text: states.map((s) => 'n=' + obj[s].n), textposition: 'outside', textfont: {size: 9, color: '#8B949E'},
        hovertemplate: fam + ' %{x}<br>mean R=%{y:.4f}<extra></extra>'
      });
    });
    draw(elId, traces, {height: 340, showlegend: true, legend: {orientation: 'h', y: 1.12, font: {size: 9, color: '#8B949E'}}, margin: {l: 60, r: 20, t: 44, b: 70}, barmode: 'group',
      yaxis: Object.assign({title: 'mean R'}, AX), xaxis: Object.assign({tickangle: -18}, AX)}, {});
  }

  /* ---------------- BACKTEST ---------------- */
  function renderBacktest(){
    const panel = $('#panel-backtest');
    const inst = P.instruments[state.instrument];
    const bt = inst.backtest;
    const h = bt.honesty;
    const bannerCls = h.triggered_count > 0 ? '' : (h.evaluated_count < h.flags.length ? 'warn' : 'ok');
    let html = '<div class="banner ' + bannerCls + '"><strong>HONESTY &amp; RED-FLAG BANNER — ' + h.triggered_count + ' triggered / ' + h.evaluated_count + ' evaluated of ' + h.flags.length + '</strong><br>' + esc(h.note) +
      '<div style="margin-top:6px">' + h.flags.map((f) => '<span class="flag ' + (f.triggered === true ? 'triggered' : (f.triggered === false ? 'clear' : 'unverified')) + '" title="' + esc(f.source + ' :: ' + f.note) + '">' +
        (f.triggered === true ? '⛔ ' : (f.triggered === false ? '✓ ' : '? ')) + esc(f.label) + ' = ' + esc(f.value == null ? 'NO DATA' : f.value) + '</span>').join('') + '</div></div>';
    const rs = bt.report_summary;
    if(rs){
      html += '<div class="kpi-strip">' +
        kpi('Net Profit (USD)', fx(rs.total_net_profit, 2), 'report sum', signCls(rs.total_net_profit)) +
        kpi('Profit Factor', fx(rs.profit_factor, 2), rs.history_quality ? 'quality ' + rs.history_quality : '') +
        kpi('Trades (MT5 report)', fint(rs.total_trades_reported), 'closing deals') +
        kpi('Max Equity DD %', fx(rs.equity_dd_max_pct, 2), rs.equity_dd_max_raw || '') +
        kpi('Expected Payoff', fx(rs.expected_payoff, 2), 'USD / trade') +
        kpi('Period', esc(rs.period || '—'), rs.symbol || '') +
        '</div>';
    } else {
      html += '<div class="card"><h3>Primary MT5 report</h3>' + nd(bt.report_status.reason) + '</div>';
    }
    html += '<div class="grid grid-2">' +
      '<div class="card"><h3>Era Split &amp; Selection Bias</h3>' + eraHtml(bt.era_split, bt.drop) + selectionHtml(bt.selection_bias, bt.long_horizon) + '</div>' +
      '<div class="card"><h3>Parameter Plateau Surface (3D, DEV 2020–2023)</h3>' + (bt.plateau_surface.status === 'OK' ? '<div id="plateau3d" class="chart"></div><div class="inline-chips"><span class="chip2">positive cells: ' + fx((bt.plateau_surface.positive_cell_frac||0)*100, 1) + '%</span><span class="chip2">plateau_score: ' + (isNum(bt.plateau_surface.plateau_score) ? fx(bt.plateau_surface.plateau_score, 4) : 'NO DATA') + '</span></div><div class="subnote">Source: ' + esc(bt.plateau_surface.source) + '</div>' : nd('NO PLATEAU GRID DATA — ' + (bt.plateau_surface.reason || '')) +
      '<div class="inline-chips"><span class="chip2">plateau_score: ' + (isNum(bt.plateau_surface.plateau_score) ? fx(bt.plateau_surface.plateau_score, 4) : 'NO DATA') + '</span>' +
      '<span class="chip2">strict_plateau_passed: ' + esc(bt.plateau_surface.strict_plateau_passed == null ? 'NO DATA' : bt.plateau_surface.strict_plateau_passed) + '</span></div>') + '</div>' +
      '</div>';
    const eq13 = bt.equity_1x_3x_r || { status: 'NO_DATA' };
    html += '<div class="card"><h3>Equity Net 1x vs 3x + Era Separators (PRE_2020 / DEV / RECENCY)</h3>' +
      (eq13.status === 'OK' ? '<div id="bt-eq13" class="chart"></div><div class="subnote">Spec: <code>' + esc(eq13.spec_label) + '</code> · Source: ' + esc(eq13.source) + ' (cumulative R, zero lookahead)</div>' : (bt.equity_path.status === 'OK' ? '<div id="bt-equity" class="chart"></div><div class="subnote">Source: ' + esc(bt.equity_path.source) + ' · ' + esc(bt.equity_path.note || '') + '</div>' : nd(bt.equity_path.reason))) + '</div>';
    const wfr = bt.cost_waterfall_r || { status: 'NO_DATA' };
    html += '<div class="grid grid-2">' +
      '<div class="card"><h3>Gross → Net Cost Waterfall' + (wfr.status === 'OK' ? ' (R, yearly)' : '') + '</h3>' + (wfr.status === 'OK' ? '<div id="bt-wfr" class="chart"></div><div class="subnote">' + esc(wfr.cost_model) + ' · Gross ' + fx(wfr.gross_sum_r, 2) + 'R · 1x Cost ' + fx(wfr.cost_1x_sum_r, 2) + 'R · Swap ' + fx(wfr.swap_sum_r, 2) + 'R · Net 1x ' + fx(wfr.net_1x_sum_r, 2) + 'R · Net 3x ' + fx(wfr.net_3x_sum_r, 2) + 'R</div>' : (bt.cost_waterfall.status === 'OK' ? '<div id="bt-wf" class="chart"></div>' + waterfallHtml(bt.cost_waterfall) : nd(bt.cost_waterfall.reason))) + '</div>' +
      '<div class="card"><h3>Circular Block-Bootstrap Monte Carlo (fan + max DD histogram)</h3>' + (bt.mc_bootstrap.status === 'OK' ?
        '<div id="mc-fan" class="chart short"></div><div id="mc-dd" class="chart short"></div>' + mcHtml(bt.mc_bootstrap) : nd(bt.mc_bootstrap.reason)) + '</div>' +
      '</div>';
    html += '<div class="card"><h3>Monthly Returns Heatmap</h3>' + (bt.monthly_returns.status === 'OK' ? '<div id="monthly" class="chart"></div>' : nd(bt.monthly_returns.reason)) + '</div>';
    html += '<div class="card"><h3>Trade Ledger</h3>' + ledgerHeaderHtml(bt.trade_ledger) + (bt.trade_ledger.status === 'OK' ? '<div id="ledger-filters" class="seg" style="margin:8px 0"></div><div class="table-wrap"><table><thead id="ledger-head"></thead><tbody id="ledger-body"></tbody></table></div><div class="subnote" id="ledger-count"></div>' : nd(bt.trade_ledger.reason)) + '</div>';
    html += '<div class="card"><h3>Provenance (read-only sources)</h3><div class="prov">' + inst.provenance.map((p) => '<code>' + esc(p.file) + '</code> — ' + esc(p.role)).join('<br>') + '</div></div>';
    panel.innerHTML = html;
    if(bt.plateau_surface.status === 'OK') drawPlateauSurface('plateau3d', bt.plateau_surface);
    if(eq13.status === 'OK') drawEquity13('bt-eq13', eq13);
    else if(bt.equity_path.status === 'OK') drawEquity('bt-equity', bt.equity_path);
    if(wfr.status === 'OK') drawYearlyCostR('bt-wfr', wfr);
    else if(bt.cost_waterfall.status === 'OK') drawWaterfall('bt-wf', bt.cost_waterfall);
    if(bt.mc_bootstrap.status === 'OK'){ drawMcFan('mc-fan', bt.mc_bootstrap); drawDdHist('mc-dd', bt.mc_bootstrap); }
    if(bt.monthly_returns.status === 'OK') drawMonthly('monthly', bt.monthly_returns);
    if(bt.trade_ledger.status === 'OK') initLedger(bt.trade_ledger);
  }
  function eraHtml(era, drop){
    if(era.status !== 'OK') return nd(era.reason);
    let html = '<div class="table-wrap" style="max-height:200px"><table><thead><tr><th class="l">Era</th><th>n</th><th>mean R</th><th class="l">Metric</th></tr></thead><tbody>';
    era.rows.forEach((r) => { html += '<tr><td class="l">' + esc(r.era) + '</td><td>' + fint(r.n) + '</td><td class="' + signCls(r.mean_r) + '">' + fx(r.mean_r, 4) + '</td><td class="l">' + esc(r.metric) + '</td></tr>'; });
    html += '</tbody></table></div><div class="subnote">Source: ' + esc(era.source) + '</div>';
    html += '<div class="subnote">IS→OOS drop: <strong class="' + signCls(drop.pct_change) + '">' + (isNum(drop.pct_change) ? fx(drop.pct_change, 1) + '%' : 'NO DATA') + '</strong> (' + esc(drop.label) + ')<br>IS ' + fx(drop.is_value, 4) + ' → OOS ' + fx(drop.oos_value, 4) + ' · source: ' + esc(drop.source) + '</div>';
    return html;
  }
  function selectionHtml(sb, lh){
    const g = sb.falsifier_gate || {};
    const cs = sb.cost_sensitivity || {};
    const pts = cs.points || [];
    let html = '<div class="subnote"><strong>Falsifier gate:</strong> net_mean_r ' + fx(g.net_mean_r, 4) + ' · annual_pos_frac ' + fx(g.annual_pos_frac, 2) +
      ' · uplift CI95 [' + fx(g.uplift_ci95_low, 4) + ', ' + fx(g.uplift_ci95_high, 4) + '] · verdict <strong>' + esc(g.verdict || 'NO DATA') + '</strong></div>';
    html += '<div class="inline-chips">' + pts.map((p) => '<span class="chip2 ' + signCls(p.r) + '">' + esc(p.name) + ': ' + fx(p.r, 4) + ' R</span>').join('') +
      '<span class="chip2">Deflated Sharpe: N/A</span><span class="chip2">PBO: N/A</span></div>' +
      '<div class="subnote">' + esc(sb.note) + ' · ' + esc(sb.source) + '</div>';
    if(lh && lh.status === 'OK'){
      html += '<div class="subnote"><strong>Long-horizon baseline (' + esc(lh.start_year) + '–' + esc(lh.end_year) + ', n=' + fint(lh.wf_det_n) + '):</strong> wf_det 1x ' + fx(lh.wf_det_1x, 4) + ' · 3x ' + fx(lh.wf_det_3x, 4) +
        ' · net ' + fx(lh.wf_det_net_pct, 2) + '% · DD ' + fx(lh.wf_det_dd_pct, 2) + '% · verdict <strong class="' + verdictClass(lh.wf_det_verdict) + '">' + esc(lh.wf_det_verdict) + '</strong> (independent of the profile verdict above)</div>';
    } else {
      html += '<div class="subnote">Long-horizon baseline: <strong class="warn">NO DATA</strong> — ' + esc((lh && lh.reason) || 'absent') + '</div>';
    }
    return html;
  }
  function waterfallHtml(wf){
    return '<div class="subnote">Gross profit ' + fx(wf.gross_profit, 2) + ' · gross loss ' + fx(wf.gross_loss, 2) + ' · commission ' + fx(wf.commission, 2) + ' · swap ' + fx(wf.swap, 2) +
      ' → net ' + fx(wf.net, 2) + ' (report summary net ' + fx(wf.summary_net, 2) + ') · parity <strong class="' + (wf.parity_ok ? 'pos' : 'neg') + '">' + (wf.parity_ok ? 'OK' : 'MISMATCH') + '</strong><br>' +
      'Yearly costs: ' + (wf.yearly_costs || []).map((y) => esc(y.year) + ' swap ' + fx(y.swap, 2) + ' / comm ' + fx(y.commission, 2)).join(' · ') + '<br>' + esc(wf.note || '') + '</div>';
  }
  function mcHtml(mc){
    return '<div class="subnote">Method: ' + esc(mc.method) + ' · paths ' + esc(mc.params.paths) + ' · block ' + esc(mc.params.block) + ' · seed ' + esc(mc.params.seed) + ' · trades ' + esc(mc.params.n_trades) +
      '<br>Final P5 ' + fx(mc.final_p5, 1) + ' · median ' + fx(mc.final_p50, 1) + ' · P95 ' + fx(mc.final_p95, 1) + ' · original ' + fx(mc.final_original, 1) + ' (start 100) · prob. final below start ' + fx(mc.prob_final_below_start_pct, 1) + '%' +
      '<br>Max DD: median ' + fx(mc.dd.median_pct, 2) + '% · P95 ' + fx(mc.dd.p95_pct, 2) + '% · worst ' + fx(mc.dd.worst_pct, 2) + '% · original ' + fx(mc.dd.original_pct, 2) + '% · paths >= ' + fx(mc.dd.threshold_pct, 1) + '% threshold: ' + fx(mc.dd.p_paths_above_threshold, 1) + '%</div>';
  }
  function ledgerHeaderHtml(led){
    if(led.status !== 'OK') return '';
    return '<div class="subnote">positions parsed: ' + fint(led.positions) + ' · closing deals (MT5 Total Trades reported ' + fint(led.trades_reported) + ') · out deals ' + fint(led.out_deals) +
      ' · trades parity <strong class="' + (led.trades_parity ? 'pos' : 'neg') + '">' + (led.trades_parity ? 'OK' : 'MISMATCH') + '</strong><br>Not persisted in report: ' + esc((led.not_persisted || []).join(', ')) + '. ' + esc(led.note || '') + '</div>';
  }
  function fmtCell(col, v){
    if(v == null) return '—';
    if(typeof v === 'number'){
      if(col === 'hold_min') return fx(v, 1);
      if(col === 'hold_bars') return fx(v, 1);
      if(col === 'lots') return fx(v, 2);
      if(col === 'net_pct') return fx(v, 2) + '%';
      if(col === 'entry_px' || col === 'exit_px') return String(Math.round(v * 100000) / 100000);
      if(col.indexOf('_usd') >= 0) return fx(v, 2);
      return String(v);
    }
    return esc(v);
  }
  function initLedger(led){
    const filters = [['ALL','All'],['WINNERS','Winners'],['LOSERS','Losers'],['LONG','Long'],['SHORT','Short']];
    $('#ledger-filters').innerHTML = filters.map((f) => '<button data-f="' + f[0] + '" class="' + (ledgerFilter === f[0] ? 'active' : '') + '">' + f[1] + '</button>').join('');
    $('#ledger-head').innerHTML = '<tr>' + led.columns.map((c) => '<th class="l">' + esc(c) + '</th>').join('') + '</tr>';
    $('#ledger-filters').querySelectorAll('button').forEach((b) => b.addEventListener('click', () => { ledgerFilter = b.dataset.f; initLedger(led); }));
    const sideIdx = led.columns.indexOf('side');
    const netIdx = led.columns.indexOf('net_usd');
    const rows = led.rows.filter((r) => {
      if(ledgerFilter === 'ALL') return true;
      if(ledgerFilter === 'WINNERS') return isNum(r[netIdx]) && r[netIdx] > 0;
      if(ledgerFilter === 'LOSERS') return isNum(r[netIdx]) && r[netIdx] < 0;
      if(ledgerFilter === 'LONG') return r[sideIdx] === 'LONG';
      if(ledgerFilter === 'SHORT') return r[sideIdx] === 'SHORT';
      return true;
    });
    const body = rows.map((r) => '<tr>' + r.map((v, i) => {
      const col = led.columns[i];
      let cls = col === 'side' ? 'l' : '';
      if(col === 'net_usd' || col === 'net_pct' || col === 'gross_usd') cls += ' ' + signCls(v);
      return '<td class="' + cls + '">' + fmtCell(col, v) + '</td>';
    }).join('') + '</tr>').join('');
    $('#ledger-body').innerHTML = body || '<tr><td colspan="' + led.columns.length + '" class="l muted">no rows for filter</td></tr>';
    $('#ledger-count').textContent = 'Rows shown: ' + rows.length + ' / ' + led.rows.length + ' (' + ledgerFilter + '). Source: ' + (led.source || '') + ' (read-only, embedded rows)';
  }

  /* ---------------- shared charts ---------------- */
  function drawEquity(elId, eq){
    const pts = eq.points || [];
    if(!pts.length){ document.getElementById(elId).innerHTML = nd('empty balance series'); return; }
    const x = pts.map((p) => p[0]);
    const y = pts.map((p) => p[1]);
    let peak = -Infinity;
    const dd = y.map((v) => { if(v > peak) peak = v; return peak > 0 ? (v - peak) / peak * 100 : 0; });
    const shapes = [];
    ['2020-01-01','2024-01-01'].forEach((d) => {
      if(x[0] <= d && d <= x[x.length - 1]){
        shapes.push({type:'line', xref:'x', x0:d, x1:d, yref:'paper', y0:0, y1:1, line:{color:'#8B949E', width:1, dash:'dot'}});
      }
    });
    draw(elId, [
      {name:'Balance (realized)', type:'scatter', mode:'lines', x:x, y:y, line:{color:COLORS.bench, width:1.6}, hovertemplate:'%{x}<br>balance %{y:.2f}<extra></extra>'},
      {name:'Underwater %', type:'scatter', mode:'lines', x:x, y:dd, fill:'tozeroy', yaxis:'y2', line:{color:COLORS.neg, width:1}, fillcolor:'rgba(239,68,68,0.14)', hovertemplate:'%{x}<br>DD %{y:.2f}%<extra></extra>'}
    ], {
      height: 360, showlegend: true, legend: {orientation:'h', y:1.1, font:{size:9, color:'#8B949E'}},
      margin: {l:64, r:24, t:34, b:40}, shapes: shapes,
      yaxis: Object.assign({title:'balance (USD)'}, AX),
      yaxis2: Object.assign({title:'underwater %', overlaying:'y', side:'right', range:[Math.min.apply(null, dd) * 1.15, 0], ticksuffix:'%'}, AX),
      xaxis: Object.assign({title:'date (MT5 broker server time as printed)'}, AX)
    }, {});
  }
  function drawWaterfall(elId, wf){
    const values = [wf.gross_profit, wf.gross_loss, wf.commission, wf.swap, wf.net];
    const measures = ['relative','relative','relative','relative','total'];
    const labels = ['Gross profit','Gross loss','Commission','Swap','Net P&L'];
    draw(elId, [{
      type:'waterfall', orientation:'v', measure:measures, x:labels, y:values,
      decreasing:{marker:{color:COLORS.neg}}, increasing:{marker:{color:COLORS.pos}}, totals:{marker:{color:COLORS.bench}},
      connector:{line:{color:'#1F2633'}}, text:values.map((v) => fx(v, 2)), textposition:'outside', textfont:{size:9, color:'#8B949E'},
      hovertemplate:'%{x}<br>%{y:.2f}<extra></extra>'
    }], {height: 320, yaxis: Object.assign({title:'USD'}, AX), xaxis: Object.assign({}, AX), margin:{l:64,r:20,t:30,b:50}}, {});
  }
  function drawMcFan(elId, mc){
    const x = mc.x;
    draw(elId, [
      {name:'P5', type:'scatter', mode:'lines', x:x, y:mc.p5, line:{color:COLORS.muted, width:1}, hovertemplate:'%{x} trades<br>P5 %{y:.1f}<extra></extra>'},
      {name:'P5–P95 band', type:'scatter', mode:'lines', x:x, y:mc.p95, fill:'tonexty', fillcolor:'rgba(245,158,11,0.10)', line:{color:COLORS.muted, width:1}, hovertemplate:'P95 %{y:.1f}<extra></extra>'},
      {name:'P25', type:'scatter', mode:'lines', x:x, y:mc.p25, line:{color:COLORS.warn, width:1, dash:'dot'}, hovertemplate:'P25 %{y:.1f}<extra></extra>'},
      {name:'P75', type:'scatter', mode:'lines', x:x, y:mc.p75, fill:'tonexty', fillcolor:'rgba(245,158,11,0.16)', line:{color:COLORS.warn, width:1, dash:'dot'}, hovertemplate:'P75 %{y:.1f}<extra></extra>'},
      {name:'Median', type:'scatter', mode:'lines', x:x, y:mc.p50, line:{color:COLORS.bench, width:1.8}, hovertemplate:'Median %{y:.1f}<extra></extra>'},
      {name:'Original', type:'scatter', mode:'lines', x:x, y:mc.original, line:{color:COLORS.text, width:1.8}, hovertemplate:'Original %{y:.1f}<extra></extra>'}
    ], {
      height: 280, showlegend: true, legend:{orientation:'h', y:1.14, font:{size:9, color:'#8B949E'}}, margin:{l:56,r:20,t:36,b:36},
      xaxis: Object.assign({title:'trades (resampled order)'}, AX), yaxis: Object.assign({title:'equity (start 100)'}, AX)
    }, {});
  }
  function drawDdHist(elId, mc){
    const dd = mc.dd;
    const centers = dd.bins.slice(0, -1).map((b, i) => (b + dd.bins[i+1]) / 2);
    draw(elId, [{
      type:'bar', x:centers, y:dd.counts, marker:{color:'rgba(239,68,68,0.75)'},
      hovertemplate:'max DD ~%{x:.2f}%<br>paths %{y}<extra></extra>'
    }], {
      height: 280, margin:{l:56,r:20,t:20,b:40},
      xaxis: Object.assign({title:'max drawdown % (paths)'}, AX), yaxis: Object.assign({title:'paths'}, AX),
      shapes: [{type:'line', xref:'x', x0:dd.threshold_pct, x1:dd.threshold_pct, yref:'paper', y0:0, y1:1, line:{color:COLORS.warn, width:2, dash:'dash'}}]
    }, {});
  }
  function drawPlateauSurface(elId, ps){
    draw(elId, [{
      type:'surface', x:ps.x, y:ps.y, z:ps.z,
      colorscale:[[0,'#EF4444'],[0.5,'#1F2633'],[1,'#10B981']],
      colorbar:{thickness:10, tickfont:{size:9, color:'#8B949E'}}
    }], {
      height: 320, margin:{l:10,r:10,t:10,b:10},
      scene:{
        xaxis:Object.assign({title:ps.x_label}, AX),
        yaxis:Object.assign({title:ps.y_label}, AX),
        zaxis:Object.assign({title:ps.z_label}, AX),
        bgcolor:COLORS.surface
      }
    }, {});
  }
  function drawEquity13(elId, eq){
    const x = eq.dates || [];
    const y1 = eq.cum_1x_r || [];
    const y3 = eq.cum_3x_r || [];
    let peak = 0;
    const dd = y1.map((v) => { if(v > peak) peak = v; return v - peak; });
    const shapes = [];
    ['2020-01-01','2024-01-01'].forEach((d) => {
      if(x.length && x[0] <= d && d <= x[x.length - 1]){
        shapes.push({type:'line', xref:'x', x0:d, x1:d, yref:'paper', y0:0, y1:1, line:{color:'#8B949E', width:1, dash:'dot'}});
      }
    });
    draw(elId, [
      {name:'Net 1x (cum R)', type:'scatter', mode:'lines', x:x, y:y1, line:{color:COLORS.pos, width:1.7}},
      {name:'Net 3x (cum R)', type:'scatter', mode:'lines', x:x, y:y3, line:{color:COLORS.warn, width:1.4, dash:'dash'}},
      {name:'Underwater 1x (R)', type:'scatter', mode:'lines', x:x, y:dd, fill:'tozeroy', yaxis:'y2', line:{color:COLORS.neg, width:1}, fillcolor:'rgba(239,68,68,0.14)'}
    ], {
      height: 360, showlegend: true, legend:{orientation:'h', y:1.1, font:{size:9, color:'#8B949E'}},
      margin:{l:58,r:52,t:34,b:40}, shapes:shapes,
      yaxis:Object.assign({title:'Cumulative R'}, AX),
      yaxis2:Object.assign({title:'Underwater R', overlaying:'y', side:'right'}, AX),
      xaxis:Object.assign({title:'Trade exit date (UTC)'}, AX)
    }, {});
  }
  function drawYearlyCostR(elId, wf){
    const yrs = (wf.yearly || []).map((r) => String(r.year));
    const rows = wf.yearly || [];
    draw(elId, [
      {name:'Gross R', type:'bar', x:yrs, y:rows.map((r) => r.gross_r), marker:{color:COLORS.bench}},
      {name:'Cost 1x R', type:'bar', x:yrs, y:rows.map((r) => r.cost_1x_r), marker:{color:COLORS.warn}},
      {name:'Swap R', type:'bar', x:yrs, y:rows.map((r) => r.swap_r), marker:{color:COLORS.neg}},
      {name:'Net 1x R', type:'scatter', mode:'lines+markers', x:yrs, y:rows.map((r) => r.net_1x_r), line:{color:COLORS.pos, width:2}}
    ], {height: 320, barmode:'relative', showlegend:true, legend:{orientation:'h', y:1.14, font:{size:9, color:'#8B949E'}}, margin:{l:56,r:20,t:36,b:40}, yaxis:Object.assign({title:'R'}, AX), xaxis:Object.assign({}, AX)}, {});
  }
  function drawMonthly(elId, m){
    let zmax = 0;
    m.values.forEach((row) => row.forEach((v) => { if(isNum(v)) zmax = Math.max(zmax, Math.abs(v)); }));
    zmax = zmax || 1;
    draw(elId, [{
      type:'heatmap', x:m.months, y:m.years.map(String), z:m.values, zmin:-zmax, zmax:zmax,
      colorscale: [[0,'#EF4444'],[0.5,'#11141A'],[1,'#10B981']],
      text: m.values.map((row) => row.map((v) => isNum(v) ? v.toFixed(1) : '')), texttemplate:'%{text}', textfont:{size:10, family:'JetBrains Mono'},
      hovertemplate:'%{y} %{x}<br>%{z:.3f}%<extra></extra>'
    }], {height: 320, margin:{l:56,r:20,t:24,b:36}, xaxis: Object.assign({}, AX), yaxis: Object.assign({type:'category'}, AX)}, {});
  }

  initHeader();
  setTab(defaultTab);
})();
</script>
</body>
</html>
"""


def render_html(
    payload: dict[str, Any],
    lab_data: dict[str, Any] | None = None,
) -> str:
    """Return the complete static HTML document with payload and optional lab history embedded."""
    payload_json = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    payload_json = payload_json.replace("</", "<\\/")
    lab_json = (
        json.dumps(
            lab_data, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).replace("</", "<\\/")
        if lab_data is not None
        else "null"
    )
    return (
        HTML_TEMPLATE.replace("__PLOTLY__", PLOTLY_CDN)
        .replace("__LAB_DATA__", lab_json)
        .replace("__PAYLOAD__", payload_json)
    )
