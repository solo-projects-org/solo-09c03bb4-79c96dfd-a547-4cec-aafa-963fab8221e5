/* 光伏抵扣切换月核对台 —— 原生 JS，无构建依赖 */
"use strict";

const $ = (id) => document.getElementById(id);

let state = null;
let selectedCandidate = null;
let busy = false;

/* ---------------- 工具 ---------------- */

function esc(v) {
  if (v === null || v === undefined) return "";
  return String(v)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

let toastTimer = null;
function toast(msg, type = "info") {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast show " + (type === "error" ? "error" : type === "success" ? "success" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = "toast"; }, 4200);
}

async function api(path, options = {}) {
  const opts = { headers: {}, ...options };
  if (opts.body !== undefined && !(opts.body instanceof FormData)) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const res = await fetch(path, opts);
  let data = null;
  try { data = await res.json(); } catch (_) { /* 非 JSON */ }
  if (!res.ok || (data && data.ok === false)) {
    throw new Error((data && data.error) || `请求失败（HTTP ${res.status}）`);
  }
  return data;
}

function currentAccount() {
  return ($("account-input").value || "demo").trim() || "demo";
}

async function readFileText(file) {
  if (file.text) return await file.text();
  return await new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.onerror = () => reject(new Error("文件读取失败"));
    r.readAsText(file, "utf-8");
  });
}

async function withBusy(btn, fn) {
  if (busy) return;
  busy = true;
  const old = btn ? btn.disabled : false;
  if (btn) btn.disabled = true;
  try {
    await fn();
  } catch (e) {
    toast(e.message || String(e), "error");
  } finally {
    busy = false;
    if (btn) btn.disabled = old;
  }
}

/* ---------------- 数据加载 ---------------- */

async function loadAccounts() {
  try {
    const data = await api("/api/accounts");
    const wrap = $("account-chips");
    wrap.innerHTML = "";
    const acc = currentAccount();
    for (const a of data.accounts) {
      const b = document.createElement("button");
      b.className = "account-chip" + (a.account === acc ? " active" : "");
      b.textContent = `${a.account}（抄表${a.meter_count}/账单${a.active_bill_count}）`;
      b.title = a.result_updated_at ? `结果更新于 ${a.result_updated_at}` : "尚无核对结果";
      b.addEventListener("click", () => {
        $("account-input").value = a.account;
        loadAccounts();
        loadState();
      });
      wrap.appendChild(b);
    }
  } catch (e) { /* 账户列表失败不阻塞 */ }
}

async function loadState() {
  const account = currentAccount();
  try {
    const data = await api(`/api/state?account=${encodeURIComponent(account)}`);
    state = data.state;
    if (!selectedCandidate || !(state.result && state.result.candidate_switches.includes(selectedCandidate))) {
      const r = state.result;
      selectedCandidate = r && r.solutions && r.solutions.length ? r.solutions[0]
        : (r && r.candidate_switches && r.candidate_switches[Math.min(6, r.candidate_switches.length - 1)]) || null;
    }
    renderAll();
  } catch (e) {
    toast("加载状态失败：" + e.message, "error");
  }
}

/* ---------------- 渲染 ---------------- */

function renderAll() {
  renderMeta();
  renderBanner();
  renderCritical();
  renderChips();
  renderWalk();
  renderMatrix();
  renderDetail();
  renderMeters();
  renderBills();
}

function renderMeta() {
  const r = state && state.result;
  const meta = $("result-meta");
  if (!r) { meta.textContent = ""; return; }
  const parts = [];
  if (r.stored_at || r._updated_at) parts.push(`结果更新 ${r.stored_at || r._updated_at}`);
  if (r.batch_id || r._batch_id) parts.push(`批次 ${(r.batch_id || r._batch_id).slice(0, 20)}`);
  const s = r.summary || {};
  parts.push(`抄表 ${s.meter_count || 0} 月 · 有效账单 ${s.bill_count || 0} 张`);
  meta.textContent = parts.join("　|　");
}

function renderBanner() {
  const box = $("result-banner");
  const r = state && state.result;
  const hasMeters = state.meters && state.meters.length > 0;
  box.className = "banner";
  if (!hasMeters || !r || r.status === "no_meter") {
    box.classList.add("banner-empty");
    box.innerHTML = "尚未加载抄表数据。请上传连续月份 CSV，或点击「⚡ 一键载入样例」体验完整核对流程。";
    return;
  }
  const billCount = (r.summary && r.summary.bill_count) || 0;
  if (r.solutions && r.solutions.length > 0) {
    box.classList.add("banner-ok");
    const uniq = r.solutions.length === 1 ? "，<b>唯一解</b>" : "";
    box.innerHTML = `✅ 有 <b>${r.solutions.length}</b> 个切换月能同时对上全部 ${billCount} 张账单${uniq}。`
      + `<span class="small">候选范围：${esc(r.candidate_switches[0])} ～ ${esc(r.candidate_switches[r.candidate_switches.length - 1])} 共 ${r.candidate_switches.length} 个月；绿色列为兼容候选。</span>`;
  } else {
    box.classList.add("banner-bad");
    box.innerHTML = `❌ 没有任何切换月能同时对上全部 ${billCount} 张账单。`
      + `<span class="small">请查看下方「第一张排除全部候选的账单」与收窄过程；合法但矛盾的账单已照常入库。</span>`;
  }
}

function renderCritical() {
  const box = $("critical-box");
  const c = state && state.result && state.result.critical_bill;
  if (!c) { box.innerHTML = ""; return; }
  const killed = (c.killed || []).map(k =>
    `<li>切换 ${esc(k.switch)}：该月计算应付 <b>${k.computed_due_kwh}</b> kWh</li>`).join("");
  box.innerHTML = `
    <div class="critical-card">
      <h3>🎯 关键账单：按月份顺序第一张排除全部候选的账单</h3>
      <div class="critical-main">
        账单月份 <span class="month-pill">${esc(c.month)}</span>
        账单应付 <span class="month-pill">${c.payable_kwh}</span> kWh
      </div>
      <p class="hint" style="margin:8px 0 0">
        在此之前的账单把候选收窄到 ${(c.previous_candidates || []).length} 个
        （${esc((c.previous_candidates || []).join("、")) || "—"}）；
        本张账单要求 ${c.payable_kwh} kWh，而这些候选在该月的计算应付均不等于该值：
      </p>
      <ul class="killed-list">${killed}</ul>
    </div>`;
}

function renderChips() {
  const block = $("candidate-block");
  const wrap = $("candidate-chips");
  const r = state && state.result;
  if (!r || !r.solutions || r.solutions.length === 0) { block.hidden = true; return; }
  block.hidden = false;
  wrap.innerHTML = r.solutions.map(m =>
    `<button class="switch-chip solution" data-switch="${esc(m)}" title="查看该候选的逐月明细">${esc(m)}</button>`
  ).join("");
  wrap.querySelectorAll(".switch-chip").forEach(b => b.addEventListener("click", () => {
    selectedCandidate = b.dataset.switch;
    renderDetail();
    if (typeof $("detail-card").scrollIntoView === "function") {
      $("detail-card").scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }));
}

function renderWalk() {
  const block = $("walk-block");
  const table = $("walk-table");
  const walk = state && state.result && state.result.elimination_walk;
  if (!walk || walk.length === 0) { block.hidden = true; table.innerHTML = ""; return; }
  block.hidden = false;
  let html = `<thead><tr>
      <th>账单月份</th><th>账单应付(kWh)</th><th>本张排除候选数</th><th>核对后仍兼容的切换月</th>
    </tr></thead><tbody>`;
  for (const w of walk) {
    const empty = w.survivors_after.length === 0;
    html += `<tr${empty ? ' style="background:#fff7f6"' : ""}>
      <td class="num">${esc(w.month)}${empty ? ' 🎯' : ""}</td>
      <td class="num">${w.payable_kwh}</td>
      <td class="num ${w.killed_count > 0 ? "bad-text" : "muted-cell"}">${w.killed_count}</td>
      <td style="text-align:left; white-space:normal">${
        w.survivors_after.length ? esc(w.survivors_after.join("、")) : '<span class="bad-text">（空：全部候选被排除）</span>'
      }</td>
    </tr>`;
  }
  html += "</tbody>";
  table.innerHTML = html;
}

function renderMatrix() {
  const card = $("matrix-card");
  const table = $("matrix-table");
  const r = state && state.result;
  if (!r || !r.matrix || r.matrix.length === 0) { card.hidden = true; return; }
  card.hidden = false;
  const candidates = r.candidate_switches;
  const solSet = new Set(r.solutions || []);
  let html = `<thead><tr><th>账单月 / 应付</th>`;
  for (const c of candidates) {
    html += `<th class="switch-col ${solSet.has(c) ? "col-solution" : ""}" data-switch="${esc(c)}"
              title="切换月 ${esc(c)}（点击查看明细）">${esc(c.slice(5))}</th>`;
  }
  html += "</tr></thead><tbody>";
  for (const row of r.matrix) {
    html += `<tr><td class="num">${esc(row.month)}<br><span class="muted-cell">账单 ${row.payable_kwh}</span></td>`;
    for (const cell of row.cells) {
      const cls = cell.match ? "cell-match" : "cell-mismatch";
      const colCls = solSet.has(cell.switch) ? "col-solution" : "";
      const mark = cell.match ? '<span class="cell-mark ok-text">✓</span>' : '<span class="cell-mark bad-text">✗</span>';
      html += `<td class="${cls} ${colCls}"><span class="cell-due">${cell.due_kwh}</span>${mark}</td>`;
    }
    html += "</tr>";
  }
  html += "</tbody>";
  table.innerHTML = html;
  table.querySelectorAll("th.switch-col").forEach(th => th.addEventListener("click", () => {
    selectedCandidate = th.dataset.switch;
    renderDetail();
    if (typeof $("detail-card").scrollIntoView === "function") {
      $("detail-card").scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }));
}

function renderDetail() {
  const card = $("detail-card");
  const sel = $("detail-candidate");
  const r = state && state.result;
  if (!r || !r.simulations || !r.candidate_switches.length) { card.hidden = true; return; }
  card.hidden = false;
  if (!selectedCandidate || !r.candidate_switches.includes(selectedCandidate)) {
    selectedCandidate = (r.solutions && r.solutions[0]) || r.candidate_switches[0];
  }
  sel.innerHTML = r.candidate_switches.map(c =>
    `<option value="${esc(c)}"${c === selectedCandidate ? " selected" : ""}>${esc(c)}${(r.solutions || []).includes(c) ? " ✅ 兼容" : ""}</option>`
  ).join("");
  const sims = r.simulations[selectedCandidate] || [];
  const billMap = {};
  (state.bills || []).forEach(b => { billMap[b.month] = b.payable_kwh; });

  const isSol = (r.solutions || []).includes(selectedCandidate);
  $("detail-legend").innerHTML = isSol
    ? `当前候选 <b class="ok-text">${esc(selectedCandidate)}</b> 与全部账单一致`
    : `当前候选 <b class="bad-text">${esc(selectedCandidate)}</b> 不能同时对上全部账单`;

  let html = `<thead><tr>
      <th>月份</th><th>取电量</th><th>上网量</th><th>该批适用有效期</th><th>批次到期月(含)</th>
      <th>当月抵扣</th><th>计算应付</th><th>月末结转额度</th><th>账单应付</th><th>核对</th>
    </tr></thead><tbody>`;
  for (const s of sims) {
    const rule = s.validity_months === 12
      ? '<span class="tag-rule-12">12 个月（旧）</span>'
      : '<span class="tag-rule-3">3 个月（新）</span>';
    let billCell, checkCell;
    if (Object.prototype.hasOwnProperty.call(billMap, s.month)) {
      const p = billMap[s.month];
      if (p === s.due_kwh) {
        billCell = `<span class="num">${p}</span>`;
        checkCell = '<span class="bill-yes">✓ 一致</span>';
      } else {
        billCell = `<span class="num">${p}</span>`;
        checkCell = `<span class="bill-no">✗ 计算 ${s.due_kwh}</span>`;
      }
    } else {
      billCell = '<span class="bill-na">—</span>';
      checkCell = '<span class="bill-na">无账单·结转</span>';
    }
    html += `<tr>
      <td class="num">${esc(s.month)}</td>
      <td class="num">${s.take_kwh}</td>
      <td class="num">${s.feed_kwh}</td>
      <td>${rule}</td>
      <td class="num">${esc(s.lot_expiry_month)}</td>
      <td class="num">${s.used_kwh}</td>
      <td class="num"><b>${s.due_kwh}</b></td>
      <td class="num muted-cell">${s.credits_left_kwh}</td>
      <td>${billCell}</td>
      <td>${checkCell}</td>
    </tr>`;
  }
  html += "</tbody>";
  $("detail-table").innerHTML = html;
}

function renderMeters() {
  const card = $("meters-card");
  const table = $("meters-table");
  const meters = state && state.meters;
  if (!meters || meters.length === 0) { card.hidden = true; return; }
  card.hidden = false;
  const totalTake = meters.reduce((a, m) => a + m.take_kwh, 0);
  const totalFeed = meters.reduce((a, m) => a + m.feed_kwh, 0);
  let html = `<thead><tr><th>月份</th><th>取电量 (kWh)</th><th>上网量 (kWh)</th></tr></thead><tbody>`;
  for (const m of meters) {
    html += `<tr><td class="num">${esc(m.month)}</td><td class="num">${m.take_kwh}</td><td class="num">${m.feed_kwh}</td></tr>`;
  }
  html += `<tr style="background:#f7f9fc;font-weight:700">
      <td>合计（${meters.length} 个月）</td><td class="num">${totalTake}</td><td class="num">${totalFeed}</td></tr>`;
  html += "</tbody>";
  table.innerHTML = html;
}

const ACTION_LABEL = { report: "补报", correct: "更正", withdraw: "撤回" };
const STATUS_LABEL = { active: "有效", superseded: "已被更正", withdrawn: "已撤回" };

function renderBills() {
  const card = $("bills-card");
  const table = $("bills-table");
  const historyTable = $("history-table");
  const bills = state && state.bills;
  const history = state && state.history;
  if (!bills || bills.length === 0) {
    card.hidden = false;
    table.innerHTML = `<tbody><tr><td class="muted-cell" style="text-align:center;padding:18px">当前账户还没有有效账单，可在上方整批录入或载入样例。</td></tr></tbody>`;
  } else {
    card.hidden = false;
    let html = `<thead><tr><th>月份</th><th>应付电量(kWh)</th><th>来源</th><th>批次</th><th>录入时间</th><th>操作</th></tr></thead><tbody>`;
    for (const b of bills) {
      html += `<tr>
        <td class="num">${esc(b.month)}</td>
        <td class="num"><b>${b.payable_kwh}</b></td>
        <td><span class="action-pill">${ACTION_LABEL[b.action] || b.action}</span></td>
        <td class="num muted-cell" title="${esc(b.batch_id)}">${esc((b.batch_id || "").slice(0, 18))}</td>
        <td class="num muted-cell">${esc(b.created_at)}</td>
        <td><button class="mini-btn" data-withdraw="${esc(b.month)}">撤回</button></td>
      </tr>`;
    }
    html += "</tbody>";
    table.innerHTML = html;
    table.querySelectorAll("button[data-withdraw]").forEach(btn =>
      btn.addEventListener("click", () => withdrawMonth(btn.dataset.withdraw, btn)));
  }

  if (history && history.length) {
    let h = `<thead><tr><th>ID</th><th>月份</th><th>应付</th><th>动作</th><th>状态</th><th>批次</th><th>时间</th><th>撤回时间</th></tr></thead><tbody>`;
    for (const r of history) {
      h += `<tr>
        <td class="num muted-cell">${r.id}</td>
        <td class="num">${esc(r.month)}</td>
        <td class="num">${r.payable_kwh}</td>
        <td>${ACTION_LABEL[r.action] || esc(r.action)}</td>
        <td><span class="status-pill status-${esc(r.status)}">${STATUS_LABEL[r.status] || esc(r.status)}</span></td>
        <td class="num muted-cell">${esc((r.batch_id || "").slice(0, 18))}</td>
        <td class="num muted-cell">${esc(r.created_at)}</td>
        <td class="num muted-cell">${esc(r.withdrawn_at || "—")}</td>
      </tr>`;
    }
    h += "</tbody>";
    historyTable.innerHTML = h;
  } else {
    historyTable.innerHTML = "";
  }
}

/* ---------------- 操作 ---------------- */

async function uploadMeters(btn) {
  const account = currentAccount();
  const file = $("meter-file").files[0];
  let csv;
  if (file) {
    csv = await readFileText(file);
  } else {
    toast("请先选择抄表 CSV 文件");
    return;
  }
  await withBusy(btn, async () => {
    const res = await api("/api/meters/upload", { method: "POST", body: { account, csv } });
    toast(res.message || "抄表已上传并核对", "success");
    $("meter-file").value = "";
    await loadAccounts();
    await loadState();
  });
}

async function submitBills(btn) {
  const account = currentAccount();
  const file = $("bill-file").files[0];
  let csv = "";
  if (file) {
    csv = await readFileText(file);
  } else {
    csv = $("bill-textarea").value.trim();
    if (!csv) { toast("请粘贴账单行或选择账单 CSV 文件"); return; }
  }
  await withBusy(btn, async () => {
    const res = await api("/api/bills/batch", { method: "POST", body: { account, csv } });
    toast(res.message || "账单批次已提交", "success");
    $("bill-textarea").value = "";
    $("bill-file").value = "";
    await loadAccounts();
    await loadState();
  });
}

async function withdrawMonth(month, btn) {
  const account = currentAccount();
  if (!month) { toast("请选择要撤回的月份"); return; }
  if (!window.confirm(`确定撤回账户「${account}」${month} 的有效账单吗？记录会保留在流水里。`)) return;
  await withBusy(btn, async () => {
    const res = await api("/api/bills/withdraw", { method: "POST", body: { account, month } });
    toast(res.message || "已撤回", "success");
    await loadAccounts();
    await loadState();
  });
}

async function resetAccount(btn) {
  const account = currentAccount();
  if (!window.confirm(`确定清空账户「${account}」的全部抄表、账单与核对结果吗？此操作不可撤销（仅演示数据）。`)) return;
  await withBusy(btn, async () => {
    await api("/api/reset", { method: "POST", body: { account } });
    selectedCandidate = null;
    toast(`账户 ${account} 已重置`, "success");
    await loadAccounts();
    await loadState();
  });
}

async function loadScenario(kind, btn) {
  const account = currentAccount();
  const ok = kind === "ok";
  await withBusy(btn, async () => {
    // 干净载入：先重置，再传样例抄表，再传对应账单批次（全程走真实 API）
    await api("/api/reset", { method: "POST", body: { account } });
    const meterCsv = await (await fetch("/samples/meter")).text();
    const mres = await api("/api/meters/upload", { method: "POST", body: { account, csv: meterCsv } });
    const billName = ok ? "bills_ok" : "bills_conflict";
    const billCsv = await (await fetch(`/samples/${billName}`)).text();
    const bres = await api("/api/bills/batch", { method: "POST", body: { account, csv: billCsv } });
    selectedCandidate = null;
    await loadAccounts();
    await loadState();
    if (ok) {
      toast(`样例已载入：${mres.message}；${bres.message}`, "success");
    } else {
      toast("矛盾样例已载入：已生成“无解 + 关键账单 2024-12”核对结果", "success");
    }
  });
}

/* ---------------- 绑定与启动 ---------------- */

document.addEventListener("DOMContentLoaded", () => {
  $("btn-query").addEventListener("click", () => { loadAccounts(); loadState(); });
  $("account-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { loadAccounts(); loadState(); }
  });
  $("btn-reset").addEventListener("click", (e) => resetAccount(e.currentTarget));
  $("btn-meter-upload").addEventListener("click", (e) => uploadMeters(e.currentTarget));
  $("btn-bill-submit").addEventListener("click", (e) => submitBills(e.currentTarget));
  $("btn-withdraw").addEventListener("click", (e) =>
    withdrawMonth($("withdraw-month").value, e.currentTarget));
  $("btn-sample-ok").addEventListener("click", (e) => loadScenario("ok", e.currentTarget));
  $("btn-sample-conflict").addEventListener("click", (e) => loadScenario("conflict", e.currentTarget));
  $("detail-candidate").addEventListener("change", (e) => {
    selectedCandidate = e.target.value;
    renderDetail();
  });

  loadAccounts();
  loadState();
});
