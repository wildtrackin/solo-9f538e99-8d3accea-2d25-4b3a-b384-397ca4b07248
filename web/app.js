/* 制备色谱采收台前端：原生 JS + Canvas，无构建依赖。 */
"use strict";

const $ = (id) => document.getElementById(id);
const state = { lastPlan: null, lastSeries: null, chartHover: null };

function toast(msg, isErr = false) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast show" + (isErr ? " err" : "");
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { t.className = "toast"; }, 3600);
}

async function api(path, body) {
  const opt = body === undefined
    ? { method: "GET" }
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const resp = await fetch(path, opt);
  let data = null;
  try { data = await resp.json(); } catch (e) { /* ignore */ }
  if (!resp.ok || (data && data.ok === false)) {
    const msg = (data && data.error) || (`HTTP ${resp.status}`);
    throw new Error(msg);
  }
  return data;
}

function readParams() {
  const P = parseFloat($("PNum").value);
  const Y = parseFloat($("Y").value);
  const uA = parseFloat($("uA").value);
  const uB = parseFloat($("uB").value);
  if (!(P > 0.5 && P < 1)) throw new Error("P 必须在 (0.5,1)");
  if (!(Y > 0)) throw new Error("Y 必须 > 0");
  if (!(uA >= 0 && uA <= 5 && uB >= 0 && uB <= 5)) throw new Error("u_A/u_B 必须在 [0,5]");
  return { P, Y, u: [uA, uB] };
}

function fmt(x, n = 3) {
  if (x === null || x === undefined || Number.isNaN(x)) return "—";
  return Number(x).toFixed(n);
}

/* ---------------- 状态渲染 ---------------- */
function renderState(s) {
  if (!s) return;
  const t = s.tank || {};
  $("tankA").textContent = fmt(t.A, 3);
  $("tankB").textContent = fmt(t.B, 3);
  $("tankP").textContent = t.purity === null || t.purity === undefined ? "空罐" : (t.purity * 100).toFixed(2) + "%";
  $("tankAcc").textContent = t.accepted ?? 0;
  $("tankRej").textContent = t.rejected ?? 0;
  const cs = s.column_summary || {};
  $("colSummary").textContent = `柱 N=${cs.cells ?? "—"} · 柱载 A ${fmt(cs.massA, 4)} · B ${fmt(cs.massB, 4)} · 更新 ${s.updated_at || ""}`;
  const log = (s.log || []).slice().reverse();
  const box = $("logBox");
  if (!log.length) { box.innerHTML = '<div class="muted" style="font-size:12.5px">暂无记录</div>'; return; }
  box.innerHTML = log.map((e) => {
    const tag = e.kind === "collect" ? '<span class="tag collect">采收</span>'
      : e.kind === "reject" ? '<span class="tag reject">拒收</span>'
      : e.kind === "wash" ? '<span class="tag wash">洗柱</span>'
      : e.kind === "clear_tank" ? '<span class="tag clear_tank">清罐</span>'
      : `<span class="tag">${e.kind}</span>`;
    let detail = "";
    if (e.window) detail += `窗 [${fmt(e.window[0], 2)}, ${fmt(e.window[1], 2)}] · A=${fmt(e.A, 4)}`;
    if (e.u) detail += ` · u=(${e.u.map((v) => fmt(v, 2)).join(",")})`;
    if (e.reason) detail += ` · ${e.reason}`;
    if (e.note) detail += ` · ${e.note}`;
    return `<div class="log-entry"><div class="row1"><span class="seq">#${e.seq ?? ""}</span>${tag}<span class="muted">${e.ts || ""}</span></div><div class="detail">${detail}</div></div>`;
  }).join("");
}

async function refreshState() {
  try {
    const s = await api("/api/state");
    renderState(s);
    $("healthDot").classList.remove("bad");
    $("healthText").textContent = "服务正常 · 状态已持久化";
  } catch (e) {
    $("healthDot").classList.add("bad");
    $("healthText").textContent = "服务不可用";
  }
}

/* ---------------- 图表 ---------------- */
const chart = $("chart");
const ctx = chart.getContext("2d");

function resizeCanvas() {
  const dpr = window.devicePixelRatio || 1;
  const w = chart.clientWidth, h = chart.clientHeight;
  chart.width = Math.round(w * dpr);
  chart.height = Math.round(h * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}

function drawChart(series, window_) {
  resizeCanvas();
  const W = chart.clientWidth, H = chart.clientHeight;
  ctx.clearRect(0, 0, W, H);
  const pad = { l: 52, r: 16, t: 16, b: 34 };
  const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;
  const t = series.t, A = series.outA, B = series.outB;
  const Tmax = 2.5;
  let ymax = 0.05;
  for (const v of A) ymax = Math.max(ymax, v);
  for (const v of B) ymax = Math.max(ymax, v);
  ymax *= 1.12;
  const X = (tt) => pad.l + (tt / Tmax) * pw;
  const Y = (vv) => pad.t + ph - (vv / ymax) * ph;

  // 网格与坐标
  ctx.strokeStyle = "rgba(143,166,204,.16)";
  ctx.fillStyle = "#8fa6cc";
  ctx.font = "11px sans-serif";
  ctx.lineWidth = 1;
  for (let i = 0; i <= 5; i++) {
    const tv = (Tmax / 5) * i, x = X(tv);
    ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, pad.t + ph); ctx.stroke();
    ctx.textAlign = "center"; ctx.fillText(tv.toFixed(1), x, H - 12);
  }
  for (let i = 0; i <= 4; i++) {
    const yv = (ymax / 4) * i, y = Y(yv);
    ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(pad.l + pw, y); ctx.stroke();
    ctx.textAlign = "right"; ctx.fillText(yv.toFixed(2), pad.l - 7, y + 4);
  }
  ctx.fillText("t", W - 8, H - 12);
  ctx.save();
  ctx.translate(14, pad.t + ph / 2); ctx.rotate(-Math.PI / 2);
  ctx.textAlign = "center"; ctx.fillText("c(1,t)", 0, 0);
  ctx.restore();

  // 最优窗阴影
  if (window_) {
    const x0 = X(window_.start), x1 = X(window_.end);
    ctx.fillStyle = "rgba(56,189,248,.16)";
    ctx.fillRect(x0, pad.t, x1 - x0, ph);
    ctx.strokeStyle = "rgba(56,189,248,.85)";
    ctx.setLineDash([5, 4]); ctx.lineWidth = 1.4;
    for (const x of [x0, x1]) { ctx.beginPath(); ctx.moveTo(x, pad.t); ctx.lineTo(x, pad.t + ph); ctx.stroke(); }
    ctx.setLineDash([]);
    ctx.fillStyle = "#7dd3fc";
    ctx.textAlign = "center";
    ctx.fillText(`窗 [${window_.start.toFixed(2)}, ${window_.end.toFixed(2)}]`, (x0 + x1) / 2, pad.t + 14);
  }

  // 曲线
  function plot(yArr, color, width) {
    ctx.strokeStyle = color; ctx.lineWidth = width; ctx.beginPath();
    for (let i = 0; i < t.length; i++) {
      const x = X(t[i]), y = Y(yArr[i]);
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.stroke();
  }
  plot(B, "#fb923c", 2);
  plot(A, "#34d399", 2.2);

  state.chartGeom = { pad, pw, ph, W, H, ymax, X, Y, series };
}

chart.addEventListener("mousemove", (ev) => {
  const g = state.chartGeom; const tip = $("chartTip");
  if (!g) return;
  const rect = chart.getBoundingClientRect();
  const mx = ev.clientX - rect.left;
  const tt = ((mx - g.pad.l) / g.pw) * 2.5;
  if (tt < 0 || tt > 2.5) { tip.style.display = "none"; return; }
  const idx = Math.max(0, Math.min(g.series.t.length - 1, Math.round(tt / 0.005)));
  const t = g.series.t[idx];
  tip.innerHTML = `t=${t.toFixed(3)}<br><span style="color:#34d399">c_A=${fmt(g.series.outA[idx], 4)}</span><br><span style="color:#fb923c">c_B=${fmt(g.series.outB[idx], 4)}</span>`;
  tip.style.display = "block";
  let tx = mx + 14; if (tx + 170 > rect.width) tx = mx - 178;
  tip.style.left = tx + "px"; tip.style.top = (ev.clientY - rect.top - 30) + "px";
});
chart.addEventListener("mouseleave", () => { $("chartTip").style.display = "none"; });
window.addEventListener("resize", () => { if (state.lastSeries) drawChart(state.lastSeries, state.lastPlan && state.lastPlan.window); });

/* ---------------- 结果渲染 ---------------- */
function renderPlan(plan, series) {
  state.lastPlan = plan; state.lastSeries = series || (plan.fine_series ? {
    t: plan.fine_series.t, outA: plan.fine_series.outA, outB: plan.fine_series.outB
  } : null);
  const w = plan.window;
  const slot = $("bannerSlot");
  if (plan.accepted) {
    slot.innerHTML = `<div class="banner accept"><span class="big">✓</span><div><b>细格达标且 A=${fmt(plan.A, 4)} ≥ Y=${fmt(plan.Y, 2)}：可采收入罐</b><div class="muted" style="color:inherit;opacity:.85">${plan.reason}</div></div></div>`;
  } else {
    slot.innerHTML = `<div class="banner reject"><span class="big">✕</span><div><b>拒收并保持原态</b><div class="muted" style="color:inherit;opacity:.85">${plan.reason}</div></div></div>`;
  }
  $("kWindow").textContent = w ? `[${fmt(w.start, 2)}, ${fmt(w.end, 2)}]` : "无可行窗";
  $("kLen").textContent = w ? fmt(w.length, 2) : "—";
  $("kA").textContent = fmt(plan.A, 4);
  $("kPurity").textContent = w ? (w.purity * 100).toFixed(2) + "%" : "—";
  $("kBal").textContent = plan.balance_max.toExponential(1);
  $("kTime").textContent = plan.elapsed_ms.toFixed(0) + " ms";
  $("kCoarseA").textContent = plan.coarse.window ? fmt(plan.coarse.window.A, 4) : "—";
  $("kFineA").textContent = plan.fine.window ? fmt(plan.fine.window.A, 4) : "—";

  const rows = [["粗格 N=128", plan.coarse], ["细格 N=256", plan.fine]];
  $("gridTable").querySelector("tbody").innerHTML = rows.map(([name, g]) => {
    const wg = g.window;
    return `<tr><td>${name}</td>
      <td>${wg ? fmt(wg.start, 3) : "—"}</td><td>${wg ? fmt(wg.end, 3) : "—"}</td>
      <td style="color:var(--A)">${wg ? fmt(wg.A, 4) : "—"}</td>
      <td style="color:var(--B)">${wg ? fmt(wg.B, 4) : "—"}</td>
      <td>${wg ? (wg.purity * 100).toFixed(2) + "%" : "—"}</td>
      <td>${g.balance_max.toExponential(1)}</td><td>${g.elapsed_ms.toFixed(0)}</td></tr>`;
  }).join("");

  if (state.lastSeries) drawChart(state.lastSeries, w);
}

/* ---------------- 参考核验弹窗 ---------------- */
$("btnReference").addEventListener("click", async () => {
  $("refModal").classList.add("open");
  $("refBody").innerHTML = '<div class="muted"><span class="spinner"></span> 正在运行四道参考工况（双网格 + 状态流，约数秒）…</div>';
  try {
    const r = await api("/api/reference-checks");
    const fp = r.fresh_plans;
    $("refSummary").textContent = `最简口径 ${fp.passed}/${fp.total} 点在容差内`;
    let html = `<h3 style="font-size:14px;margin:6px 0 10px">A. 逐点双网格直算（容差 A±5e-3，窗端点±0.02）</h3>`;
    html += fp.cases.map((c) => {
      const a = c.actual, e = c.expected, cmp = c.compare;
      const winTxt = e.window ? `期望 [${e.window[0]}, ${e.window[1]}] / 实际 ${a.window ? `[${a.window[0].toFixed(3)}, ${a.window[1].toFixed(3)}]` : "无"}` : "无显式窗";
      return `<div class="case-card ${c.pass ? "pass" : "fail"}">
        <div class="case-head"><span class="case-id">${c.id}</span>
          <span class="badge ${c.pass ? "pass" : "fail"}">${c.pass ? "容差通过" : "需关注"}</span>
          <span class="muted" style="font-size:12px">${c.desc}</span></div>
        <div class="case-grid">
          <div>期望 A=<b>${e.A}</b>（Δ=${cmp.amount.delta === undefined ? "—" : cmp.amount.delta.toFixed(4)}）</div>
          <div>实际 A=<b style="color:var(--A)">${a.A.toFixed(4)}</b></div>
          <div>${winTxt}</div>
          <div>决策：期望 ${e.decision} / 实际 <b>${a.decision}</b> ${cmp.decision_ok ? "✓" : "✗"}</div>
          <div>守恒残差 ${a.balance_max.toExponential(1)} · 耗时 ${a.elapsed_ms.toFixed(0)}ms</div>
        </div></div>`;
    }).join("");
    html += `<h3 style="font-size:14px;margin:18px 0 10px">B. 采收台完整状态流（隔离内存站，不影响当前罐/柱）</h3>`;
    html += r.canonical_flow.steps.map((s, i) => {
      const win = s.window ? `[${s.window[0].toFixed(2)}, ${s.window[1].toFixed(2)}]` : "—";
      return `<div class="flow-step"><span class="n">${i + 1}</span><div><b>${s.step}</b>
        ${s.committed !== undefined && s.committed !== null ? ` · 提交=${s.committed}` : ""}
        ${s.decision ? ` · 决策=${s.decision}` : ""}
        · A=${s.A === null || s.A === undefined ? "—" : Number(s.A).toFixed(4)} · 窗=${win}
        ${s.reason ? `<div class="muted">${s.reason}</div>` : ""}</div></div>`;
    }).join("");
    $("refBody").innerHTML = html;
  } catch (e) {
    $("refBody").innerHTML = `<div class="banner reject"><span class="big">!</span><div>参考核验失败：${e.message}</div></div>`;
  }
});
$("refClose").addEventListener("click", () => $("refModal").classList.remove("open"));
$("refModal").addEventListener("click", (e) => { if (e.target === $("refModal")) $("refModal").classList.remove("open"); });

/* ---------------- 控件联动 ---------------- */
$("P").addEventListener("input", () => { $("PNum").value = $("P").value; $("PVal").textContent = parseFloat($("P").value).toFixed(2); $("YVal").textContent = parseFloat($("Y").value).toFixed(2); });
$("PNum").addEventListener("input", () => { const v = parseFloat($("PNum").value); if (v >= 0.51 && v <= 0.999) $("P").value = v; $("PVal").textContent = isNaN(v) ? "—" : v.toFixed(2); });
$("Y").addEventListener("input", () => { $("YVal").textContent = parseFloat($("Y").value || 0).toFixed(2); });

/* ---------------- 动作 ---------------- */
async function doPlan() {
  const btn = $("btnPlan"); btn.disabled = true; const old = btn.innerHTML;
  btn.innerHTML = '<span class="spinner"></span> 计算中…';
  try {
    const params = readParams();
    const r = await api("/api/plan", params);
    renderPlan(r.plan, r.plan.fine_series);
    toast(r.plan.accepted ? `方案可行：窗 [${r.plan.window.start.toFixed(2)}, ${r.plan.window.end.toFixed(2)}]，A=${r.plan.A.toFixed(4)}` : `方案不达标：${r.plan.reason}`);
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; btn.innerHTML = old; }
}
async function doCommit() {
  let params;
  try { params = readParams(); } catch (e) { toast(e.message, true); return; }
  const btn = $("btnCommit"); btn.disabled = true; const old = btn.innerHTML;
  btn.innerHTML = '<span class="spinner"></span> 提交中…';
  try {
    const r = await api("/api/commit", { ...params, token: `ui-${Date.now()}` });
    if (r.committed) {
      toast(`已入罐：A=${r.collected.A.toFixed(4)}，窗 [${r.collected.window[0].toFixed(2)}, ${r.collected.window[1].toFixed(2)}]`);
      if (r.plan && r.plan.fine_series) renderPlan(r.plan, r.plan.fine_series);
    } else {
      toast(`拒收保原态：${r.entry.reason || "未达标"}`, true);
      if (r.plan) renderPlan(r.plan, r.plan.fine_series);
    }
    await refreshState();
  } catch (e) { toast("提交失败：" + e.message, true); }
  finally { btn.disabled = false; btn.innerHTML = old; }
}
async function doWash() {
  const btn = $("btnWash"); btn.disabled = true;
  try {
    const r = await api("/api/wash", {});
    toast(`洗柱完成（u=0 排废），守恒残差 ${r.round.balance_max.toExponential(1)}`);
    if (r.round.series) {
      const s = r.round.series;
      const series = { t: s.t, outA: s.outA, outB: s.outB };
      state.lastPlan = null; state.lastSeries = series;
      drawChart(series, null);
      $("bannerSlot").innerHTML = `<div class="banner info"><span class="big">🚿</span><div><b>洗柱轮完成：u=0，出口全部排废（不入罐）</b><div class="muted" style="color:inherit;opacity:.85">质量守恒残差 ${r.round.balance_max.toExponential(1)}；出口 A 积分 ${fmt(r.round.outIntA, 4)}、B 积分 ${fmt(r.round.outIntB, 4)}</div></div></div>`;
      $("kWindow").textContent = "洗柱轮"; $("kLen").textContent = "—";
      $("kA").textContent = fmt(r.round.outIntA, 4); $("kPurity").textContent = "排废";
      $("kBal").textContent = r.round.balance_max.toExponential(1);
      $("kTime").textContent = r.round.elapsed_ms.toFixed(0) + " ms";
      $("gridTable").querySelector("tbody").innerHTML = `<tr><td colspan="8" class="muted" style="text-align:center">洗柱轮 N=${r.round.N} · 出口 A 积分 ${fmt(r.round.outIntA, 4)} · B 积分 ${fmt(r.round.outIntB, 4)}（排废）</td></tr>`;
    }
    await refreshState();
  } catch (e) { toast("洗柱失败：" + e.message, true); }
  finally { btn.disabled = false; }
}
async function doClearTank() {
  if (!confirm("清空储罐（柱态保留）？")) return;
  try { const r = await api("/api/clear-tank", {}); toast("储罐已清空，柱态保留"); renderState(r.state); }
  catch (e) { toast(e.message, true); }
}
async function doReset() {
  if (!confirm("复位将清空柱场与储罐，回到题设初态 0。确定？")) return;
  try { const r = await api("/api/reset", {}); toast("已复位：柱与罐均为 0"); renderState(r.state); $("bannerSlot").innerHTML = ""; }
  catch (e) { toast(e.message, true); }
}

$("btnPlan").addEventListener("click", doPlan);
$("btnCommit").addEventListener("click", doCommit);
$("btnWash").addEventListener("click", doWash);
$("btnClearTank").addEventListener("click", doClearTank);
$("btnReset").addEventListener("click", doReset);
$("btnRefresh").addEventListener("click", refreshState);

/* 初始：健康检查 + 状态 + 自动跑一次 R1 口径预览，展示曲线 */
(async function init() {
  await refreshState();
  try {
    const r = await api("/api/plan", { P: 0.92, Y: 0.4, u: [2.5, 0.3] });
    renderPlan(r.plan, r.plan.fine_series);
  } catch (e) { /* 服务可能尚未就绪 */ }
})();
