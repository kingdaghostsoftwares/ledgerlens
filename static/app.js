"use strict";

const state = {
  data: null,
  filter: {
    scope: "all",
    fy: "",
    file: "",
    month: "",
    date_from: "",
    date_to: "",
    bank: "",
    account_type: "",
    account_no: "",
    channel: "",
    search: "",
  },
  partyFilter: "THIRD_PARTY",
  ycFilter: "THIRD_PARTY",
  partySort: { key: "volume", dir: -1 },
  selectedParties: new Set(),
  drawerParty: null,
  drawerPartyData: null,
  drawerMode: "txns",
  drawerPage: 1,
  activeTab: "party-tally",
  partyPage: 1,
  yearlyPage: 1,
  txnsPage: 1,
  txnsPageSize: 100,
  selfPage: 1,
  cashHomePage: 1,
  cashOtherPage: 1,
  cashChargesPage: 1,
  showAllSuggestions: false,
  txnById: new Map(),
  editingTxn: null,
  clientModalMode: "create",
  pendingPasswordAction: null,
  uploadQueue: [],
};

function resetPages() {
  state.partyPage = 1;
  state.yearlyPage = 1;
  state.txnsPage = 1;
  state.selfPage = 1;
  state.cashHomePage = 1;
  state.cashOtherPage = 1;
  state.cashChargesPage = 1;
}

function renderPager(elId, { page, totalPages, total, pageSize, label = "items", onPage, onPageSize }) {
  const el = document.getElementById(elId);
  if (!el) return;
  if (!total) {
    el.innerHTML = "";
    return;
  }
  const start = (page - 1) * pageSize + 1;
  const end = Math.min(total, page * pageSize);
  const sizeSel = onPageSize
    ? `<select class="control control-sm pager-size">
        ${[50, 100, 250].map((n) => `<option value="${n}" ${n === pageSize ? "selected" : ""}>${n}/page</option>`).join("")}
      </select>`
    : "";
  el.innerHTML = `
    <span>Showing ${start.toLocaleString("en-IN")}–${end.toLocaleString("en-IN")} of ${total.toLocaleString("en-IN")} ${esc(label)}</span>
    <div class="pager-controls">
      ${sizeSel}
      <button class="btn btn-secondary btn-sm pager-prev" ${page <= 1 ? "disabled" : ""}>◀ Prev</button>
      <span>Page ${page} / ${totalPages}</span>
      <button class="btn btn-secondary btn-sm pager-next" ${page >= totalPages ? "disabled" : ""}>Next ▶</button>
    </div>
  `;
  const prev = el.querySelector(".pager-prev");
  const next = el.querySelector(".pager-next");
  if (prev) prev.onclick = () => { if (page > 1) onPage(page - 1); };
  if (next) next.onclick = () => { if (page < totalPages) onPage(page + 1); };
  const sel = el.querySelector(".pager-size");
  if (sel && onPageSize) sel.onchange = (e) => onPageSize(Number(e.target.value));
}

function renderActiveTab() {
  if (!state.data) return;
  const tab = state.activeTab;
  if (tab === "party-tally") renderPartyTally();
  else if (tab === "yearly-comparison") renderYearlyComparison();
  else if (tab === "monthly-summary") renderMonthlySummary();
  else if (tab === "cash-deposits") renderCashDeposits();
  else if (tab === "all-txns") renderAllTxns();
  else if (tab === "self-charges") renderSelfCharges();
  else if (tab === "rules-import") renderRulesAndFiles();
}

function fmtINR(val) {
  if (val === null || val === undefined || val === "") return "—";
  const num = Number(val);
  const abs = Math.abs(num);
  const formatted = abs.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return (num < 0 ? "-₹" : "₹") + formatted;
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 3000);
}

function askConfirm(title, msg, okLabel = "Confirm", okClass = "btn-danger-solid") {
  return new Promise((resolve) => {
    const modal = document.getElementById("confirmModal");
    document.getElementById("confirmModalTitle").textContent = title;
    document.getElementById("confirmModalMsg").textContent = msg;
    const okBtn = document.getElementById("btnConfirmOk");
    okBtn.textContent = okLabel;
    okBtn.className = "btn " + okClass;
    modal.classList.remove("hidden");

    const cleanup = (val) => {
      modal.classList.add("hidden");
      okBtn.onclick = null;
      resolve(val);
    };
    okBtn.onclick = () => cleanup(true);
    modal.querySelectorAll(".modal-close").forEach((b) => {
      b.onclick = () => cleanup(false);
    });
  });
}

function buildFilterQuery() {
  const p = new URLSearchParams();
  p.set("scope", state.filter.scope);
  if (state.filter.fy) p.set("fy", state.filter.fy);
  if (state.filter.file) p.set("file", state.filter.file);
  if (state.filter.month) p.set("month", state.filter.month);
  if (state.filter.date_from) p.set("date_from", state.filter.date_from);
  if (state.filter.date_to) p.set("date_to", state.filter.date_to);
  if (state.filter.bank) p.set("bank", state.filter.bank);
  if (state.filter.account_type) p.set("account_type", state.filter.account_type);
  if (state.filter.account_no) p.set("account_no", state.filter.account_no);
  if (state.filter.channel) p.set("channel", state.filter.channel);
  if (state.filter.search) p.set("search", state.filter.search);
  return p.toString();
}

async function fetchState() {
  const qs = buildFilterQuery();
  const res = await fetch("/api/state?" + qs);
  state.data = await res.json();
  renderAll();
}

function syncFilterControls() {
  const opts = state.data.filter_options;
  const selFy = document.getElementById("selFy");
  const selFile = document.getElementById("selFile");
  const selMonth = document.getElementById("selMonth");
  const selBank = document.getElementById("selBank");
  const selAcctType = document.getElementById("selAcctType");
  const selAccount = document.getElementById("selAccount");
  const selChannel = document.getElementById("selChannel");
  const rangeDiv = document.getElementById("rangeInputs");

  const clients = state.data.clients || [];
  const selClient = document.getElementById("selClient");
  selClient.innerHTML = clients.map(
    (c) => `<option value="${esc(c.id)}" ${c.id === state.data.active_client_id ? "selected" : ""}>${esc(c.name)}${c.pan ? " (" + esc(c.pan) + ")" : ""}</option>`
  ).join("") || `<option value="">No Clients Yet</option>`;

  document.getElementById("btnEditClient").disabled = !clients.length;
  document.getElementById("btnDeleteClient").disabled = !clients.length;

  selFy.innerHTML = opts.fys.map((f) => `<option value="${esc(f)}">${esc(f)}</option>`).join("");
  if (state.filter.fy) selFy.value = state.filter.fy;

  selFile.innerHTML = opts.files.map((f) => `<option value="${esc(f)}">${esc(f)}</option>`).join("");
  if (state.filter.file) selFile.value = state.filter.file;

  selMonth.innerHTML = opts.months.map((m) => `<option value="${esc(m.key)}">${esc(m.label)} (${esc(m.fy)})</option>`).join("");
  if (state.filter.month) selMonth.value = state.filter.month;

  selBank.innerHTML = `<option value="">All Banks</option>` + opts.banks.map((b) => `<option value="${esc(b)}">${esc(b)}</option>`).join("");
  selBank.value = state.filter.bank;

  selAcctType.innerHTML = `<option value="">All Types</option>` + opts.account_types.map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join("");
  selAcctType.value = state.filter.account_type;

  selAccount.innerHTML = `<option value="">All Accounts</option>` + opts.accounts.map((a) => `<option value="${esc(a.account_no)}">${esc(a.account_label)}</option>`).join("");
  selAccount.value = state.filter.account_no;

  selChannel.innerHTML = `<option value="">All Channels</option>` + opts.channels.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  selChannel.value = state.filter.channel;

  selFy.classList.toggle("hidden", state.filter.scope !== "fy");
  selFile.classList.toggle("hidden", state.filter.scope !== "file");
  selMonth.classList.toggle("hidden", state.filter.scope !== "month");
  rangeDiv.classList.toggle("hidden", state.filter.scope !== "range");

  if (state.filter.scope === "fy" && !state.filter.fy && selFy.value) state.filter.fy = selFy.value;
  if (state.filter.scope === "file" && !state.filter.file && selFile.value) state.filter.file = selFile.value;
  if (state.filter.scope === "month" && !state.filter.month && selMonth.value) state.filter.month = selMonth.value;

  document.querySelectorAll(".scope-pill").forEach((b) => {
    b.classList.toggle("active", b.dataset.scope === state.filter.scope);
  });
}

function renderAll() {
  if (!state.data) return;
  syncFilterControls();

  const d = state.data;
  if (d.needs_onboarding) {
    openClientModal("onboarding");
  }

  const clientName = (d.client_profile && d.client_profile.name) || "No Client Selected";
  const exclNote = d.excluded_statement_count ? ` (${d.excluded_statement_count} excluded)` : "";
  document.getElementById("activeScopeBanner").textContent =
    `${clientName} • ${d.filter_description} • ${d.included_statement_count ?? d.statements.length} active statement(s)${exclNote}`;

  const badge = document.getElementById("btnVerifyBadge");
  if (!(d.included_statement_count ?? d.statements.length)) {
    badge.textContent = "Import Statements";
    badge.className = "badge-btn badge-err";
  } else if (d.all_verified) {
    badge.textContent = "✓ 100% Math Reconciled";
    badge.className = "badge-btn badge-ok";
  } else {
    badge.textContent = "⚠ Check Verification";
    badge.className = "badge-btn badge-err";
  }

  const k = d.kpis;
  document.getElementById("kpiDeposits").textContent = fmtINR(k.total_deposits);
  document.getElementById("kpiWithdrawals").textContent = fmtINR(k.total_withdrawals);
  document.getElementById("kpiTxns").textContent = `${k.txn_count} transactions`;
  document.getElementById("kpiNet").textContent = `Net: ${fmtINR(k.net_flow)}`;
  document.getElementById("kpiHomeBranchName").textContent = d.cash_summary.home_branch;
  document.getElementById("kpiCashHome").textContent = fmtINR(k.cash_home_total);
  document.getElementById("kpiCashHomeCount").textContent = `${d.cash_summary.home_count} deposits`;
  document.getElementById("kpiCashOther").textContent = fmtINR(k.cash_other_total);
  document.getElementById("kpiCashOtherCount").textContent = `${d.cash_summary.other_count} deposits`;
  document.getElementById("kpiParties").textContent = k.third_party_count;
  document.getElementById("kpiUnbalanced").textContent = `${k.third_party_unbalanced_count} with net difference`;

  renderAuditStrip();
  renderActiveTab();

  if (state.drawerParty) {
    const updated = d.party_tallies.find((p) => p.party_name === state.drawerParty);
    if (updated) openPartyDrawer(updated.party_name, state.drawerPage);
    else closePartyDrawer();
  }
}

function renderAuditStrip() {
  const aa = state.data.audit_alerts;
  const strip = document.getElementById("auditStrip");
  if (!aa || !aa.total_alerts) {
    strip.classList.add("hidden");
    return;
  }
  const chips = [];
  if (aa.sec_269st && aa.sec_269st.length) {
    chips.push(`<button class="audit-chip" onclick="jumpToAudit('cash')">Sec 269ST Cash ≥ ₹2L: ${aa.sec_269st.length} txn(s)</button>`);
  }
  if (aa.sft_cash && aa.sft_cash.length) {
    chips.push(`<button class="audit-chip chip-danger" onclick="jumpToAudit('cash')">SFT Annual Cash Threshold: ${aa.sft_cash.length} alert(s)</button>`);
  }
  if (aa.missing_remarks && aa.missing_remarks.length) {
    chips.push(`<button class="audit-chip chip-info" onclick="jumpToAudit('remarks')">Large Party Diffs (≥ ₹1L) Missing Remarks: ${aa.missing_remarks.length}</button>`);
  }
  if (aa.unverified_or_locked && aa.unverified_or_locked.length) {
    chips.push(`<button class="audit-chip chip-danger" onclick="jumpToAudit('files')">Locked / Unverified Files: ${aa.unverified_or_locked.length}</button>`);
  }
  if (!chips.length) {
    strip.classList.add("hidden");
    return;
  }
  document.getElementById("auditStripChips").innerHTML = chips.join("");
  strip.classList.remove("hidden");
}

window.jumpToAudit = function (kind) {
  if (kind === "cash") {
    switchTab("cash-deposits");
  } else if (kind === "remarks") {
    state.partyFilter = "NEEDS_REMARK";
    document.querySelectorAll("[data-pfilter]").forEach((x) => x.classList.toggle("active", x.dataset.pfilter === "NEEDS_REMARK"));
    switchTab("party-tally");
    renderPartyTally();
  } else if (kind === "files") {
    switchTab("rules-import");
  }
};

function renderPartyTally() {
  const d = state.data;
  const banner = document.getElementById("suggestionsBanner");
  if (d.merge_suggestions && d.merge_suggestions.length) {
    banner.classList.remove("hidden");
    const limit = state.showAllSuggestions ? d.merge_suggestions.length : 15;
    const shown = d.merge_suggestions.slice(0, limit);
    const moreBtn = d.merge_suggestions.length > 15
      ? `<button class="btn btn-secondary btn-sm" style="margin-left:8px" onclick="toggleShowAllSuggestions()">${state.showAllSuggestions ? "Show top 15" : `Show all ${d.merge_suggestions.length}`}</button>`
      : "";
    banner.innerHTML = `<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:4px"><strong>Smart Merge Suggestions (${d.merge_suggestions.length})</strong>${moreBtn}</div>` +
      shown.map((s) => `
        <div class="suggestion-row">
          <span><strong>${esc(s.a)}</strong> (${s.count_a}) ↔ <strong>${esc(s.b)}</strong> (${s.count_b})
            <span class="tag">${esc(s.reason)}</span></span>
          <span style="display:flex;gap:6px">
            <button class="btn btn-primary btn-sm" onclick="acceptSuggestion('${esc(s.a)}','${esc(s.b)}','${esc(s.suggested_canonical)}')">
              Merge as "${esc(s.suggested_canonical)}"
            </button>
            <button class="btn btn-secondary btn-sm" onclick="dismissSuggestion('${esc(s.a)}','${esc(s.b)}')">Ignore</button>
          </span>
        </div>
      `).join("");
  } else {
    banner.classList.add("hidden");
  }

  let rows = d.party_tallies.slice();
  if (state.partyFilter === "THIRD_PARTY") rows = rows.filter((r) => r.entity_group === "THIRD_PARTY");
  else if (state.partyFilter === "SELF_OWN") rows = rows.filter((r) => r.entity_group === "SELF_OWN");
  else if (state.partyFilter === "UNBALANCED") rows = rows.filter((r) => r.entity_group === "THIRD_PARTY" && r.status !== "Tallied");
  else if (state.partyFilter === "NEEDS_REMARK") rows = rows.filter((r) => r.entity_group === "THIRD_PARTY" && r.abs_net_difference >= 100000 && !(r.remark || "").trim());
  else if (state.partyFilter === "TALLIED") rows = rows.filter((r) => r.entity_group === "THIRD_PARTY" && r.status === "Tallied");

  const sk = state.partySort.key;
  const sd = state.partySort.dir;
  rows.sort((a, b) => {
    if (sk === "volume") return sd * ((a.total_deposits + a.total_withdrawals) - (b.total_deposits + b.total_withdrawals));
    if (sk === "party_name") return sd * a.party_name.localeCompare(b.party_name);
    return sd * (Number(a[sk]) - Number(b[sk]));
  });

  const body = document.getElementById("partyTallyBody");
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="9" class="hint" style="text-align:center;padding:24px">No parties match this filter.</td></tr>`;
    renderPager("partyTallyPager", { page: 1, totalPages: 1, total: 0, pageSize: 100 });
    return;
  }

  const pageSize = 100;
  const totalPages = Math.max(1, Math.ceil(rows.length / pageSize));
  if (state.partyPage > totalPages) state.partyPage = totalPages;
  const start = (state.partyPage - 1) * pageSize;
  const pageRows = rows.slice(start, start + pageSize);

  body.innerHTML = pageRows.map((p) => {
    const statusCls = p.status === "Tallied" ? "status-tallied" : (p.status === "Net Received" ? "status-received" : "status-paid");
    const chans = p.channel_breakdown.map((c) => `<span class="tag">${esc(c.channel)} (${c.count})</span>`).join("");
    const checked = state.selectedParties.has(p.party_name) ? "checked" : "";
    return `
      <tr class="clickable" data-party="${esc(p.party_name)}">
        <td>
          <input type="checkbox" class="party-chk" value="${esc(p.party_name)}" ${checked} />
        </td>
        <td>
          <strong>${esc(p.party_name)}</strong>
          ${p.entity_group === "SELF_OWN" ? '<span class="tag">Self/Contra</span>' : ""}
        </td>
        <td class="num text-green">${fmtINR(p.total_deposits)}</td>
        <td class="num text-red">${fmtINR(p.total_withdrawals)}</td>
        <td class="num"><strong>${fmtINR(p.net_difference)}</strong></td>
        <td><span class="tag ${statusCls}">${esc(p.status)}</span></td>
        <td>${chans}</td>
        <td class="num">${p.txn_count}</td>
        <td>
          <input class="remark-input" data-party="${esc(p.party_name)}" value="${esc(p.remark)}" placeholder="Add reason / note..." />
        </td>
      </tr>
    `;
  }).join("");

  renderPager("partyTallyPager", {
    page: state.partyPage,
    totalPages,
    total: rows.length,
    pageSize,
    label: "parties",
    onPage: (p) => { state.partyPage = p; renderPartyTally(); },
  });
  updateMergeButton();
}

window.toggleShowAllSuggestions = function () {
  state.showAllSuggestions = !state.showAllSuggestions;
  renderPartyTally();
};

function updateMergeButton() {
  const btn = document.getElementById("btnMergeSelected");
  const n = state.selectedParties.size;
  btn.classList.toggle("hidden", n < 2);
  btn.textContent = `Merge Selected Parties (${n})`;
}

function renderYearlyComparison() {
  const yc = state.data.yearly_comparison;
  const fys = yc.fys;
  let rows = yc.party_rows;
  if (state.ycFilter !== "ALL") rows = rows.filter((r) => r.entity_group === state.ycFilter);

  const pageSize = 100;
  const totalPages = Math.max(1, Math.ceil(rows.length / pageSize));
  if (state.yearlyPage > totalPages) state.yearlyPage = totalPages;
  const start = (state.yearlyPage - 1) * pageSize;
  const pageRows = rows.slice(start, start + pageSize);

  const headCols = fys.map((f) => `<th class="num">${esc(f)} In</th><th class="num">${esc(f)} Out</th><th class="num">${esc(f)} Net</th>`).join("");
  document.getElementById("yearlyPartyWrap").innerHTML = `
    <table class="data-table">
      <thead>
        <tr>
          <th>Party Name</th>
          <th>Category</th>
          ${headCols}
          <th class="num">All-Years In</th>
          <th class="num">All-Years Out</th>
          <th class="num">All-Years Net</th>
          <th>Status</th>
        </tr>
      </thead>
      <tbody>
        ${pageRows.map((r) => {
          const fyCells = fys.map((f) => {
            const b = r.by_fy[f] || { deposits: 0, withdrawals: 0, net: 0 };
            return `<td class="num text-green">${fmtINR(b.deposits)}</td><td class="num text-red">${fmtINR(b.withdrawals)}</td><td class="num">${fmtINR(b.net)}</td>`;
          }).join("");
          const stCls = r.status === "Tallied" ? "status-tallied" : (r.status === "Net Received" ? "status-received" : "status-paid");
          return `<tr class="clickable" onclick="openPartyDrawer('${esc(r.party_name)}')">
            <td><strong>${esc(r.party_name)}</strong></td>
            <td><span class="tag">${esc(r.entity_group_label)}</span></td>
            ${fyCells}
            <td class="num text-green"><strong>${fmtINR(r.combined.deposits)}</strong></td>
            <td class="num text-red"><strong>${fmtINR(r.combined.withdrawals)}</strong></td>
            <td class="num"><strong>${fmtINR(r.combined.net)}</strong></td>
            <td><span class="tag ${stCls}">${esc(r.status)}</span></td>
          </tr>`;
        }).join("")}
      </tbody>
    </table>
  `;
  renderPager("yearlyPartyPager", {
    page: state.yearlyPage,
    totalPages,
    total: rows.length,
    pageSize,
    label: "parties",
    onPage: (p) => { state.yearlyPage = p; renderYearlyComparison(); },
  });

  const cashCols = fys.map((f) => `<th class="num">${esc(f)} Cash</th>`).join("");
  document.getElementById("yearlyCashWrap").innerHTML = `
    <table class="data-table">
      <thead><tr><th>Branch / Scope</th>${cashCols}<th class="num">All-Years Combined</th></tr></thead>
      <tbody>
        ${yc.cash_rows.map((cr) => {
          const isSum = cr.scope === "HOME_SUMMARY" || cr.scope === "OTHER_SUMMARY" || cr.scope === "GRAND_TOTAL";
          const style = isSum ? 'style="background:#f1f5f9;font-weight:700"' : "";
          const fyCells = fys.map((f) => `<td class="num">${fmtINR(cr.by_fy[f] || 0)}</td>`).join("");
          return `<tr ${style}><td>${esc(cr.label)}</td>${fyCells}<td class="num">${fmtINR(cr.combined)}</td></tr>`;
        }).join("")}
      </tbody>
    </table>
  `;
}

function renderMonthlySummary() {
  const rows = state.data.monthly_summary;
  const body = document.getElementById("monthlySummaryBody");
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="9" class="hint" style="text-align:center;padding:20px">No monthly data in selected scope.</td></tr>`;
    return;
  }
  body.innerHTML = rows.map((m) => `
    <tr class="clickable" onclick="jumpToMonth('${esc(m.month_key)}')" title="Click to filter dashboard to ${esc(m.month_label)}">
      <td><strong>${esc(m.month_label)}</strong></td>
      <td>${esc(m.fy)}</td>
      <td class="num">${m.txn_count}</td>
      <td class="num text-green">${fmtINR(m.total_deposits)}</td>
      <td class="num text-red">${fmtINR(m.total_withdrawals)}</td>
      <td class="num"><strong>${fmtINR(m.net_flow)}</strong></td>
      <td class="num">${fmtINR(m.cash_home_deposits)}</td>
      <td class="num">${fmtINR(m.cash_other_deposits)}</td>
      <td class="num">${fmtINR(m.month_end_balance)}</td>
    </tr>
  `).join("");
}

async function fetchPagedTransactions(extraParams) {
  const qs = buildFilterQuery() + "&" + new URLSearchParams(extraParams).toString();
  const res = await fetch("/api/transactions?" + qs);
  const data = await res.json();
  (data.items || []).forEach((t) => state.txnById.set(t.txn_id, t));
  return data;
}

async function renderCashBucket(scope, bodyId, pagerId, pageKey, emptyColspan, rowRenderer) {
  const data = await fetchPagedTransactions({ cash_scope: scope, page: state[pageKey], page_size: 50 });
  state[pageKey] = data.page;
  document.getElementById(bodyId).innerHTML =
    data.items.map(rowRenderer).join("") || `<tr><td colspan="${emptyColspan}" class="hint">None.</td></tr>`;
  renderPager(pagerId, {
    page: data.page,
    totalPages: data.total_pages,
    total: data.total,
    pageSize: data.page_size,
    label: "rows",
    onPage: (p) => { state[pageKey] = p; renderCashBucket(scope, bodyId, pagerId, pageKey, emptyColspan, rowRenderer); },
  });
}

function renderCashDeposits() {
  const cs = state.data.cash_summary;
  document.getElementById("inpHomeBranch").value = cs.home_branch;

  const seenAccts = new Map();
  state.data.statements.forEach((s) => {
    if (!s.is_excluded && s.account_no && !seenAccts.has(s.account_no)) {
      seenAccts.set(s.account_no, s);
    }
  });
  const acctHtml = Array.from(seenAccts.values()).map((s) => `
    <div style="display:flex;align-items:center;gap:8px;margin:6px 0;flex-wrap:wrap">
      <span style="min-width:210px"><strong>${esc(s.account_label || s.account_no)}</strong></span>
      <input type="text" class="control control-sm acct-hb-inp" data-acct="${esc(s.account_no)}" value="${esc(s.home_branch || cs.home_branch)}" />
      <button class="btn btn-secondary btn-sm" onclick="saveAccountHomeBranch('${esc(s.account_no)}', this)">Save</button>
    </div>
  `).join("") || `<span class="hint">Import a statement to configure per-account home branches.</span>`;
  document.getElementById("accountHomeBranchRows").innerHTML = acctHtml;

  document.getElementById("cashBranchSummaryBody").innerHTML = cs.branch_summary.map((b) => `
    <tr>
      <td><span class="tag ${b.cash_scope === "HOME_BRANCH" ? "status-tallied" : "status-paid"}">${esc(b.cash_scope_label)}</span></td>
      <td><strong>${esc(b.branch)}</strong></td>
      <td class="num">${b.count}</td>
      <td class="num"><strong>${fmtINR(b.total_deposit)}</strong></td>
      <td class="num">${b.share_pct}%</td>
    </tr>
  `).join("") || `<tr><td colspan="5" class="hint">No cash deposits in selected scope.</td></tr>`;

  renderCashBucket(
    "CHARGES",
    "cashChargesBody",
    "cashChargesPager",
    "cashChargesPage",
    4,
    (t) => `<tr><td>${esc(t.date_display)}</td><td>${esc(t.account_label || t.source_file)}</td><td>${esc(t.particulars)}</td><td class="num text-red">${fmtINR(t.withdrawal)}</td></tr>`
  );
  renderCashBucket(
    "HOME_BRANCH",
    "cashHomeBody",
    "cashHomePager",
    "cashHomePage",
    4,
    (t) => `<tr><td>${esc(t.date_display)}</td><td>${esc(t.cash_branch)}</td><td class="num text-green"><strong>${fmtINR(t.deposit)}</strong></td><td>${esc(t.particulars)}</td></tr>`
  );
  renderCashBucket(
    "OTHER_BRANCH",
    "cashOtherBody",
    "cashOtherPager",
    "cashOtherPage",
    4,
    (t) => `<tr><td>${esc(t.date_display)}</td><td>${esc(t.cash_branch)}</td><td class="num text-amber"><strong>${fmtINR(t.deposit)}</strong></td><td>${esc(t.particulars)}</td></tr>`
  );
}

async function renderAllTxns() {
  const body = document.getElementById("allTxnsBody");
  const data = await fetchPagedTransactions({ page: state.txnsPage, page_size: state.txnsPageSize });
  state.txnsPage = data.page;
  body.innerHTML = data.items.map((t) => `
    <tr>
      <td style="white-space:nowrap">${esc(t.date_display)}</td>
      <td style="white-space:nowrap">${esc(t.fy)}</td>
      <td style="white-space:nowrap">${esc(t.account_label || t.source_file)}</td>
      <td><span class="tag">${esc(t.channel)}</span></td>
      <td><span class="tag">${esc(t.entity_group_label)}</span></td>
      <td>
        <strong>${esc(t.party_name)}</strong>
        ${t.is_contra ? `<span class="tag status-received">Contra${t.contra_match_id ? " " + esc(t.contra_match_id) : ""}</span>` : ""}
        ${t.cts_pair_id ? `<span class="tag status-paid">CTS Bounce Pair</span>` : ""}
      </td>
      <td>${esc(t.reference_no || t.chq_no)}</td>
      <td class="num text-red">${t.withdrawal > 0 ? fmtINR(t.withdrawal) : ""}</td>
      <td class="num text-green">${t.deposit > 0 ? fmtINR(t.deposit) : ""}</td>
      <td class="num">${fmtINR(t.balance)}</td>
      <td style="max-width:260px">${esc(t.particulars)}</td>
      <td><button class="btn btn-secondary btn-sm" onclick="openEditTxn('${esc(t.txn_id)}')">Edit</button></td>
    </tr>
  `).join("") || `<tr><td colspan="12" class="hint" style="text-align:center;padding:24px">No transactions match filter.</td></tr>`;

  renderPager("allTxnsPager", {
    page: data.page,
    totalPages: data.total_pages,
    total: data.total,
    pageSize: data.page_size,
    label: "transactions",
    onPage: (p) => { state.txnsPage = p; renderAllTxns(); },
    onPageSize: (sz) => { state.txnsPageSize = sz; state.txnsPage = 1; renderAllTxns(); },
  });
}

async function renderSelfCharges() {
  const so = state.data.self_and_other;
  document.getElementById("selfOtherCards").innerHTML = so.summary.map((s) => `
    <div class="kpi-card">
      <div class="kpi-label">${esc(s.label)}</div>
      <div class="kpi-value">${s.count} txns</div>
      <div class="kpi-sub">In: ${fmtINR(s.deposits)} | Out: ${fmtINR(s.withdrawals)}</div>
    </div>
  `).join("");

  const groups = "SELF_OWN,BANK_CHARGES,INTEREST_INCOME,EXPORT_BILLS,ATM_POS,CTS_REVERSAL";
  const data = await fetchPagedTransactions({ entity_groups: groups, page: state.selfPage, page_size: 100 });
  state.selfPage = data.page;

  document.getElementById("selfOtherBody").innerHTML = data.items.map((t) => `
    <tr>
      <td>${esc(t.date_display)}</td>
      <td>${esc(t.account_label || t.source_file)}</td>
      <td><span class="tag">${esc(t.entity_group_label)}</span></td>
      <td><span class="tag">${esc(t.channel)}</span></td>
      <td><strong>${esc(t.party_name)}</strong> ${t.is_contra ? '<span class="tag status-received">Contra</span>' : ""}</td>
      <td>${esc(t.reference_no || t.chq_no)}</td>
      <td class="num text-red">${t.withdrawal > 0 ? fmtINR(t.withdrawal) : ""}</td>
      <td class="num text-green">${t.deposit > 0 ? fmtINR(t.deposit) : ""}</td>
      <td>${esc(t.particulars)}</td>
    </tr>
  `).join("") || `<tr><td colspan="9" class="hint" style="text-align:center;padding:20px">No transactions in selected scope.</td></tr>`;

  renderPager("selfOtherPager", {
    page: data.page,
    totalPages: data.total_pages,
    total: data.total,
    pageSize: data.page_size,
    label: "transactions",
    onPage: (p) => { state.selfPage = p; renderSelfCharges(); },
  });
}

function renderRulesAndFiles() {
  const d = state.data;
  const lockBanner = document.getElementById("lockedFilesBanner");
  if (d.locked_files && d.locked_files.length) {
    lockBanner.classList.remove("hidden");
    lockBanner.innerHTML = `<strong>Locked PDF(s) Need Password:</strong> ` +
      d.locked_files.map((fn) => `<button class="btn btn-primary btn-sm" style="margin-left:6px" onclick="promptUnlockExisting('${esc(fn)}')">Unlock ${esc(fn)}</button>`).join("");
  } else {
    lockBanner.classList.add("hidden");
  }

  document.getElementById("loadedFilesList").innerHTML = d.statements.map((s) => `
    <div class="file-row ${s.is_excluded ? "file-excluded" : ""}">
      <div>
        <strong>${esc(s.source_file)}</strong> — ${esc(s.account_label || s.bank_name)} (${s.txn_count} txns)
        <div class="hint">${esc(s.parser_used)}${s.is_ocr ? " • OCR" : ""} • ${esc(s.period_from)} to ${esc(s.period_to)}</div>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
        <label class="file-toggle" title="Include or exclude this statement from tallies &amp; exports">
          <input type="checkbox" ${s.is_excluded ? "" : "checked"} onchange="toggleStatementExcluded('${esc(s.source_file)}', !this.checked)" />
          <span>${s.is_excluded ? "Excluded" : "Included"}</span>
        </label>
        <span class="tag ${s.is_excluded ? "status-excluded" : (s.is_verified ? "status-tallied" : "status-paid")}">
          ${s.is_excluded ? "Excluded" : (s.is_verified ? "Verified" : "Check")}
        </span>
        ${s.is_readonly ? '<span class="tag">Source Folder</span>' : `<button class="btn btn-danger btn-sm" onclick="confirmDeleteUploadedFile('${esc(s.source_file)}')">Remove</button>`}
      </div>
    </div>
  `).join("") || `<p class="hint">No statements imported for this client yet.</p>`;

  const vault = d.vault_entries || [];
  document.getElementById("vaultBody").innerHTML = vault.map((v) => `
    <tr>
      <td><strong>${esc(v.label)}</strong></td>
      <td>${esc(v.saved_at)}</td>
      <td><button class="btn btn-danger btn-sm" onclick="confirmDeleteVaultEntry('${esc(v.id)}','${esc(v.label)}')">Forget</button></td>
    </tr>
  `).join("") || `<tr><td colspan="3" class="hint">No passwords stored in this client's vault.</td></tr>`;

  const aliases = (d.rules && d.rules.aliases) || {};
  const entries = Object.entries(aliases);
  document.getElementById("aliasesBody").innerHTML = entries.map(([raw, can]) => `
    <tr>
      <td>${esc(raw)}</td>
      <td><strong>${esc(can)}</strong></td>
      <td><button class="btn btn-secondary btn-sm" onclick="deleteAlias('${esc(raw)}')">Undo</button></td>
    </tr>
  `).join("") || `<tr><td colspan="3" class="hint">No alias rules saved yet.</td></tr>`;
}

async function openPartyDrawer(partyName, page = 1) {
  state.drawerParty = partyName;
  state.drawerPage = page;
  const qs = buildFilterQuery() + "&" + new URLSearchParams({ party: partyName, page, page_size: 100 }).toString();
  const res = await fetch("/api/party-detail?" + qs);
  if (!res.ok) {
    closePartyDrawer();
    return;
  }
  const p = await res.json();
  state.drawerPartyData = p;
  (p.transactions || []).forEach((t) => state.txnById.set(t.txn_id, t));

  document.getElementById("drawerPartyName").textContent = p.party_name;
  document.getElementById("drawerCategory").textContent = p.entity_group_label;
  document.getElementById("drawerIn").textContent = fmtINR(p.total_deposits);
  document.getElementById("drawerOut").textContent = fmtINR(p.total_withdrawals);
  document.getElementById("drawerNet").textContent = `${fmtINR(p.net_difference)} (${p.status})`;
  document.getElementById("drawerRemarkInput").value = p.remark || "";
  document.getElementById("drawerChannels").innerHTML = p.channel_breakdown.map(
    (c) => `<span class="tag">${esc(c.channel)}: In ${fmtINR(c.deposits)} / Out ${fmtINR(c.withdrawals)} (${c.count})</span>`
  ).join("");

  renderDrawerBody(p);
  document.getElementById("drawerBackdrop").classList.remove("hidden");
  document.getElementById("partyDrawer").classList.remove("hidden");
}

function renderDrawerBody(p) {
  const wrap = document.getElementById("drawerTableWrap");
  if (state.drawerMode === "month") {
    wrap.innerHTML = `<table class="data-table"><thead><tr><th>Month</th><th>FY</th><th class="num">Txns</th><th class="num">In</th><th class="num">Out</th><th class="num">Net</th></tr></thead><tbody>` +
      p.monthly_breakdown.map((m) => `<tr><td><strong>${esc(m.month_label)}</strong></td><td>${esc(m.fy)}</td><td class="num">${m.count}</td><td class="num text-green">${fmtINR(m.deposits)}</td><td class="num text-red">${fmtINR(m.withdrawals)}</td><td class="num"><strong>${fmtINR(m.net)}</strong></td></tr>`).join("") +
      `</tbody></table>`;
    renderPager("drawerPager", { page: 1, totalPages: 1, total: 0, pageSize: 100 });
  } else if (state.drawerMode === "year") {
    wrap.innerHTML = `<table class="data-table"><thead><tr><th>Financial Year</th><th class="num">Txns</th><th class="num">In</th><th class="num">Out</th><th class="num">Net</th></tr></thead><tbody>` +
      p.yearly_breakdown.map((y) => `<tr><td><strong>${esc(y.fy)}</strong></td><td class="num">${y.count}</td><td class="num text-green">${fmtINR(y.deposits)}</td><td class="num text-red">${fmtINR(y.withdrawals)}</td><td class="num"><strong>${fmtINR(y.net)}</strong></td></tr>`).join("") +
      `</tbody></table>`;
    renderPager("drawerPager", { page: 1, totalPages: 1, total: 0, pageSize: 100 });
  } else {
    wrap.innerHTML = `<table class="data-table"><thead><tr><th>Date</th><th>Account</th><th>Channel</th><th class="num">In</th><th class="num">Out</th><th class="num">Party Net</th><th>Particulars</th></tr></thead><tbody>` +
      p.transactions.map((t) => `<tr><td style="white-space:nowrap">${esc(t.date_display)}</td><td>${esc(t.account_label || t.source_file)}</td><td><span class="tag">${esc(t.channel)}</span></td><td class="num text-green">${t.deposit > 0 ? fmtINR(t.deposit) : ""}</td><td class="num text-red">${t.withdrawal > 0 ? fmtINR(t.withdrawal) : ""}</td><td class="num"><strong>${fmtINR(t.running_party_net)}</strong></td><td>${esc(t.particulars)}</td></tr>`).join("") +
      `</tbody></table>`;
    renderPager("drawerPager", {
      page: p.page,
      totalPages: p.total_pages,
      total: p.total,
      pageSize: p.page_size,
      label: "txns",
      onPage: (pg) => openPartyDrawer(state.drawerParty, pg),
    });
  }
}

function closePartyDrawer() {
  state.drawerParty = null;
  state.drawerPartyData = null;
  state.drawerPage = 1;
  document.getElementById("partyDrawer").classList.add("hidden");
  document.getElementById("drawerBackdrop").classList.add("hidden");
}

function openClientModal(mode = "create") {
  state.clientModalMode = mode;
  const isOnboarding = mode === "onboarding";
  const isEdit = mode === "edit";
  document.getElementById("clientModalTitle").textContent =
    isOnboarding ? "Welcome — Create Your First Client Profile" : (isEdit ? "Edit Client Profile" : "Create New Client Profile");
  document.getElementById("btnCloseClientModal").classList.toggle("hidden", isOnboarding);

  if (isEdit && state.data && state.data.client_profile) {
    const p = state.data.client_profile;
    document.getElementById("inpClientName").value = p.name || "";
    document.getElementById("inpClientPan").value = p.pan || "";
    document.getElementById("inpClientGstin").value = p.gstin || "";
    document.getElementById("inpClientAliases").value = (p.holder_aliases || []).join(", ");
    document.getElementById("inpClientHomeBranch").value = p.default_home_branch || "SHILLONG";
  } else {
    document.getElementById("inpClientName").value = "";
    document.getElementById("inpClientPan").value = "";
    document.getElementById("inpClientGstin").value = "";
    document.getElementById("inpClientAliases").value = "";
    document.getElementById("inpClientHomeBranch").value = "SHILLONG";
  }
  document.getElementById("clientModal").classList.remove("hidden");
}

window.toggleStatementExcluded = async function (fileName, excluded) {
  await fetch("/api/files/toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ file_name: fileName, excluded }),
  });
  showToast(excluded ? `Excluded ${fileName}` : `Included ${fileName}`);
  fetchState();
};

window.confirmDeleteUploadedFile = async function (fn) {
  const ok = await askConfirm(
    "Remove Statement?",
    `Remove "${fn}" from this client's workspace? This deletes the uploaded copy and recalculates all totals.`,
    "Remove Statement"
  );
  if (!ok) return;
  await fetch("/api/files/" + encodeURIComponent(fn), { method: "DELETE" });
  showToast("Removed " + fn);
  fetchState();
};

window.confirmDeleteVaultEntry = async function (id, label) {
  const ok = await askConfirm("Forget Saved Password?", `Remove stored password for "${label}" from this client's encrypted vault?`, "Forget Password");
  if (!ok) return;
  await fetch("/api/vault/" + encodeURIComponent(id), { method: "DELETE" });
  showToast("Stored password forgotten");
  fetchState();
};

window.saveAccountHomeBranch = async function (acctNo, btn) {
  const inp = btn.parentElement.querySelector(".acct-hb-inp");
  const branch = inp ? inp.value.trim() : "";
  if (!branch) return;
  await fetch("/api/settings/home-branch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ account_no: acctNo, home_branch: branch }),
  });
  showToast(`Home branch updated for ..${acctNo.slice(-4)}`);
  fetchState();
};

window.jumpToMonth = function (monthKey) {
  state.filter.scope = "month";
  state.filter.month = monthKey;
  switchTab("party-tally");
  fetchState();
};

window.acceptSuggestion = async function (a, b, canonical) {
  await fetch("/api/rules/merge", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sources: [a, b], canonical }),
  });
  showToast(`Merged into "${canonical}"`);
  fetchState();
};

window.dismissSuggestion = async function (a, b) {
  await fetch("/api/rules/dismiss-suggestion", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ a, b }),
  });
  fetchState();
};

window.deleteAlias = async function (raw) {
  await fetch("/api/rules/alias?raw=" + encodeURIComponent(raw), { method: "DELETE" });
  showToast("Alias removed");
  fetchState();
};

window.promptUnlockExisting = function (fileName) {
  state.pendingPasswordAction = { type: "existing", fileName };
  document.getElementById("pwModalMsg").textContent = `"${fileName}" is password-protected. Enter its password to unlock.`;
  document.getElementById("inpPdfPassword").value = "";
  document.getElementById("passwordModal").classList.remove("hidden");
  document.getElementById("inpPdfPassword").focus();
};

window.openEditTxn = function (txnId) {
  const t = state.txnById.get(txnId);
  if (!t) return;
  state.editingTxn = t;
  document.getElementById("editTxnDesc").textContent = `${t.date_display} | ${t.particulars}`;
  document.getElementById("editTxnParty").value = t.party_name;
  document.getElementById("editTxnGroup").value = t.entity_group;
  document.getElementById("editTxnRemark").value = t.remark || "";
  document.getElementById("editTxnApplyAll").checked = false;
  document.getElementById("editTxnModal").classList.remove("hidden");
};

async function savePartyRemark(party, remark) {
  await fetch("/api/party/remark", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ party, remark }),
  });
  showToast("Saved note for " + party);
  fetchState();
}

function switchTab(tabId) {
  state.activeTab = tabId;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === "tab-" + tabId));
  renderActiveTab();
}

async function uploadPdfWithOptionalPassword(file, password = "", savePassword = false, forceDup = false) {
  const fd = new FormData();
  fd.append("file", file);
  if (password) fd.append("password", password);
  if (savePassword) fd.append("save_password", "true");
  if (forceDup) fd.append("force", "true");
  const res = await fetch("/api/upload", { method: "POST", body: fd });
  const data = await res.json();

  if (res.status === 409 && data.duplicate) {
    const keepAnyway = await askConfirm(
      "Duplicate Statement Detected",
      `${data.message} Import anyway as a separate file?`,
      "Import Anyway",
      "btn-primary"
    );
    if (keepAnyway) {
      return uploadPdfWithOptionalPassword(file, password, savePassword, true);
    }
    return false;
  }

  if (res.status === 423 && data.password_required) {
    state.pendingPasswordAction = { type: "upload", file };
    document.getElementById("pwModalMsg").textContent = data.message || `"${file.name}" requires a password.`;
    document.getElementById("inpPdfPassword").value = "";
    document.getElementById("passwordModal").classList.remove("hidden");
    document.getElementById("inpPdfPassword").focus();
    return "waiting_password";
  }

  if (!res.ok) {
    showToast(data.error || "Upload failed");
    return false;
  }
  document.getElementById("passwordModal").classList.add("hidden");
  showToast("Imported " + file.name);
  return true;
}

async function processUploadQueue() {
  const prog = document.getElementById("uploadProgress");
  const total = state.uploadQueue.length;
  let idx = 0;
  try {
    while (state.uploadQueue.length) {
      idx += 1;
      const file = state.uploadQueue[0];
      if (prog) {
        prog.textContent = `Importing ${idx} of ${total}: ${file.name}...`;
        prog.classList.remove("hidden");
      }
      const ext = file.name.split(".").pop().toLowerCase();
      if (ext === "pdf") {
        const outcome = await uploadPdfWithOptionalPassword(file);
        if (outcome === "waiting_password") {
          // Pause queue until password modal submits or closes
          return;
        }
        state.uploadQueue.shift();
      } else {
        state.uploadQueue.shift();
        const fd = new FormData();
        fd.append("file", file);
        const res = await fetch("/api/upload/inspect", { method: "POST", body: fd });
        const info = await res.json();
        if (!res.ok) {
          showToast(info.error || "Could not inspect " + file.name);
        } else {
          openMappingModal(file, info);
        }
      }
    }
  } finally {
    if (prog && !state.uploadQueue.length) {
      prog.classList.add("hidden");
      prog.textContent = "";
    }
  }
  fetchState();
}

function enqueueFiles(fileList) {
  const arr = Array.from(fileList || []);
  if (!arr.length) return;
  state.uploadQueue.push(...arr);
  processUploadQueue();
}

function openMappingModal(file, info) {
  const fields = [
    ["date", "Date Column *"],
    ["particulars", "Particulars / Narration *"],
    ["withdrawal", "Withdrawals / Debit"],
    ["deposit", "Deposits / Credit"],
    ["amount", "Single Amount (if combined)"],
    ["dr_cr", "Dr/Cr Type (if single amount)"],
    ["balance", "Running Balance"],
    ["chq_no", "Cheque / Ref No"],
  ];
  const optsHtml = (selectedIdx) =>
    `<option value="">-- None --</option>` +
    info.headers.map((h, i) => `<option value="${i}" ${selectedIdx === i ? "selected" : ""}>${esc(h || "Col " + (i + 1))}</option>`).join("");

  const body = document.getElementById("mapModalBody");
  body.innerHTML = `
    <p><strong>${esc(file.name)}</strong> (detected header row #${info.header_row_index + 1})</p>
    <div class="two-col" style="margin-bottom:12px">
      ${fields.map(([k, lbl]) => `
        <div><label><strong>${lbl}</strong></label>
        <select class="control map-sel" data-field="${k}" style="width:100%">${optsHtml(info.suggested_mapping[k])}</select></div>
      `).join("")}
    </div>
    <div class="two-col" style="margin-bottom:12px">
      <div><label><strong>Bank Name:</strong></label><input id="inpMapBankName" class="control" value="Imported Statement" style="width:100%;margin-top:4px" /></div>
      <div><label><strong>Account Type:</strong></label>
        <select id="inpMapAcctType" class="control" style="width:100%;margin-top:4px">
          <option value="SAVINGS">Savings</option><option value="CURRENT">Current</option><option value="CC">CC</option><option value="OD">OD</option>
        </select>
      </div>
    </div>
    <div class="modal-actions"><button id="btnConfirmMapImport" class="btn btn-primary">Import Statement</button></div>
  `;
  document.getElementById("mapModal").classList.remove("hidden");

  document.getElementById("btnConfirmMapImport").onclick = async () => {
    const cmap = {};
    body.querySelectorAll(".map-sel").forEach((s) => {
      cmap[s.dataset.field] = s.value === "" ? null : Number(s.value);
    });
    const fd = new FormData();
    fd.append("file", file);
    fd.append("mapping", JSON.stringify({
      header_row_index: info.header_row_index,
      column_map: cmap,
      bank_name: document.getElementById("inpMapBankName").value || "Imported Statement",
      account_type: document.getElementById("inpMapAcctType").value || "UNKNOWN",
    }));
    const res = await fetch("/api/upload", { method: "POST", body: fd });
    const data = await res.json();
    if (!res.ok) return showToast(data.error || "Import failed");
    document.getElementById("mapModal").classList.add("hidden");
    showToast("Imported " + file.name);
    fetchState();
  };
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".tab").forEach((b) => {
    b.addEventListener("click", () => switchTab(b.dataset.tab));
  });

  // Delegated listeners for Party Tally table (attached once)
  const partyTallyBody = document.getElementById("partyTallyBody");
  partyTallyBody.addEventListener("click", (e) => {
    if (e.target.closest("input, button")) return;
    const tr = e.target.closest("tr.clickable");
    if (tr && tr.dataset.party) openPartyDrawer(tr.dataset.party);
  });
  partyTallyBody.addEventListener("change", (e) => {
    if (e.target.classList.contains("party-chk")) {
      if (e.target.checked) state.selectedParties.add(e.target.value);
      else state.selectedParties.delete(e.target.value);
      updateMergeButton();
    } else if (e.target.classList.contains("remark-input")) {
      savePartyRemark(e.target.dataset.party, e.target.value);
    }
  });

  // Client Switcher, Create, Edit & Delete
  document.getElementById("selClient").addEventListener("change", async (e) => {
    const cid = e.target.value;
    if (!cid) return;
    await fetch("/api/clients/select", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ client_id: cid }),
    });
    state.selectedParties.clear();
    state.txnById.clear();
    resetPages();
    closePartyDrawer();
    state.filter = { scope: "all", fy: "", file: "", month: "", date_from: "", date_to: "", bank: "", account_type: "", account_no: "", channel: "", search: "" };
    fetchState();
  });

  document.getElementById("btnNewClient").addEventListener("click", () => openClientModal("create"));
  document.getElementById("btnEditClient").addEventListener("click", () => openClientModal("edit"));

  document.getElementById("btnSaveClient").addEventListener("click", async () => {
    const name = document.getElementById("inpClientName").value.trim();
    if (!name) return showToast("Client name is required");
    const payload = {
      name,
      pan: document.getElementById("inpClientPan").value,
      gstin: document.getElementById("inpClientGstin").value,
      holder_aliases: document.getElementById("inpClientAliases").value,
      default_home_branch: document.getElementById("inpClientHomeBranch").value || "SHILLONG",
    };
    const isEdit = state.clientModalMode === "edit" && state.data && state.data.active_client_id;
    const url = isEdit ? `/api/clients/${encodeURIComponent(state.data.active_client_id)}` : "/api/clients";
    const res = await fetch(url, {
      method: isEdit ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) return showToast("Failed to save client");
    document.getElementById("clientModal").classList.add("hidden");
    showToast(isEdit ? "Updated client profile" : "Created workspace for " + name);
    await fetchState();
    if (!isEdit) switchTab("rules-import");
  });

  document.getElementById("btnDeleteClient").addEventListener("click", () => {
    if (!state.data || !state.data.client_profile || !state.data.client_profile.name) return;
    const cname = state.data.client_profile.name;
    document.getElementById("delClientWarn").textContent =
      `This will permanently delete "${cname}", its uploaded statements, alias rules, and saved password vault. Type "${cname}" below to confirm.`;
    const inp = document.getElementById("inpConfirmClientName");
    const btn = document.getElementById("btnConfirmDeleteClient");
    inp.value = "";
    btn.disabled = true;
    inp.oninput = () => { btn.disabled = inp.value.trim() !== cname; };
    document.getElementById("deleteClientModal").classList.remove("hidden");
    inp.focus();
  });

  document.getElementById("btnConfirmDeleteClient").addEventListener("click", async () => {
    const cid = state.data && state.data.active_client_id;
    if (!cid) return;
    await fetch(`/api/clients/${encodeURIComponent(cid)}`, { method: "DELETE" });
    document.getElementById("deleteClientModal").classList.add("hidden");
    closePartyDrawer();
    showToast("Client workspace deleted");
    fetchState();
  });

  // PDF Password Submit
  document.getElementById("btnSubmitPdfPassword").addEventListener("click", async () => {
    const pw = document.getElementById("inpPdfPassword").value;
    const savePw = document.getElementById("chkSavePdfPassword").checked;
    const act = state.pendingPasswordAction;
    if (!act || !pw) return;
    if (act.type === "upload") {
      const outcome = await uploadPdfWithOptionalPassword(act.file, pw, savePw);
      if (outcome !== "waiting_password") {
        state.uploadQueue.shift();
        await processUploadQueue();
      }
    } else if (act.type === "existing") {
      const res = await fetch("/api/files/unlock", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file_name: act.fileName, password: pw, save_password: savePw }),
      });
      if (!res.ok) return showToast("Incorrect password. Please try again.");
      document.getElementById("passwordModal").classList.add("hidden");
      showToast("Unlocked " + act.fileName);
      fetchState();
    }
  });

  // Scope & Filter controls
  document.querySelectorAll(".scope-pill").forEach((b) => {
    b.addEventListener("click", () => { state.filter.scope = b.dataset.scope; resetPages(); fetchState(); });
  });
  document.getElementById("selFy").addEventListener("change", (e) => { state.filter.fy = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selFile").addEventListener("change", (e) => { state.filter.file = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selMonth").addEventListener("change", (e) => { state.filter.month = e.target.value; resetPages(); fetchState(); });
  document.getElementById("inpFrom").addEventListener("change", (e) => { state.filter.date_from = e.target.value; resetPages(); fetchState(); });
  document.getElementById("inpTo").addEventListener("change", (e) => { state.filter.date_to = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selBank").addEventListener("change", (e) => { state.filter.bank = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selAcctType").addEventListener("change", (e) => { state.filter.account_type = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selAccount").addEventListener("change", (e) => { state.filter.account_no = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selChannel").addEventListener("change", (e) => { state.filter.channel = e.target.value; resetPages(); fetchState(); });

  let searchTimer = null;
  document.getElementById("inpSearch").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { state.filter.search = e.target.value; resetPages(); fetchState(); }, 220);
  });

  document.getElementById("btnResetFilters").addEventListener("click", () => {
    state.filter = { scope: "all", fy: "", file: "", month: "", date_from: "", date_to: "", bank: "", account_type: "", account_no: "", channel: "", search: "" };
    document.getElementById("inpSearch").value = "";
    resetPages();
    fetchState();
  });

  // Party Tally filters & sorting
  document.querySelectorAll("[data-pfilter]").forEach((b) => {
    b.addEventListener("click", () => {
      state.partyFilter = b.dataset.pfilter;
      state.partyPage = 1;
      document.querySelectorAll("[data-pfilter]").forEach((x) => x.classList.toggle("active", x === b));
      renderPartyTally();
    });
  });
  document.querySelectorAll("[data-ycfilter]").forEach((b) => {
    b.addEventListener("click", () => {
      state.ycFilter = b.dataset.ycfilter;
      state.yearlyPage = 1;
      document.querySelectorAll("[data-ycfilter]").forEach((x) => x.classList.toggle("active", x === b));
      renderYearlyComparison();
    });
  });
  document.querySelectorAll("th.sortable").forEach((th) => {
    th.addEventListener("click", () => {
      const k = th.dataset.sort;
      if (state.partySort.key === k) state.partySort.dir *= -1;
      else { state.partySort.key = k; state.partySort.dir = k === "party_name" ? 1 : -1; }
      state.partyPage = 1;
      renderPartyTally();
    });
  });

  document.getElementById("chkAllParties").addEventListener("change", (e) => {
    document.querySelectorAll(".party-chk").forEach((c) => {
      c.checked = e.target.checked;
      if (c.checked) state.selectedParties.add(c.value);
      else state.selectedParties.delete(c.value);
    });
    updateMergeButton();
  });

  document.getElementById("btnMergeSelected").addEventListener("click", () => {
    const arr = Array.from(state.selectedParties);
    document.getElementById("mergeSourcesList").innerHTML = arr.map((x) => `<li>${esc(x)}</li>`).join("");
    document.getElementById("inpMergeCanonical").value = arr[0] || "";
    document.getElementById("mergeModal").classList.remove("hidden");
  });

  document.getElementById("btnConfirmMerge").addEventListener("click", async () => {
    const canonical = document.getElementById("inpMergeCanonical").value.trim();
    if (!canonical) return;
    await fetch("/api/rules/merge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sources: Array.from(state.selectedParties), canonical }),
    });
    state.selectedParties.clear();
    document.getElementById("mergeModal").classList.add("hidden");
    showToast(`Merged into "${canonical}"`);
    fetchState();
  });

  // Drawer + Backdrop
  document.getElementById("btnCloseDrawer").addEventListener("click", closePartyDrawer);
  document.getElementById("drawerBackdrop").addEventListener("click", closePartyDrawer);
  document.getElementById("btnSaveDrawerRemark").addEventListener("click", () => {
    if (state.drawerParty) savePartyRemark(state.drawerParty, document.getElementById("drawerRemarkInput").value);
  });
  document.querySelectorAll("[data-dmode]").forEach((b) => {
    b.addEventListener("click", () => {
      state.drawerMode = b.dataset.dmode;
      document.querySelectorAll("[data-dmode]").forEach((x) => x.classList.toggle("active", x === b));
      if (state.drawerPartyData) renderDrawerBody(state.drawerPartyData);
    });
  });
  document.getElementById("btnExportPartyPdf").addEventListener("click", () => {
    if (!state.drawerParty) return;
    const grp = state.drawerMode === "month" ? "month" : (state.drawerMode === "year" ? "year" : "none");
    window.location.href = `/api/export/party?party=${encodeURIComponent(state.drawerParty)}&format=pdf&group_by=${grp}&` + buildFilterQuery();
  });
  document.getElementById("btnExportPartyXlsx").addEventListener("click", () => {
    if (!state.drawerParty) return;
    const grp = state.drawerMode === "month" ? "month" : (state.drawerMode === "year" ? "year" : "none");
    window.location.href = `/api/export/party?party=${encodeURIComponent(state.drawerParty)}&format=xlsx&group_by=${grp}&` + buildFilterQuery();
  });
  document.getElementById("btnExportPartyCsv").addEventListener("click", () => {
    if (!state.drawerParty) return;
    const grp = state.drawerMode === "month" ? "month" : (state.drawerMode === "year" ? "year" : "none");
    window.location.href = `/api/export/party?party=${encodeURIComponent(state.drawerParty)}&format=csv&group_by=${grp}&` + buildFilterQuery();
  });

  document.getElementById("btnSaveHomeBranch").addEventListener("click", async () => {
    const branch = document.getElementById("inpHomeBranch").value.trim();
    if (!branch) return;
    await fetch("/api/settings/home-branch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ home_branch: branch }),
    });
    showToast("Default Home Branch set to " + branch.toUpperCase());
    fetchState();
  });

  // Export dropdown
  document.getElementById("btnExportMenu").addEventListener("click", (e) => {
    e.stopPropagation();
    document.getElementById("exportDropdown").classList.toggle("hidden");
  });
  document.addEventListener("click", () => document.getElementById("exportDropdown").classList.add("hidden"));
  document.getElementById("dlPdfFull").addEventListener("click", (e) => {
    e.preventDefault();
    window.location.href = "/api/export/pdf?" + buildFilterQuery();
  });
  document.getElementById("dlExcelFull").addEventListener("click", (e) => {
    e.preventDefault();
    window.location.href = "/api/export/excel?" + buildFilterQuery();
  });
  document.querySelectorAll(".dl-csv").forEach((a) => {
    a.addEventListener("click", (e) => {
      e.preventDefault();
      window.location.href = `/api/export/csv?dataset=${a.dataset.csv}&` + buildFilterQuery();
    });
  });

  // Verification modal
  document.getElementById("btnVerifyBadge").addEventListener("click", () => {
    const stmts = state.data.statements;
    document.getElementById("verifyModalBody").innerHTML = stmts.map((s) => `
      <div class="card" style="margin-bottom:12px">
        <h4>${esc(s.source_file)} (${esc(s.account_label || s.bank_name)}) — <span class="${s.is_excluded ? "hint" : (s.is_verified ? "text-green" : "text-red")}">${s.is_excluded ? "EXCLUDED" : (s.is_verified ? "100% VERIFIED" : "MISMATCH")}</span></h4>
        <p class="hint">${esc(s.verification_mode)} • ${s.txn_count} txns • Withdrawals: ${fmtINR(s.computed_withdrawals)} (Printed: ${fmtINR(s.expected_withdrawals)}) • Deposits: ${fmtINR(s.computed_deposits)} (Printed: ${fmtINR(s.expected_deposits)}) • Closing: ${fmtINR(s.closing_balance)}</p>
        ${s.balance_errors && s.balance_errors.length ? `<div class="suggestions-banner" style="background:var(--red-bg);border-color:var(--red-border);color:var(--red);margin:8px 0"><strong>Balance Mismatch Details:</strong><ul style="margin:4px 0 0;padding-left:18px">${s.balance_errors.slice(0, 10).map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>` : ""}
        ${s.page_checks.length ? `<table class="data-table"><thead><tr><th>Page</th><th class="num">Computed W</th><th class="num">Printed W</th><th class="num">Computed D</th><th class="num">Printed D</th><th class="num">Closing Bal</th><th>Status</th></tr></thead><tbody>` +
          s.page_checks.map((pc) => `<tr><td>Page ${pc.page_no}</td><td class="num">${fmtINR(pc.computed_w)}</td><td class="num">${fmtINR(pc.expected_w)}</td><td class="num">${fmtINR(pc.computed_d)}</td><td class="num">${fmtINR(pc.expected_d)}</td><td class="num">${fmtINR(pc.closing_balance)}</td><td><span class="tag ${pc.ok ? "status-tallied" : "status-paid"}">${pc.ok ? "OK" : "FAIL"}</span></td></tr>`).join("") +
          `</tbody></table>` : ""}
      </div>
    `).join("") || `<p class="hint">No statements loaded yet.</p>`;
    document.getElementById("verifyModal").classList.remove("hidden");
  });

  document.getElementById("btnSaveTxnOverride").addEventListener("click", async () => {
    const t = state.editingTxn;
    if (!t) return;
    await fetch("/api/transaction/override", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        txn_id: t.txn_id,
        raw_party: t.raw_party,
        party_name: document.getElementById("editTxnParty").value,
        entity_group: document.getElementById("editTxnGroup").value,
        remark: document.getElementById("editTxnRemark").value,
        apply_to_all_raw: document.getElementById("editTxnApplyAll").checked,
      }),
    });
    document.getElementById("editTxnModal").classList.add("hidden");
    showToast("Saved transaction override");
    fetchState();
  });

  // Multi-file Drag & Drop + File Picker
  document.getElementById("btnOpenUpload").addEventListener("click", () => switchTab("rules-import"));
  document.getElementById("btnTriggerUpload").addEventListener("click", () => document.getElementById("fileInput").click());
  document.getElementById("fileInput").addEventListener("change", (e) => {
    enqueueFiles(e.target.files);
    e.target.value = "";
  });

  const dropZone = document.getElementById("dropZone");
  dropZone.addEventListener("dragover", (e) => { e.preventDefault(); dropZone.classList.add("drag-over"); });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("drag-over"));
  dropZone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropZone.classList.remove("drag-over");
    enqueueFiles(e.dataTransfer.files);
  });

  document.querySelectorAll(".modal-close").forEach((b) => {
    b.addEventListener("click", () => {
      const m = b.closest(".modal");
      if (m && m.id === "passwordModal") state.uploadQueue = [];
      if (m) m.classList.add("hidden");
    });
  });

  // Keyboard shortcuts: Esc closes drawer/modals, '/' focuses Search
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.querySelectorAll(".modal:not(.hidden)").forEach((m) => {
        if (m.id === "clientModal" && state.data && state.data.needs_onboarding) return;
        m.classList.add("hidden");
      });
      closePartyDrawer();
    } else if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
      e.preventDefault();
      document.getElementById("inpSearch").focus();
    }
  });

  fetchState();
});
