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
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">AETERNA<span>VISUAL DIAGNOSTIC LAB</span></div>
  <nav class="tabs" role="tablist">
    <button class="tab" data-tab="PORTFOLIO">PORTFOLIO</button>
    <button class="tab" data-tab="STRATEGY">STRATEGY</button>
    <button class="tab" data-tab="BACKTEST">BACKTEST</button>
  </nav>
  <select id="instrument-select" aria-label="Instrument selector"></select>
  <div class="chips" id="status-chips"></div>
</header>
<main>
  <section id="panel-portfolio" class="panel"></section>
  <section id="panel-strategy" class="panel"></section>
  <section id="panel-backtest" class="panel"></section>
</main>
<footer id="footer"></footer>
<script src="__PLOTLY__" charset="utf-8"></script>
<script id="payload" type="application/json">__PAYLOAD__</script>
<script>
(function(){
  const P = JSON.parse(document.getElementById('payload').textContent);
  const state = { tab: 'PORTFOLIO', instrument: P.meta.instrument_order[0], mode: 'DEMO' };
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
    chips.push(chip('VERDICT ' + (inst.status.verdict || 'NO_DATA'), verdictClass(inst.status.verdict)));
    chips.push(chip('SWAP ' + inst.status.swap, inst.status.swap === 'VERIFIED' ? 'pass' : 'warn'));
    if(P.meta.phase) chips.push(chip(String(P.meta.phase).toUpperCase(), 'bench'));
    if(P.meta.mode) chips.push(chip(String(P.meta.mode), 'warn'));
    $('#status-chips').innerHTML = chips.join('');
  }
  function initHeader(){
    const sel = $('#instrument-select');
    sel.innerHTML = P.meta.instrument_order.map((k) => '<option value="' + esc(k) + '">' + esc(P.instruments[k].display) + '</option>').join('');
    sel.value = state.instrument;
    sel.addEventListener('change', () => { state.instrument = sel.value; ledgerFilter = 'ALL'; render(); });
    document.querySelectorAll('.tab').forEach((btn) => btn.addEventListener('click', () => setTab(btn.dataset.tab)));
    $('#footer').innerHTML = 'Generated ' + esc(P.meta.generated_utc) + ' by <code>' + esc(P.meta.generator) + '</code> (read-only). ' + esc(P.meta.disclaimer) +
      '<br>Bootstrap/MC: paths=' + esc(P.meta.mc_params.paths) + ' block=' + esc(P.meta.mc_params.block) + ' seed=' + esc(P.meta.mc_params.seed) + '. Static HTML — no network calls except Plotly/Google Fonts CDNs.';
  }
  function setTab(tab){
    state.tab = tab;
    document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
    document.querySelectorAll('.panel').forEach((p) => p.classList.toggle('active', p.id === 'panel-' + tab.toLowerCase()));
    render();
  }
  function render(){
    headerChips();
    if(state.tab === 'PORTFOLIO') renderPortfolio();
    else if(state.tab === 'STRATEGY') renderStrategy();
    else renderBacktest();
  }
  function kpi(label, value, sub, cls){
    return '<div class="kpi"><div class="l">' + esc(label) + '</div><div class="v ' + (cls||'') + '">' + value + '</div>' + (sub ? '<div class="s">' + esc(sub) + '</div>' : '') + '</div>';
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
  setTab('PORTFOLIO');
})();
</script>
</body>
</html>
"""


def render_html(payload: dict[str, Any]) -> str:
    """Return the complete static HTML document with the payload embedded."""
    payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    payload_json = payload_json.replace("</", "<\\/")
    return HTML_TEMPLATE.replace("__PLOTLY__", PLOTLY_CDN).replace("__PAYLOAD__", payload_json)
