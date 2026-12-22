"use strict";

function defaultFilterState() {
  return {
    scope: "all",
    fy: "",
    file: "",
    month: "",
    date_from: "",
    date_to: "",
    bank: "",
    account_type: "",
    account_no: "",
    account_keys: [],
    channel: "",
    search: "",
    exclude_self: false,
    party_mode: "",
    include_categories: [],
    exclude_categories: [],
    amount_field: "any",
    amount_op: "",
    amount_val: "",
    amount_max: "",
    party_name: "",
  };
}

const state = {
  data: null,
  filter: defaultFilterState(),
  partyFilter: "ALL",
  partyStatusFilter: "",
  ycFilter: "ALL",
  txnFilter: "ALL",
  partyQuickSearch: "",
  partySort: { key: "volume", dir: -1 },
  selectedParties: new Set(),
  catMgrSearch: "",
  fmMode: "exclude",
  fmSelectedCats: new Set(),
  fmCatSearch: "",
  fmSelectedAccts: new Set(),
  fmAcctSearch: "",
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
  editingTxnOrig: null,
  addTxnRows: [],
  manualStmtEditing: null,
  manualStmtRows: [],
  clientModalMode: "create",
  pendingPasswordAction: null,
  uploadQueue: [],
  uploadBatchTotal: 0,
  uploadBatchDone: 0,
  uploadCancelled: false,
  uploadAbortController: null,
  isUploading: false,
  clientSwitchSeq: 0,
  isSwitchingClient: false,
  clientsSignature: "",
  activeFetchController: null,
  txnFetchControllers: new Set(),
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

function fmtBalText(val, balType) {
  if (val === null || val === undefined || val === "") return "—";
  const num = Number(val);
  if (Number.isNaN(num)) return "—";
  if (Math.abs(num) < 0.005) return "₹0.00";
  const bt = (balType ? String(balType) : (num < 0 ? "Dr" : "Cr")).toUpperCase();
  const absTxt = Math.abs(num).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `₹${absTxt} ${bt === "DR" ? "DR" : "CR"}`;
}

function fmtBalHtml(val, balType) {
  if (val === null || val === undefined || val === "") return "—";
  const num = Number(val);
  if (Number.isNaN(num)) return "—";
  if (Math.abs(num) < 0.005) return "₹0.00";
  const bt = (balType ? String(balType) : (num < 0 ? "Dr" : "Cr")).toUpperCase();
  const isDr = bt === "DR";
  const absTxt = Math.abs(num).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `₹${absTxt}<span class="bal-type ${isDr ? "bal-dr" : "bal-cr"}">${isDr ? "DR" : "CR"}</span>`;
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showToast(msg, undoFn = null) {
  const el = document.getElementById("toast");
  if (!el) return;
  if (undoFn) {
    el.innerHTML = `<span>${esc(msg)}</span><button type="button" class="toast-undo" id="toastUndoBtn">Undo</button>`;
    const ub = document.getElementById("toastUndoBtn");
    if (ub) {
      ub.onclick = async () => {
        el.classList.add("hidden");
        await undoFn();
      };
    }
  } else {
    el.textContent = msg;
  }
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), undoFn ? 5500 : 3200);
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

    let settled = false;
    const cleanup = (val) => {
      if (settled) return;
      settled = true;
      modal.classList.add("hidden");
      okBtn.onclick = null;
      modal._onDismiss = null;
      resolve(val);
    };
    modal._onDismiss = () => cleanup(false);
    okBtn.onclick = () => cleanup(true);
    modal.querySelectorAll(".modal-close").forEach((b) => {
      b.onclick = () => cleanup(false);
    });
  });
}

async function downloadViaFetch(url, fallbackFilename = "LedgerLens_Export") {
  try {
    const res = await fetch(url, { cache: "no-store" });
    if (!res.ok) {
      let errMsg = `Export failed (HTTP ${res.status})`;
      const ct = res.headers.get("Content-Type") || "";
      if (ct.includes("application/json")) {
        const errJson = await res.json().catch(() => null);
        if (errJson && errJson.error) errMsg = errJson.error;
      } else {
        const errTxt = (await res.text().catch(() => "")).trim();
        if (errTxt) errMsg = errTxt.slice(0, 200);
      }
      showToast(errMsg);
      return false;
    }
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename="([^"]+)"/);
    const filename = m ? m[1] : fallbackFilename;
    const objUrl = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = objUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
    return true;
  } catch (err) {
    showToast("Export error: " + ((err && err.message) || "network error"));
    return false;
  }
}

function getAllCategories() {
  return (state.data && Array.isArray(state.data.categories) && state.data.categories) || [];
}

function getCatMeta(code) {
  const cUp = String(code || "").toUpperCase();
  return getAllCategories().find((c) => c.code === cUp) || { code: cUp, label: cUp, color: "#64748b", is_builtin: false, include_in_party_tally: true };
}

function buildCategoryOptionsHtml(selectedCode, { includeAuto = false, autoLabel = "Auto-detect from Particulars" } = {}) {
  const cats = getAllCategories();
  const selUp = String(selectedCode || "").toUpperCase();
  let html = includeAuto ? `<option value="">${esc(autoLabel)}</option>` : "";
  html += cats.map((c) => `<option value="${esc(c.code)}" ${c.code === selUp ? "selected" : ""}>${esc(c.label)}</option>`).join("");
  return html;
}

function syncCategoryDropdowns() {
  const editSel = document.getElementById("editTxnGroup");
  if (editSel) {
    const cur = editSel.value;
    editSel.innerHTML = buildCategoryOptionsHtml(cur || "THIRD_PARTY");
  }
  const addSel = document.getElementById("addTxnGroup");
  if (addSel) {
    const cur = addSel.value;
    addSel.innerHTML = buildCategoryOptionsHtml(cur, { includeAuto: true });
  }
  const bulkSel = document.getElementById("selBulkCategory");
  if (bulkSel) {
    const cur = bulkSel.value || "THIRD_PARTY";
    bulkSel.innerHTML = buildCategoryOptionsHtml(cur);
  }
  const drawerSel = document.getElementById("drawerCategorySelect");
  if (drawerSel && state.drawerPartyData) {
    drawerSel.innerHTML = buildCategoryOptionsHtml(state.drawerPartyData.entity_group);
  }
}

function countActiveAdvancedFilters() {
  const f = state.filter;
  let n = 0;
  if (f.date_from || f.date_to) n += 1;
  if (f.account_keys && f.account_keys.length) n += f.account_keys.length;
  if (f.exclude_self) n += 1;
  if (f.party_mode && f.party_mode !== "ALL") n += 1;
  if (f.include_categories && f.include_categories.length) n += f.include_categories.length;
  if (f.exclude_categories && f.exclude_categories.length) n += f.exclude_categories.length;
  if (f.amount_op && ((f.amount_op === "between" && (f.amount_val || f.amount_max)) || (f.amount_op !== "between" && f.amount_val))) n += 1;
  if (f.party_name) n += 1;
  return n;
}

function buildFilterQuery() {
  const f = state.filter;
  const p = new URLSearchParams();
  p.set("scope", f.scope);
  if (f.fy) p.set("fy", f.fy);
  if (f.file) p.set("file", f.file);
  if (f.month) p.set("month", f.month);
  if (f.date_from) p.set("date_from", f.date_from);
  if (f.date_to) p.set("date_to", f.date_to);
  if (f.bank) p.set("bank", f.bank);
  if (f.account_type) p.set("account_type", f.account_type);
  if (f.account_no) p.set("account_no", f.account_no);
  if (f.account_keys && f.account_keys.length) p.set("account_keys", f.account_keys.join(","));
  if (f.channel) p.set("channel", f.channel);
  if (f.search) p.set("search", f.search);
  if (f.exclude_self) p.set("exclude_self", "1");
  if (f.party_mode && f.party_mode !== "ALL") p.set("party_mode", f.party_mode);
  if (f.include_categories && f.include_categories.length) p.set("include_categories", f.include_categories.join(","));
  if (f.exclude_categories && f.exclude_categories.length) p.set("exclude_categories", f.exclude_categories.join(","));
  if (f.amount_op && (f.amount_val !== "" || f.amount_max !== "")) {
    p.set("amount_field", f.amount_field || "any");
    p.set("amount_op", f.amount_op);
    if (f.amount_val !== "") p.set("amount_val", f.amount_val);
    if (f.amount_max !== "") p.set("amount_max", f.amount_max);
  }
  if (f.party_name) p.set("party_name", f.party_name);
  return p.toString();
}

function applyStatePayload(payload) {
  state.data = payload;
  renderAll();
}

function abortInFlightFetches() {
  if (state.activeFetchController) {
    try { state.activeFetchController.abort(); } catch (_) {}
    state.activeFetchController = null;
  }
  state.txnFetchControllers.forEach((ctrl) => {
    try { ctrl.abort(); } catch (_) {}
  });
  state.txnFetchControllers.clear();
}

async function fetchState() {
  const seq = state.clientSwitchSeq;
  if (state.activeFetchController) {
    try { state.activeFetchController.abort(); } catch (_) {}
  }
  const ctrl = new AbortController();
  state.activeFetchController = ctrl;
  try {
    const qs = buildFilterQuery();
    const res = await fetch("/api/state?" + qs, { cache: "no-store", signal: ctrl.signal });
    const data = await res.json();
    if (!res.ok) {
      throw new Error((data && data.error) || `HTTP ${res.status}`);
    }
    if (seq !== state.clientSwitchSeq) return;
    applyStatePayload(data);
  } catch (err) {
    if (err && err.name === "AbortError") return;
    showToast("Failed to load workspace state: " + ((err && err.message) || "error"));
  } finally {
    if (state.activeFetchController === ctrl) {
      state.activeFetchController = null;
    }
  }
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
  const clientsSig = clients.map((c) => `${c.id}\0${c.name || ""}\0${c.pan || ""}`).join("\n");
  if (clientsSig !== state.clientsSignature || !selClient.options.length) {
    state.clientsSignature = clientsSig;
    selClient.innerHTML = clients.map(
      (c) => `<option value="${esc(c.id)}">${esc(c.name)}${c.pan ? " (" + esc(c.pan) + ")" : ""}</option>`
    ).join("") || `<option value="">No Clients Yet</option>`;
  }
  selClient.value = state.data.active_client_id || "";
  selClient.disabled = state.isSwitchingClient || !clients.length;

  const hasActiveClient = Boolean(clients.length && state.data.active_client_id);
  document.getElementById("btnEditClient").disabled = !hasActiveClient;
  document.getElementById("btnDeleteClient").disabled = !hasActiveClient;
  const backupClientLbl = document.getElementById("backupActiveClientLabel");
  if (backupClientLbl) {
    backupClientLbl.textContent = (state.data.client_profile && state.data.client_profile.name) || "None selected";
  }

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

  selAccount.innerHTML = `<option value="">All Accounts</option>` + opts.accounts.map((a) => {
    const val = a.account_no || a.account_key || "";
    return `<option value="${esc(val)}" data-is-key="${a.account_no ? "0" : "1"}">${esc(a.account_label)}</option>`;
  }).join("");
  if (state.filter.account_no) {
    selAccount.value = state.filter.account_no;
  } else if (state.filter.account_keys && state.filter.account_keys.length === 1) {
    const onlyKey = state.filter.account_keys[0];
    const matchOpt = Array.from(selAccount.options).find((o) => o.value === onlyKey);
    selAccount.value = matchOpt ? onlyKey : "";
  } else {
    selAccount.value = "";
  }

  selChannel.innerHTML = `<option value="">All Channels</option>` + opts.channels.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  selChannel.value = state.filter.channel;

  selFy.classList.toggle("hidden", state.filter.scope !== "fy");
  selFile.classList.toggle("hidden", state.filter.scope !== "file");
  selMonth.classList.toggle("hidden", state.filter.scope !== "month");
  rangeDiv.classList.toggle("hidden", state.filter.scope !== "range");

  if (state.filter.scope === "fy" && !state.filter.fy && selFy.value) state.filter.fy = selFy.value;
  if (state.filter.scope === "file" && !state.filter.file && selFile.value) state.filter.file = selFile.value;
  if (state.filter.scope === "month" && !state.filter.month && selMonth.value) state.filter.month = selMonth.value;

  const chkExcl = document.getElementById("chkExcludeSelf");
  if (chkExcl) chkExcl.checked = Boolean(state.filter.exclude_self);

  const fFrom = document.getElementById("inpFrom");
  const fTo = document.getElementById("inpTo");
  if (fFrom) fFrom.value = state.filter.date_from || "";
  if (fTo) fTo.value = state.filter.date_to || "";
  const pFrom = document.getElementById("inpPartyDateFrom");
  const pTo = document.getElementById("inpPartyDateTo");
  if (pFrom) pFrom.value = state.filter.date_from || "";
  if (pTo) pTo.value = state.filter.date_to || "";
  const tFrom = document.getElementById("inpTxnDateFrom");
  const tTo = document.getElementById("inpTxnDateTo");
  if (tFrom) tFrom.value = state.filter.date_from || "";
  if (tTo) tTo.value = state.filter.date_to || "";

  const hasDates = Boolean(state.filter.date_from || state.filter.date_to);
  const clrPD = document.getElementById("btnClearPartyDates");
  if (clrPD) clrPD.classList.toggle("hidden", !hasDates);
  const clrTD = document.getElementById("btnClearTxnDates");
  if (clrTD) clrTD.classList.toggle("hidden", !hasDates);

  const cnt = countActiveAdvancedFilters();
  ["filterActiveCount", "partyFilterCount", "txnsFilterCount"].forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = String(cnt);
    el.classList.toggle("hidden", cnt === 0);
  });

  document.querySelectorAll(".scope-pill").forEach((b) => {
    if (!b.dataset.scope) return;
    b.classList.toggle("active", b.dataset.scope === state.filter.scope);
  });
}

function renderActiveFilterChips() {
  const strip = document.getElementById("activeFilterChips");
  if (!strip) return;
  const f = state.filter;
  const chips = [];
  if (f.date_from || f.date_to) {
    chips.push({ label: `Date: ${f.date_from || "start"} → ${f.date_to || "end"}`, kind: "date" });
  }
  if (f.account_keys && f.account_keys.length) {
    const avail = (state.data && state.data.kpis && state.data.kpis.available_account_summaries) || [];
    const lblMap = new Map(avail.map((a) => [a.account_key, a.account_label]));
    f.account_keys.forEach((ak) => {
      chips.push({ label: `A/C: ${lblMap.get(ak) || ak}`, kind: "acct_key", value: ak });
    });
  }
  if (f.party_mode && f.party_mode !== "ALL") {
    chips.push({ label: `Category: ${getCatMeta(f.party_mode).label}`, kind: "party_mode" });
  }
  if (f.exclude_self) {
    chips.push({ label: `Excl: ${getCatMeta("SELF_OWN").label}`, kind: "exclude_self", excl: true });
  }
  (f.include_categories || []).forEach((code) => {
    chips.push({ label: `Incl: ${getCatMeta(code).label}`, kind: "inc_cat", value: code });
  });
  (f.exclude_categories || []).forEach((code) => {
    chips.push({ label: `Excl: ${getCatMeta(code).label}`, kind: "exc_cat", value: code, excl: true });
  });
  if (f.amount_op && (f.amount_val !== "" || f.amount_max !== "")) {
    const opMap = { eq: "=", gte: "≥", lte: "≤", gt: ">", lt: "<", between: "between" };
    const fld = { withdrawal: "Withdrawal", deposit: "Deposit" }[f.amount_field] || "Amount";
    const lbl = f.amount_op === "between"
      ? `${fld}: ₹${f.amount_val || "0"} – ₹${f.amount_max || "∞"}`
      : `${fld} ${opMap[f.amount_op] || f.amount_op} ₹${f.amount_val}`;
    chips.push({ label: lbl, kind: "amount" });
  }
  if (f.party_name) {
    chips.push({ label: `Party: "${f.party_name}"`, kind: "party_name" });
  }
  if (!chips.length) {
    strip.classList.add("hidden");
    strip.innerHTML = "";
    return;
  }
  strip.classList.remove("hidden");
  strip.innerHTML = `<span class="hint" style="font-weight:700">Active Filters:</span>` +
    chips.map((c, idx) => `<span class="filter-chip ${c.excl ? "filter-chip-excl" : ""}">${esc(c.label)}<button type="button" data-rmchip="${idx}" title="Remove filter">✕</button></span>`).join("") +
    `<button type="button" class="btn btn-ghost btn-xs" id="btnChipsClearAll">Clear All</button>`;
  strip.querySelectorAll("[data-rmchip]").forEach((btn) => {
    btn.onclick = () => {
      const c = chips[Number(btn.dataset.rmchip)];
      if (!c) return;
      if (c.kind === "date") { f.date_from = ""; f.date_to = ""; }
      else if (c.kind === "acct_key") { f.account_keys = (f.account_keys || []).filter((x) => x !== c.value); }
      else if (c.kind === "party_mode") { f.party_mode = ""; state.partyFilter = "ALL"; state.ycFilter = "ALL"; }
      else if (c.kind === "exclude_self") { f.exclude_self = false; }
      else if (c.kind === "inc_cat") { f.include_categories = f.include_categories.filter((x) => x !== c.value); }
      else if (c.kind === "exc_cat") { f.exclude_categories = f.exclude_categories.filter((x) => x !== c.value); }
      else if (c.kind === "amount") { f.amount_op = ""; f.amount_val = ""; f.amount_max = ""; }
      else if (c.kind === "party_name") { f.party_name = ""; }
      resetPages();
      fetchState();
    };
  });
  const clrAll = document.getElementById("btnChipsClearAll");
  if (clrAll) {
    clrAll.onclick = () => {
      state.filter = defaultFilterState();
      state.partyFilter = "ALL";
      state.partyStatusFilter = "";
      state.ycFilter = "ALL";
      state.txnFilter = "ALL";
      const s = document.getElementById("inpSearch");
      if (s) s.value = "";
      resetPages();
      fetchState();
    };
  }
}

function updateTxnFilterPills(mismatchCount, editedCount, duplicateCount) {
  const mBtn = document.getElementById("pillTxnMismatch");
  const eBtn = document.getElementById("pillTxnEdited");
  const dBtn = document.getElementById("pillTxnDuplicates");
  if (mBtn) mBtn.textContent = `Mismatches Only (${mismatchCount ?? 0})`;
  if (eBtn) eBtn.textContent = `Manually Edited (${editedCount ?? 0})`;
  if (dBtn) dBtn.textContent = `Suppressed Duplicates (${duplicateCount ?? (state.data && state.data.suppressed_duplicate_total) ?? 0})`;
  document.querySelectorAll("[data-txnfilter]").forEach((b) => {
    b.classList.toggle("active", b.dataset.txnfilter === state.txnFilter);
  });
}

function renderAll() {
  if (!state.data) return;
  syncFilterControls();
  syncCategoryDropdowns();
  renderActiveFilterChips();

  const d = state.data;
  if (d.app_version) {
    const vb = document.getElementById("appVersionBadge");
    if (vb) vb.textContent = "v" + d.app_version;
    document.title = `LedgerLens v${d.app_version} — Transaction Cleaner & Party Reconciliation`;
  }
  if (d.needs_onboarding) {
    const pm = document.getElementById("pickClientModal");
    if (pm) pm.classList.add("hidden");
    openClientModal("onboarding");
  } else if (d.pick_client_required) {
    openPickClientModal(d);
  } else {
    const pm = document.getElementById("pickClientModal");
    if (pm) pm.classList.add("hidden");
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
  const scopeTot = d.scope_transaction_total;
  const txnNote = (scopeTot && scopeTot !== k.txn_count)
    ? `${k.txn_count} of ${scopeTot} transactions`
    : `${k.txn_count} transactions`;
  document.getElementById("kpiDeposits").textContent = fmtINR(k.total_deposits);
  document.getElementById("kpiWithdrawals").textContent = fmtINR(k.total_withdrawals);
  document.getElementById("kpiTxns").textContent = txnNote;
  document.getElementById("kpiNet").textContent = `Net: ${fmtINR(k.net_flow)}`;
  document.getElementById("kpiHomeBranchName").textContent = d.cash_summary.home_branch;
  document.getElementById("kpiCashHome").textContent = fmtINR(k.cash_home_total);
  document.getElementById("kpiCashHomeCount").textContent = `${d.cash_summary.home_count} deposits`;
  document.getElementById("kpiCashOther").textContent = fmtINR(k.cash_other_total);
  document.getElementById("kpiCashOtherCount").textContent = `${d.cash_summary.other_count} deposits`;
  const allPartiesShown = (d.party_tallies || []).length;
  const unbalShown = (d.party_tallies || []).filter((p) => p.status !== "Tallied").length;
  document.getElementById("kpiParties").textContent = allPartiesShown;
  document.getElementById("kpiUnbalanced").textContent = `${unbalShown} with net difference`;

  updateTxnFilterPills(d.mismatch_total, d.edited_total, d.suppressed_duplicate_total);
  renderAccountSplitStrip(k);
  renderAuditStrip();
  renderActiveTab();

  const cm = document.getElementById("categoryModal");
  if (cm && !cm.classList.contains("hidden")) {
    renderCategoryManager("modalCategoryManagerHost");
  }

  if (state.drawerParty) {
    const updated = d.party_tallies.find((p) => p.party_name === state.drawerParty);
    if (updated) openPartyDrawer(updated.party_name, state.drawerPage);
    else closePartyDrawer();
  }
}

function toggleAccountChip(accountKey) {
  if (!accountKey) return;
  const cur = new Set(state.filter.account_keys || []);
  if (cur.has(accountKey)) cur.delete(accountKey);
  else cur.add(accountKey);
  state.filter.account_keys = Array.from(cur);
  if (state.filter.account_keys.length) {
    state.filter.account_no = "";
  }
  resetPages();
  fetchState();
}

function renderAccountSplitStrip(k) {
  const strip = document.getElementById("accountSplitStrip");
  if (!strip) return;
  const availAccts = (k && k.available_account_summaries) || (k && k.account_summaries) || [];
  const hasCredit = Boolean(k && (k.available_has_credit_accounts || k.has_credit_accounts));
  if (!k || (!hasCredit && availAccts.length < 2)) {
    strip.classList.add("hidden");
    strip.innerHTML = "";
    return;
  }
  const ba = k.bank_accounts || {};
  const ca = k.credit_accounts || {};
  const selSet = new Set(state.filter.account_keys || []);
  const hasSel = selSet.size > 0;
  const bankAccts = availAccts.filter((a) => !a.is_credit_facility);
  const creditAccts = availAccts.filter((a) => a.is_credit_facility);

  const renderChips = (list) => list.map((a) => {
    const key = a.account_key || a.account_no || a.account_label;
    const isSel = selSet.has(key);
    const cls = hasSel ? (isSel ? "acct-chip acct-chip-active" : "acct-chip acct-chip-dim") : "acct-chip";
    return `<button type="button" class="${cls}" data-acct-chip="${esc(key)}" title="Click to toggle ${esc(a.account_label)} (In: ${fmtINR(a.deposits)} | Out: ${fmtINR(a.withdrawals)})">${isSel ? "✓ " : ""}${esc(a.account_label)}: ${fmtBalText(a.closing_balance, a.closing_balance_type)}</button>`;
  }).join("");

  const clearBtn = hasSel
    ? `<button type="button" class="acct-chip acct-chip-clear" data-acct-clear="1" title="Show all accounts">Clear (${selSet.size})</button>`
    : "";

  strip.classList.remove("hidden");
  strip.innerHTML = `
    <div class="split-card" style="${hasCredit ? "" : "flex:1 1 100%"}">
      <div class="split-card-head">
        <span class="split-card-title">Bank Accounts (Savings / Current) — ${ba.account_count || 0} acct(s), ${ba.txn_count || 0} txns</span>
        <span class="hint">Click accounts to multi-select &amp; filter header/exports</span>
      </div>
      <div class="split-card-metrics">
        <span>In: <strong class="text-green">${fmtINR(ba.deposits || 0)}</strong></span>
        <span>Out: <strong class="text-red">${fmtINR(ba.withdrawals || 0)}</strong></span>
        <span>Net: <strong>${fmtINR(ba.net || 0)}</strong></span>
        ${ba.closing_balance !== null && ba.closing_balance !== undefined ? `<span>Closing: <strong>${fmtBalHtml(ba.closing_balance, ba.closing_balance_type)}</strong></span>` : ""}
      </div>
      ${bankAccts.length ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:4px">${renderChips(bankAccts)}${!hasCredit ? clearBtn : ""}</div>` : ""}
    </div>
    ${hasCredit ? `
    <div class="split-card split-credit">
      <div class="split-card-head">
        <span class="split-card-title">Credit Facilities (CC / OD / Loan) — ${ca.account_count || 0} acct(s), ${ca.txn_count || 0} txns</span>
        <span class="hint">DR = Utilized / Owed to Bank · CR = Surplus</span>
      </div>
      <div class="split-card-metrics">
        <span>Credits / Repaid: <strong class="text-green">${fmtINR(ca.deposits || 0)}</strong></span>
        <span>Debits / Drawn: <strong class="text-red">${fmtINR(ca.withdrawals || 0)}</strong></span>
        <span>Net Flow: <strong>${fmtINR(ca.net || 0)}</strong></span>
        ${ca.closing_balance !== null && ca.closing_balance !== undefined ? `<span>Outstanding: <strong>${fmtBalHtml(ca.closing_balance, ca.closing_balance_type)}</strong></span>` : ""}
      </div>
      ${creditAccts.length ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:4px">${renderChips(creditAccts)}${clearBtn}</div>` : (clearBtn ? `<div style="margin-top:4px">${clearBtn}</div>` : "")}
    </div>` : ""}
  `;

  strip.querySelectorAll("[data-acct-chip]").forEach((btn) => {
    btn.onclick = () => toggleAccountChip(btn.dataset.acctChip);
  });
  const clrEl = strip.querySelector("[data-acct-clear]");
  if (clrEl) {
    clrEl.onclick = () => {
      state.filter.account_keys = [];
      resetPages();
      fetchState();
    };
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
    chips.push(`<button type="button" class="audit-chip" data-audit-jump="cash">Sec 269ST Cash ≥ ₹2L: ${aa.sec_269st.length} txn(s)</button>`);
  }
  if (aa.sft_cash && aa.sft_cash.length) {
    chips.push(`<button type="button" class="audit-chip chip-danger" data-audit-jump="cash">SFT Annual Cash Threshold: ${aa.sft_cash.length} alert(s)</button>`);
  }
  if (aa.missing_remarks && aa.missing_remarks.length) {
    chips.push(`<button type="button" class="audit-chip chip-info" data-audit-jump="remarks">Large Party Diffs (≥ ₹1L) Missing Remarks: ${aa.missing_remarks.length}</button>`);
  }
  if (aa.unverified_or_locked && aa.unverified_or_locked.length) {
    chips.push(`<button type="button" class="audit-chip chip-danger" data-audit-jump="mismatches">Locked / Unverified Files: ${aa.unverified_or_locked.length}</button>`);
  }
  if (aa.overlapping_statements && aa.overlapping_statements.length) {
    const dedupOn = state.data && state.data.deduplicate_overlaps !== false;
    const supCnt = aa.suppressed_duplicate_total || 0;
    const suffix = dedupOn ? ` · ${supCnt} duplicate(s) suppressed` : " · dedup disabled";
    chips.push(`<button type="button" class="audit-chip" data-audit-jump="overlaps">Overlapping Statements: ${aa.overlapping_statements.length} pair(s)${suffix}</button>`);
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
    state.partyStatusFilter = "NEEDS_REMARK";
    document.querySelectorAll("[data-pstatus]").forEach((x) => x.classList.toggle("active", x.dataset.pstatus === "NEEDS_REMARK"));
    switchTab("party-tally");
    renderPartyTally();
  } else if (kind === "mismatches") {
    if (state.data && state.data.mismatch_total > 0) {
      jumpToMismatchFilter("");
    } else {
      switchTab("rules-import");
    }
  } else if (kind === "files" || kind === "overlaps") {
    switchTab("rules-import");
  }
};

window.jumpToMismatchFilter = function (sourceFile = "") {
  const vm = document.getElementById("verifyModal");
  if (vm) vm.classList.add("hidden");
  if (sourceFile) {
    state.filter.scope = "file";
    state.filter.file = sourceFile;
  }
  state.txnFilter = "MISMATCH";
  state.txnsPage = 1;
  switchTab("all-txns");
  if (sourceFile) {
    fetchState();
  }
};

function renderPartyCategoryPills() {
  const host = document.getElementById("partyCategoryPills");
  const ycHost = document.getElementById("ycCategoryPills");
  const cats = getAllCategories().filter((c) => c.include_in_party_tally !== false);
  const activeMode = (state.filter.party_mode || "ALL").toUpperCase();

  if (host) {
    const pills = [
      `<button type="button" class="pill party-cat-pill ${activeMode === "ALL" ? "active" : ""}" data-pmode="ALL">All Parties</button>`,
      ...cats.map((c) => {
        const isAct = activeMode === c.code;
        const isExcl = c.is_excluded && !isAct;
        return `<button type="button" class="pill party-cat-pill ${isAct ? "active" : ""} ${isExcl ? "excluded-cat" : ""}" data-pmode="${esc(c.code)}" title="${esc(c.label)} (${c.txn_count} txns · In ${fmtINR(c.total_deposits)} / Out ${fmtINR(c.total_withdrawals)})"><span class="cat-dot" style="background:${esc(c.color || "#64748b")}"></span>${esc(c.label)}</button>`;
      }),
    ];
    host.innerHTML = pills.join("");
    host.querySelectorAll("[data-pmode]").forEach((b) => {
      b.onclick = () => {
        const mode = b.dataset.pmode;
        state.filter.party_mode = mode === "ALL" ? "" : mode;
        state.partyFilter = mode;
        state.ycFilter = mode;
        state.partyPage = 1;
        state.yearlyPage = 1;
        fetchState();
      };
    });
  }

  if (ycHost) {
    const pills = [
      `<button type="button" class="pill party-cat-pill ${activeMode === "ALL" ? "active" : ""}" data-ycmode="ALL">All Parties</button>`,
      ...cats.map((c) => {
        const isAct = activeMode === c.code;
        return `<button type="button" class="pill party-cat-pill ${isAct ? "active" : ""}" data-ycmode="${esc(c.code)}"><span class="cat-dot" style="background:${esc(c.color || "#64748b")}"></span>${esc(c.label)}</button>`;
      }),
    ];
    ycHost.innerHTML = pills.join("");
    ycHost.querySelectorAll("[data-ycmode]").forEach((b) => {
      b.onclick = () => {
        const mode = b.dataset.ycmode;
        state.filter.party_mode = mode === "ALL" ? "" : mode;
        state.partyFilter = mode;
        state.ycFilter = mode;
        state.partyPage = 1;
        state.yearlyPage = 1;
        fetchState();
      };
    });
  }

  document.querySelectorAll("[data-pstatus]").forEach((b) => {
    b.classList.toggle("active", state.partyStatusFilter === b.dataset.pstatus);
  });
}

function renderPartyTally() {
  const d = state.data;
  renderPartyCategoryPills();

  const banner = document.getElementById("suggestionsBanner");
  const sugs = d.merge_suggestions || [];
  if (sugs.length) {
    banner.classList.remove("hidden");
    const limit = state.showAllSuggestions ? sugs.length : 15;
    const shown = sugs.slice(0, limit);
    const moreBtn = sugs.length > 15
      ? `<button class="btn btn-secondary btn-sm" data-action="toggle-all-sugs">${state.showAllSuggestions ? "Show top 15" : `Show all ${sugs.length}`}</button>`
      : "";
    banner.innerHTML = `
      <div class="suggestions-header">
        <strong>Smart Merge Suggestions — Review (&lt; 90%) (${sugs.length})</strong>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <button class="btn btn-primary btn-sm" data-action="merge-all">Merge All (${sugs.length})</button>
          ${moreBtn}
        </div>
      </div>` +
      shown.map((s, idx) => `
        <div class="suggestion-row">
          <span class="suggestion-names">
            <strong>${esc(s.a)}</strong> (${s.count_a}) ↔ <strong>${esc(s.b)}</strong> (${s.count_b})
            <span class="tag">${esc(s.reason)}</span>
          </span>
          <span class="suggestion-actions">
            <button class="btn btn-primary btn-sm" data-action="merge-one" data-idx="${idx}">
              Merge as "${esc(s.suggested_canonical)}"
            </button>
            <button class="btn btn-secondary btn-sm" data-action="dismiss-one" data-idx="${idx}">Ignore</button>
          </span>
        </div>
      `).join("");
  } else {
    banner.classList.add("hidden");
    banner.innerHTML = "";
  }

  let rows = d.party_tallies.slice();
  if (state.partyStatusFilter === "UNBALANCED") rows = rows.filter((r) => r.status !== "Tallied");
  else if (state.partyStatusFilter === "NEEDS_REMARK") rows = rows.filter((r) => r.abs_net_difference >= 100000 && !(r.remark || "").trim());
  else if (state.partyStatusFilter === "TALLIED") rows = rows.filter((r) => r.status === "Tallied");

  const pq = (state.partyQuickSearch || "").trim().toLowerCase();
  if (pq) {
    rows = rows.filter((r) => r.party_name.toLowerCase().includes(pq) || (r.remark || "").toLowerCase().includes(pq) || (r.entity_group_label || "").toLowerCase().includes(pq));
  }

  const sk = state.partySort.key;
  const sd = state.partySort.dir;
  rows.sort((a, b) => {
    if (sk === "volume") return sd * ((a.total_deposits + a.total_withdrawals) - (b.total_deposits + b.total_withdrawals));
    if (sk === "party_name") return sd * a.party_name.localeCompare(b.party_name);
    return sd * (Number(a[sk]) - Number(b[sk]));
  });

  const body = document.getElementById("partyTallyBody");
  const foot = document.getElementById("partyTallyFoot");
  if (!rows.length) {
    body.innerHTML = `<tr><td colspan="10" class="hint" style="text-align:center;padding:24px">No parties match this filter.</td></tr>`;
    if (foot) foot.innerHTML = "";
    renderPager("partyTallyPager", { page: 1, totalPages: 1, total: 0, pageSize: 100 });
    updateMergeButton();
    return;
  }

  const sumD = rows.reduce((acc, r) => acc + Number(r.total_deposits || 0), 0);
  const sumW = rows.reduce((acc, r) => acc + Number(r.total_withdrawals || 0), 0);
  const sumTx = rows.reduce((acc, r) => acc + Number(r.txn_count || 0), 0);
  if (foot) {
    foot.innerHTML = `<tr class="table-totals-row">
      <td></td>
      <td colspan="2">Total (${rows.length} parties shown)</td>
      <td class="num text-green">${fmtINR(sumD)}</td>
      <td class="num text-red">${fmtINR(sumW)}</td>
      <td class="num">${fmtINR(sumD - sumW)}</td>
      <td colspan="2"></td>
      <td class="num">${sumTx}</td>
      <td></td>
    </tr>`;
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
    const meta = getCatMeta(p.entity_group);
    return `
      <tr class="clickable" data-party="${esc(p.party_name)}">
        <td>
          <input type="checkbox" class="party-chk" value="${esc(p.party_name)}" ${checked} />
        </td>
        <td>
          <strong>${esc(p.party_name)}</strong>
          <button type="button" class="party-rename-btn" data-rename-party="${esc(p.party_name)}" title="Rename party">✎</button>
        </td>
        <td>
          <div class="inline-cat-wrap">
            <span class="cat-dot" style="background:${esc(meta.color || "#64748b")}"></span>
            <select class="inline-cat-select party-cat-sel" data-party="${esc(p.party_name)}" data-prev-cat="${esc(p.entity_group)}" title="Change category for all transactions of this party">
              ${buildCategoryOptionsHtml(p.entity_group)}
            </select>
          </div>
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
  const chkAll = document.getElementById("chkAllParties");
  if (chkAll) {
    chkAll.checked = pageRows.length > 0 && pageRows.every((p) => state.selectedParties.has(p.party_name));
  }
  updateMergeButton();
}

function updateMergeButton() {
  const btn = document.getElementById("btnMergeSelected");
  const blk = document.getElementById("btnBulkAssignCat");
  const clr = document.getElementById("btnClearPartySelection");
  const n = state.selectedParties.size;
  btn.classList.toggle("hidden", n < 1);
  if (blk) {
    blk.classList.toggle("hidden", n < 1);
    blk.textContent = `Assign Category (${n})`;
  }
  if (clr) clr.classList.toggle("hidden", n < 1);
  btn.textContent = n === 1 ? "Rename / Merge Into... (1)" : `Merge Selected Parties (${n})`;
}

function openManualMergeModal(partiesArr) {
  const arr = (partiesArr || []).filter(Boolean);
  if (!arr.length) return;
  state.selectedParties = new Set(arr);
  updateMergeButton();

  const tallies = (state.data && state.data.party_tallies) || [];
  const countMap = new Map(tallies.map((p) => [p.party_name, p.txn_count || 0]));
  const sortedByCount = arr.slice().sort((a, b) => (countMap.get(b) || 0) - (countMap.get(a) || 0) || a.length - b.length);
  const defaultCanonical = sortedByCount[0] || arr[0];

  const dl = document.getElementById("allPartiesDatalist");
  if (dl) {
    dl.innerHTML = tallies.map((p) => `<option value="${esc(p.party_name)}"></option>`).join("");
  }

  const chipsEl = document.getElementById("mergeSourcesList");
  chipsEl.innerHTML = arr.map((x) => `
    <button type="button" class="merge-chip ${x === defaultCanonical ? "active" : ""}" data-chip-name="${esc(x)}">
      ${esc(x)} (${countMap.get(x) || 0})
    </button>
  `).join("");

  const inp = document.getElementById("inpMergeCanonical");
  inp.value = defaultCanonical;
  document.getElementById("mergeModal").classList.remove("hidden");
  inp.focus();
  inp.select();
}

function renderYearlyComparison() {
  renderPartyCategoryPills();
  const yc = state.data.yearly_comparison;
  const fys = yc.fys;
  const rows = yc.party_rows.slice();

  const pageSize = 100;
  const totalPages = Math.max(1, Math.ceil(rows.length / pageSize));
  if (state.yearlyPage > totalPages) state.yearlyPage = totalPages;
  const start = (state.yearlyPage - 1) * pageSize;
  const pageRows = rows.slice(start, start + pageSize);

  const fyGroupHeads = fys.map((f) => `<th colspan="3" class="fy-group-head">${esc(f)}</th>`).join("");
  const fySubHeads = fys.map(() => `<th class="num fy-group-start">In (₹)</th><th class="num">Out (₹)</th><th class="num">Net (₹)</th>`).join("");

  document.getElementById("yearlyPartyWrap").innerHTML = `
    <table class="data-table yearly-table">
      <thead>
        <tr>
          <th rowspan="2" class="yearly-party-col">Party Name</th>
          <th rowspan="2">Category</th>
          ${fyGroupHeads}
          <th colspan="3" class="fy-group-head">All-Years Combined</th>
          <th rowspan="2">Status</th>
        </tr>
        <tr>
          ${fySubHeads}
          <th class="num fy-group-start">In (₹)</th>
          <th class="num">Out (₹)</th>
          <th class="num">Net (₹)</th>
        </tr>
      </thead>
      <tbody>
        ${pageRows.map((r) => {
          const fyCells = fys.map((f) => {
            const b = r.by_fy[f] || { deposits: 0, withdrawals: 0, net: 0 };
            return `<td class="num text-green fy-group-start">${fmtINR(b.deposits)}</td><td class="num text-red">${fmtINR(b.withdrawals)}</td><td class="num"><strong>${fmtINR(b.net)}</strong></td>`;
          }).join("");
          const stCls = r.status === "Tallied" ? "status-tallied" : (r.status === "Net Received" ? "status-received" : "status-paid");
          return `<tr class="clickable" data-party="${esc(r.party_name)}">
            <td class="yearly-party-col"><strong>${esc(r.party_name)}</strong></td>
            <td><span class="tag">${esc(r.entity_group_label)}</span></td>
            ${fyCells}
            <td class="num text-green fy-group-start"><strong>${fmtINR(r.combined.deposits)}</strong></td>
            <td class="num text-red"><strong>${fmtINR(r.combined.withdrawals)}</strong></td>
            <td class="num"><strong>${fmtINR(r.combined.net)}</strong></td>
            <td><span class="tag ${stCls}">${esc(r.status)}</span></td>
          </tr>`;
        }).join("") || `<tr><td colspan="${fys.length * 3 + 6}" class="hint" style="text-align:center;padding:20px">No yearly comparison data.</td></tr>`}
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

  const cashCols = fys.map((f) => `<th class="num fy-group-start">${esc(f)} Cash</th>`).join("");
  document.getElementById("yearlyCashWrap").innerHTML = `
    <table class="data-table yearly-table">
      <thead><tr><th class="yearly-party-col">Branch / Scope</th>${cashCols}<th class="num fy-group-start">All-Years Combined</th></tr></thead>
      <tbody>
        ${yc.cash_rows.map((cr) => {
          const isSum = cr.scope === "HOME_SUMMARY" || cr.scope === "OTHER_SUMMARY" || cr.scope === "GRAND_TOTAL";
          const rowCls = isSum ? 'class="yearly-sum-row"' : "";
          const fyCells = fys.map((f) => `<td class="num fy-group-start">${fmtINR(cr.by_fy[f] || 0)}</td>`).join("");
          return `<tr ${rowCls}><td class="yearly-party-col">${esc(cr.label)}</td>${fyCells}<td class="num fy-group-start">${fmtINR(cr.combined)}</td></tr>`;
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
    <tr class="clickable" data-month-jump="${esc(m.month_key)}" title="Click to filter dashboard to ${esc(m.month_label)}">
      <td><strong>${esc(m.month_label)}</strong></td>
      <td>${esc(m.fy)}</td>
      <td class="num">${m.txn_count}</td>
      <td class="num text-green">${fmtINR(m.total_deposits)}</td>
      <td class="num text-red">${fmtINR(m.total_withdrawals)}</td>
      <td class="num"><strong>${fmtINR(m.net_flow)}</strong></td>
      <td class="num">${fmtINR(m.cash_home_deposits)}</td>
      <td class="num">${fmtINR(m.cash_other_deposits)}</td>
      <td class="num">${fmtBalHtml(m.month_end_balance, m.month_end_balance_type)}</td>
    </tr>
  `).join("");
}

async function fetchPagedTransactions(extraParams) {
  const seq = state.clientSwitchSeq;
  const ctrl = new AbortController();
  state.txnFetchControllers.add(ctrl);
  try {
    const qs = buildFilterQuery() + "&" + new URLSearchParams(extraParams).toString();
    const res = await fetch("/api/transactions?" + qs, { cache: "no-store", signal: ctrl.signal });
    const data = await res.json();
    if (!res.ok) {
      throw new Error((data && data.error) || `HTTP ${res.status}`);
    }
    if (seq !== state.clientSwitchSeq) return null;
    (data.items || []).forEach((t) => state.txnById.set(t.txn_id, t));
    return data;
  } catch (err) {
    if (err && err.name === "AbortError") return null;
    throw err;
  } finally {
    state.txnFetchControllers.delete(ctrl);
  }
}

async function renderCashBucket(scope, bodyId, pagerId, pageKey, emptyColspan, rowRenderer) {
  const data = await fetchPagedTransactions({ cash_scope: scope, page: state[pageKey], page_size: 50 });
  if (!data) return;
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

  document.getElementById("cashGrandTotalVal").textContent = fmtINR(cs.grand_total);
  document.getElementById("cashGrandTotalCount").textContent = `${cs.total_count} deposits across all branches`;
  document.getElementById("cashHomeBranchLabel").textContent = cs.home_branch;
  document.getElementById("cashHomeTotalVal").textContent = fmtINR(cs.home_total);
  document.getElementById("cashHomeTotalCount").textContent = `${cs.home_count} deposits`;
  document.getElementById("cashOtherTotalVal").textContent = fmtINR(cs.other_total);
  document.getElementById("cashOtherTotalCount").textContent = `${cs.other_count} deposits`;
  document.getElementById("cashChargesTotalVal").textContent = fmtINR(cs.cash_handling_charges_total);
  document.getElementById("cashChargesTotalCount").textContent = "Linked charges in scope";

  document.getElementById("cashBranchSummaryTotalBadge").textContent = `${cs.total_count} deposits · ${fmtINR(cs.grand_total)}`;
  document.getElementById("cashHomeTotalBadge").textContent = `${cs.home_count} deposits · ${fmtINR(cs.home_total)}`;
  document.getElementById("cashOtherTotalBadge").textContent = `${cs.other_count} deposits · ${fmtINR(cs.other_total)}`;
  document.getElementById("cashChargesTotalBadge").textContent = `Total: ${fmtINR(cs.cash_handling_charges_total)}`;

  const seenAccts = new Map();
  state.data.statements.forEach((s) => {
    if (!s.is_excluded && s.account_no && !seenAccts.has(s.account_no)) {
      seenAccts.set(s.account_no, s);
    }
  });
  const acctHtml = Array.from(seenAccts.values()).map((s) => `
    <div style="display:flex;align-items:center;gap:8px;margin:6px 0;flex-wrap:wrap">
      <span style="min-width:200px"><strong>${esc(s.account_label || s.account_no)}</strong></span>
      <input type="text" class="control control-sm acct-hb-inp" data-acct="${esc(s.account_no)}" value="${esc(s.home_branch || cs.home_branch)}" />
      <button type="button" class="btn btn-secondary btn-sm" data-save-hb="${esc(s.account_no)}">Save</button>
    </div>
  `).join("") || `<span class="hint">Import a statement to configure per-account home branches.</span>`;
  document.getElementById("accountHomeBranchRows").innerHTML = acctHtml;

  document.getElementById("cashBranchSummaryBody").innerHTML = cs.branch_summary.map((b) => {
    const acctTxt = b.account_label || b.bank_name || "—";
    const filesTxt = (b.source_files && b.source_files.length) ? b.source_files.join(", ") : "";
    const fyTxt = (b.fys && b.fys.length) ? b.fys.join(", ") : "";
    const subParts = [filesTxt, fyTxt].filter(Boolean).join(" · ");
    return `
      <tr>
        <td><span class="tag ${b.cash_scope === "HOME_BRANCH" ? "status-tallied" : "status-paid"}">${esc(b.cash_scope_label)}</span></td>
        <td><strong>${esc(b.branch)}</strong></td>
        <td>
          <div><strong>${esc(acctTxt)}</strong></div>
          ${subParts ? `<span class="cell-sub">${esc(subParts)}</span>` : ""}
        </td>
        <td class="num">${b.count}</td>
        <td class="num"><strong>${fmtINR(b.total_deposit)}</strong></td>
        <td class="num">${b.share_pct}%</td>
      </tr>
    `;
  }).join("") || `<tr><td colspan="6" class="hint">No cash deposits in selected scope.</td></tr>`;

  document.getElementById("cashBranchSummaryFoot").innerHTML = cs.branch_summary.length ? `
    <tr>
      <td colspan="3">TOTAL CASH DEPOSITS</td>
      <td class="num">${cs.total_count}</td>
      <td class="num">${fmtINR(cs.grand_total)}</td>
      <td class="num">100.0%</td>
    </tr>
  ` : "";

  const renderAcctCell = (t) => {
    const acct = t.account_label || t.bank_name || t.source_file;
    const showStmt = t.source_file && t.source_file !== acct;
    return `<div>${esc(acct)}</div>${showStmt ? `<span class="cell-sub">${esc(t.source_file)}</span>` : ""}`;
  };

  renderCashBucket(
    "CHARGES",
    "cashChargesBody",
    "cashChargesPager",
    "cashChargesPage",
    4,
    (t) => `<tr><td><strong>${esc(t.date_display)}</strong><span class="cell-sub">${esc(t.fy)}</span></td><td>${renderAcctCell(t)}</td><td>${esc(t.particulars)}</td><td class="num text-red">${fmtINR(t.withdrawal)}</td></tr>`
  );
  renderCashBucket(
    "HOME_BRANCH",
    "cashHomeBody",
    "cashHomePager",
    "cashHomePage",
    5,
    (t) => `<tr><td><strong>${esc(t.date_display)}</strong><span class="cell-sub">${esc(t.fy)}</span></td><td>${renderAcctCell(t)}</td><td>${esc(t.cash_branch || cs.home_branch)}</td><td class="num text-green"><strong>${fmtINR(t.deposit)}</strong></td><td>${esc(t.particulars)}</td></tr>`
  );
  renderCashBucket(
    "OTHER_BRANCH",
    "cashOtherBody",
    "cashOtherPager",
    "cashOtherPage",
    5,
    (t) => `<tr><td><strong>${esc(t.date_display)}</strong><span class="cell-sub">${esc(t.fy)}</span></td><td>${renderAcctCell(t)}</td><td>${esc(t.cash_branch)}</td><td class="num text-amber"><strong>${fmtINR(t.deposit)}</strong></td><td>${esc(t.particulars)}</td></tr>`
  );
}

async function renderAllTxns() {
  const body = document.getElementById("allTxnsBody");
  const extra = { page: state.txnsPage, page_size: state.txnsPageSize };
  if (state.txnFilter === "MISMATCH") extra.mismatch_only = "1";
  else if (state.txnFilter === "EDITED") extra.edited_only = "1";
  else if (state.txnFilter === "DUPLICATES") extra.duplicates_only = "1";

  const data = await fetchPagedTransactions(extra);
  if (!data) return;
  state.txnsPage = data.page;
  updateTxnFilterPills(data.mismatch_count, data.edited_count, data.suppressed_duplicate_count);

  const emptyMsg = state.txnFilter === "MISMATCH"
    ? "No balance mismatches in this filter scope."
    : (state.txnFilter === "DUPLICATES"
      ? "No suppressed duplicate transactions in this filter scope."
      : "No transactions match filter.");

  body.innerHTML = data.items.map((t) => {
    const rowCls = t.is_duplicate ? "row-duplicate" : (t.has_balance_mismatch ? "row-mismatch" : "");
    const refTxt = t.reference_no || t.chq_no;
    return `
      <tr class="${rowCls}">
        <td>
          <strong>${esc(t.date_display)}</strong>
          <span class="cell-sub">${esc(t.fy)}</span>
        </td>
        <td>
          <div>${esc(t.account_label || t.source_file)}</div>
          <div class="inline-cat-wrap" style="margin-top:3px">
            <span class="cat-dot" style="background:${esc(getCatMeta(t.entity_group).color || "#64748b")}"></span>
            <select class="inline-cat-select txn-cat-sel" data-txn-id="${esc(t.txn_id)}" data-prev-cat="${esc(t.entity_group)}" title="Change category for this transaction">
              ${buildCategoryOptionsHtml(t.entity_group)}
            </select>
            <span class="tag">${esc(t.channel)}</span>
          </div>
        </td>
        <td>
          <div>
            <strong>${esc(t.party_name)}</strong>
            ${t.is_manual_row ? `<span class="tag badge-manual">Manual</span>` : ""}
            ${t.is_duplicate ? `<span class="tag badge-overlap">Duplicate</span>` : ""}
            ${t.is_contra ? `<span class="tag status-received">Contra${t.contra_match_id ? " " + esc(t.contra_match_id) : ""}</span>` : ""}
            ${t.cts_pair_id ? `<span class="tag status-paid">CTS Bounce Pair</span>` : ""}
            ${t.is_manually_edited ? `<span class="tag badge-edited">Edited</span>` : ""}
            ${t.has_balance_mismatch ? `<span class="tag badge-mismatch">Mismatch</span>` : ""}
          </div>
          ${t.is_duplicate && t.duplicate_of_file ? `<span class="cell-sub">Suppressed copy of ${esc(t.duplicate_of_file)}</span>` : ""}
          ${t.remark ? `<span class="cell-sub">Note: ${esc(t.remark)}</span>` : ""}
        </td>
        <td>
          <div${t.original_particulars && t.original_particulars !== t.particulars ? ` title="Original: ${esc(t.original_particulars)}"` : ""}>${esc(t.particulars)}</div>
          ${t.original_particulars && t.original_particulars !== t.particulars ? `<span class="cell-sub">Orig: ${esc(t.original_particulars)}</span>` : ""}
          ${refTxt ? `<span class="cell-sub">Ref/Chq: ${esc(refTxt)}</span>` : ""}
        </td>
        <td class="num text-red">${t.withdrawal > 0 ? fmtINR(t.withdrawal) : ""}</td>
        <td class="num text-green">${t.deposit > 0 ? fmtINR(t.deposit) : ""}</td>
        <td class="num">
          <div>${fmtBalHtml(t.balance, t.balance_type)}</div>
          ${t.has_balance_mismatch && t.expected_balance !== null ? `<span class="mismatch-inline">⚠ Exp ${fmtBalText(t.expected_balance)}</span>` : ""}
        </td>
        <td><button type="button" class="btn btn-secondary btn-xs" data-edit-txn="${esc(t.txn_id)}">Edit</button></td>
      </tr>
    `;
  }).join("") || `<tr><td colspan="8" class="hint" style="text-align:center;padding:24px">${emptyMsg}</td></tr>`;

  const foot = document.getElementById("allTxnsFoot");
  if (foot) {
    const ft = data.filtered_totals;
    if (ft && ft.count > 0) {
      foot.innerHTML = `<tr class="table-totals-row">
        <td colspan="4">Filtered Total (${ft.count.toLocaleString("en-IN")} transactions)</td>
        <td class="num text-red">${fmtINR(ft.withdrawals)}</td>
        <td class="num text-green">${fmtINR(ft.deposits)}</td>
        <td class="num">Net: ${fmtINR(ft.net)}</td>
        <td></td>
      </tr>`;
    } else {
      foot.innerHTML = "";
    }
  }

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
  const cr = so.contra_reconciliation;
  const contraEl = document.getElementById("contraReconcileCard");
  if (contraEl) {
    const stmtCount = (state.data && state.data.statements && state.data.statements.length) || 0;
    if (cr && (cr.matched_pair_count > 0 || cr.unmatched_self_count > 0 || stmtCount >= 2)) {
      const netZero = Math.abs(Number(cr.matched_net || 0)) < 0.005;
      contraEl.innerHTML = `
        <div class="contra-rec-block">
          <div class="contra-rec-title">Matched Contra Pairs (${cr.matched_pair_count}) <span class="tag ${netZero ? "status-tallied" : "status-paid"}">${netZero ? "Tallied (₹0.00)" : `Net ${fmtINR(cr.matched_net)}`}</span></div>
          <div class="contra-rec-nums">In: <strong class="text-green">${fmtINR(cr.matched_deposits)}</strong> · Out: <strong class="text-red">${fmtINR(cr.matched_withdrawals)}</strong></div>
        </div>
        <div class="contra-rec-block">
          <div class="contra-rec-title">Unmatched Self / Own Rows (${cr.unmatched_self_count})</div>
          <div class="contra-rec-nums">In: <strong class="text-green">${fmtINR(cr.unmatched_self_deposits)}</strong> · Out: <strong class="text-red">${fmtINR(cr.unmatched_self_withdrawals)}</strong> · Net: <strong>${fmtINR(cr.unmatched_self_net)}</strong></div>
        </div>
        <div class="contra-rec-note">
          ${cr.unmatched_self_count > 0
            ? "Unmatched Self / Own rows usually point to another bank account, FD, or credit card whose statement has not been uploaded yet."
            : (cr.matched_pair_count > 0
              ? "Every Self / Own transfer in this view is paired across accounts and cancels to ₹0.00."
              : "Use Auto-Pair to unify unlocked inter-account self-transfers across already-imported statements.")}
        </div>
        <div class="contra-rec-actions">
          <button type="button" class="btn btn-primary btn-sm" id="btnOpenSelfTransferModalSelf">Find &amp; Review Self Transfers</button>
          <button type="button" class="btn btn-secondary btn-sm" id="btnPairContraSelf">Auto-Pair Existing Contra Transfers</button>
        </div>
      `;
      const reviewBtn = document.getElementById("btnOpenSelfTransferModalSelf");
      if (reviewBtn) reviewBtn.onclick = () => openSelfTransferModal();
      const pairBtn = document.getElementById("btnPairContraSelf");
      if (pairBtn) pairBtn.onclick = () => pairExistingContraTransfers();
      contraEl.classList.remove("hidden");
    } else {
      contraEl.innerHTML = "";
      contraEl.classList.add("hidden");
    }
  }
  document.getElementById("selfOtherCards").innerHTML = so.summary.map((s) => `
    <div class="kpi-card ${s.is_excluded ? "kpi-card-excluded" : ""}">
      <div class="kpi-label" style="display:flex;align-items:center;justify-content:space-between;gap:6px">
        <span style="display:inline-flex;align-items:center;gap:5px"><span class="cat-dot" style="background:${esc(getCatMeta(s.entity_group).color || "#64748b")}"></span>${esc(s.label)}</span>
        ${s.is_excluded ? `<span class="tag badge-excl">Excluded</span>` : ""}
      </div>
      <div class="kpi-value">${s.count} txns</div>
      <div class="kpi-sub">In: ${fmtINR(s.deposits)} | Out: ${fmtINR(s.withdrawals)}</div>
    </div>
  `).join("");

  const groups = (so.summary || []).map((s) => s.entity_group).filter(Boolean).join(",");
  const totalSummaryCount = (so.summary || []).reduce((acc, s) => acc + Number(s.count || 0), 0);
  if (!groups || totalSummaryCount === 0) {
    document.getElementById("selfOtherBody").innerHTML = `<tr><td colspan="7" class="hint" style="text-align:center;padding:20px">No transactions in selected scope.</td></tr>`;
    renderPager("selfOtherPager", { page: 1, totalPages: 1, total: 0, pageSize: 100 });
    return;
  }
  const data = await fetchPagedTransactions({ entity_groups: groups, page: state.selfPage, page_size: 100 });
  if (!data) return;
  state.selfPage = data.page;

  document.getElementById("selfOtherBody").innerHTML = data.items.map((t) => {
    const refTxt = t.reference_no || t.chq_no;
    return `
      <tr>
        <td>${esc(t.date_display)}</td>
        <td>${esc(t.account_label || t.source_file)}</td>
        <td>
          <div class="inline-cat-wrap">
            <span class="cat-dot" style="background:${esc(getCatMeta(t.entity_group).color || "#64748b")}"></span>
            <select class="inline-cat-select txn-cat-sel" data-txn-id="${esc(t.txn_id)}" data-prev-cat="${esc(t.entity_group)}" title="Change category for this transaction">
              ${buildCategoryOptionsHtml(t.entity_group)}
            </select>
          </div>
        </td>
        <td><strong>${esc(t.party_name)}</strong> ${t.is_contra ? '<span class="tag status-received">Contra</span>' : ""}</td>
        <td><div>${esc(t.particulars)}</div>${refTxt ? `<span class="cell-sub">Ref/Chq: ${esc(refTxt)}</span>` : ""}</td>
        <td class="num text-red">${t.withdrawal > 0 ? fmtINR(t.withdrawal) : ""}</td>
        <td class="num text-green">${t.deposit > 0 ? fmtINR(t.deposit) : ""}</td>
      </tr>
    `;
  }).join("") || `<tr><td colspan="7" class="hint" style="text-align:center;padding:20px">No transactions in selected scope.</td></tr>`;

  renderPager("selfOtherPager", {
    page: data.page,
    totalPages: data.total_pages,
    total: data.total,
    pageSize: data.page_size,
    label: "transactions",
    onPage: (p) => { state.selfPage = p; renderSelfCharges(); },
  });
}

function buildStatementOverlapMessage(s, dedupEnabled) {
  if (!s || s.is_excluded || !s.has_overlap || !s.overlaps || !s.overlaps.length) return "";
  const parts = s.overlaps.map((ov) => {
    if (ov.is_fully_covered) {
      const supNote = dedupEnabled && ov.duplicate_rows_suppressed > 0
        ? ` · ${ov.duplicate_rows_suppressed} duplicate row(s) auto-suppressed`
        : (!dedupEnabled && ov.matched_rows_count > 0 ? ` · ${ov.matched_rows_count} duplicate row(s) not suppressed (dedup off)` : "");
      return `Fully covered by ${ov.other_file} — safe to exclude/remove${supNote}`;
    }
    if (ov.covers_other) {
      const supNote = dedupEnabled && ov.duplicate_rows_in_other > 0
        ? ` · ${ov.duplicate_rows_in_other} duplicate row(s) auto-suppressed in ${ov.other_file}`
        : (!dedupEnabled && ov.matched_rows_count > 0 ? ` · deduplication disabled` : "");
      return `Covers ${ov.other_file} (${ov.overlap_from} to ${ov.overlap_to})${supNote}`;
    }
    if (dedupEnabled) {
      const dupCnt = ov.duplicate_rows_suppressed > 0 ? ov.duplicate_rows_suppressed : ov.duplicate_rows_in_other;
      return `Partial overlap with ${ov.other_file} (${ov.overlap_from} to ${ov.overlap_to}) · ${dupCnt} duplicate row(s) auto-suppressed`;
    }
    return `Partial overlap with ${ov.other_file} (${ov.overlap_from} to ${ov.overlap_to}) · deduplication disabled`;
  });
  return parts.join(" | ");
}

function renderRulesAndFiles() {
  const d = state.data;
  const dedupEnabled = d.deduplicate_overlaps !== false;
  const chkDedup = document.getElementById("chkDedupOverlaps");
  if (chkDedup) chkDedup.checked = dedupEnabled;
  const autoMergeEnabled = d.auto_merge_on_import !== false;
  const chkAutoMerge = document.getElementById("chkAutoMergeOnImport");
  if (chkAutoMerge) chkAutoMerge.checked = autoMergeEnabled;
  const autoMergeHint = document.getElementById("autoMergeStatusHint");
  if (autoMergeHint) {
    autoMergeHint.textContent = autoMergeEnabled
      ? "New imports only — existing statements stay untouched"
      : "Off — ≥90% pairs will appear in Suggestions for manual review";
  }
  const dedupHint = document.getElementById("dedupStatusHint");
  if (dedupHint) {
    const osum = d.overlap_summary || {};
    if (osum.pair_count) {
      dedupHint.textContent = dedupEnabled
        ? `${osum.pair_count} overlapping pair(s) · ${osum.suppressed_total || 0} duplicate row(s) suppressed`
        : `Disabled — ${osum.pair_count} overlapping pair(s) (${osum.matched_total || 0} duplicate rows included)`;
    } else {
      dedupHint.textContent = dedupEnabled ? "Active — no overlapping statements detected" : "Disabled";
    }
  }

  const lockBanner = document.getElementById("lockedFilesBanner");
  if (d.locked_files && d.locked_files.length) {
    lockBanner.classList.remove("hidden");
    lockBanner.innerHTML = `<strong>Locked PDF(s) Need Password:</strong> ` +
      d.locked_files.map((fn) => `
        <span class="locked-file-chip">
          <button type="button" class="btn btn-primary btn-sm" data-unlock-file="${esc(fn)}">Unlock ${esc(fn)}</button>
          <button type="button" class="btn btn-danger btn-xs" title="Remove ${esc(fn)}" data-delete-file="${esc(fn)}">✕</button>
        </span>
      `).join("");
  } else {
    lockBanner.classList.add("hidden");
  }

  document.getElementById("loadedFilesList").innerHTML = d.statements.map((s) => {
    const ovMsg = buildStatementOverlapMessage(s, dedupEnabled);
    const acctOv = s.account_type_override || "";
    const balMode = s.balance_mode || "auto";
    const swapChecked = s.swap_dr_cr ? "checked" : "";
    return `
    <div class="file-row ${s.is_excluded ? "file-excluded" : ""}" style="flex-direction:column;align-items:stretch">
      <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap">
        <div style="min-width:0;flex:1">
          <strong>${esc(s.source_file)}</strong> — ${esc(s.account_label || s.bank_name)} (${s.txn_count} txns)
          <div class="hint">${esc(s.parser_used)}${s.is_ocr ? " • OCR" : ""} • ${esc(s.period_from)} to ${esc(s.period_to)} • Closing: ${fmtBalText(s.closing_balance)}</div>
          ${ovMsg ? `<div class="overlap-note">${esc(ovMsg)}</div>` : ""}
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <label class="file-toggle" title="Include or exclude this statement from tallies &amp; exports">
            <input type="checkbox" data-toggle-file="${esc(s.source_file)}" ${s.is_excluded ? "" : "checked"} />
            <span>${s.is_excluded ? "Excluded" : "Included"}</span>
          </label>
          ${ovMsg ? `<span class="tag badge-overlap" title="${esc(ovMsg)}">Overlap</span>` : ""}
          <span class="tag ${s.is_excluded ? "status-excluded" : (s.is_verified ? "status-tallied" : "status-paid")}">
            ${s.is_excluded ? "Excluded" : (s.is_verified ? "Verified" : "Mismatch")}
          </span>
          ${s.is_manual ? `<button type="button" class="btn btn-secondary btn-sm" data-edit-manual-stmt="${esc(s.source_file)}">Edit Statement</button>` : ""}
          ${s.is_readonly ? '<span class="tag">Source Folder</span>' : `<button type="button" class="btn btn-danger btn-sm" data-delete-file="${esc(s.source_file)}">Remove</button>`}
        </div>
      </div>
      <div class="stmt-mode-bar" data-file="${esc(s.source_file)}">
        <label>Type:
          <select class="control control-sm stmt-acct-type">
            <option value="" ${acctOv === "" ? "selected" : ""}>Auto (${esc(s.detected_account_type || s.account_type || "UNKNOWN")})</option>
            <option value="SAVINGS" ${acctOv === "SAVINGS" ? "selected" : ""}>Savings</option>
            <option value="CURRENT" ${acctOv === "CURRENT" ? "selected" : ""}>Current</option>
            <option value="CC" ${acctOv === "CC" ? "selected" : ""}>Cash Credit (CC)</option>
            <option value="OD" ${acctOv === "OD" ? "selected" : ""}>Overdraft (OD)</option>
            <option value="LOAN" ${acctOv === "LOAN" ? "selected" : ""}>Loan</option>
          </select>
        </label>
        <label>Balance Sign:
          <select class="control control-sm stmt-bal-mode" title="Use CC/Loan Outstanding (+) if the PDF prints positive balances without DR that shrink on Credits">
            <option value="auto" ${balMode === "auto" ? "selected" : ""}>Auto</option>
            <option value="standard" ${balMode === "standard" ? "selected" : ""}>Standard (Cr/Dr)</option>
            <option value="liability_positive" ${balMode === "liability_positive" ? "selected" : ""}>CC/Loan Outstanding (+)</option>
          </select>
        </label>
        <label class="file-toggle" title="Swap Debit and Credit columns for this statement if imported inverted">
          <input type="checkbox" class="stmt-swap-drcr" ${swapChecked} />
          <span>Swap Debit ↔ Credit</span>
        </label>
        <button type="button" class="btn btn-secondary btn-xs" data-save-stmt-mode="1">Apply</button>
      </div>
    </div>
  `;
  }).join("") || `<p class="hint">No statements imported for this client yet.</p>`;

  const vault = d.vault_entries || [];
  document.getElementById("vaultBody").innerHTML = vault.map((v) => `
    <tr>
      <td><strong>${esc(v.label)}</strong></td>
      <td>${esc(v.saved_at)}</td>
      <td><button type="button" class="btn btn-danger btn-sm" data-vault-del-id="${esc(v.id)}" data-vault-del-label="${esc(v.label)}">Forget</button></td>
    </tr>
  `).join("") || `<tr><td colspan="3" class="hint">No passwords stored in this client's vault.</td></tr>`;

  const aliases = (d.rules && d.rules.aliases) || {};
  const entries = Object.entries(aliases);
  document.getElementById("aliasesBody").innerHTML = entries.map(([raw, can], idx) => `
    <tr>
      <td>${esc(raw)}</td>
      <td><strong>${esc(can)}</strong></td>
      <td><button class="btn btn-secondary btn-xs" data-undo-idx="${idx}">Undo</button></td>
    </tr>
  `).join("") || `<tr><td colspan="3" class="hint">No alias rules saved yet.</td></tr>`;

  renderCategoryManager("rulesCategoryManagerHost");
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
  const dSel = document.getElementById("drawerCategorySelect");
  if (dSel) {
    dSel.innerHTML = buildCategoryOptionsHtml(p.entity_group);
    dSel.value = p.entity_group;
  }
  document.getElementById("drawerIn").textContent = fmtINR(p.total_deposits);
  document.getElementById("drawerOut").textContent = fmtINR(p.total_withdrawals);
  document.getElementById("drawerNet").textContent = `${fmtINR(p.net_difference)} (${p.status})`;
  document.getElementById("drawerRemarkInput").value = p.remark || "";
  document.getElementById("drawerChannels").innerHTML = p.channel_breakdown.map(
    (c) => `<span class="tag">${esc(c.channel)}: In ${fmtINR(c.deposits)} / Out ${fmtINR(c.withdrawals)} (${c.count})</span>`
  ).join("");

  renderDrawerBody(p);
  document.getElementById("partyModal").classList.remove("hidden");
}

function renderDrawerBody(p) {
  const wrap = document.getElementById("drawerTableWrap");
  if (state.drawerMode === "month") {
    wrap.innerHTML = `<table class="data-table"><colgroup><col style="width:20%"/><col style="width:16%"/><col style="width:10%"/><col style="width:18%"/><col style="width:18%"/><col style="width:18%"/></colgroup><thead><tr><th>Month</th><th>FY</th><th class="num">Txns</th><th class="num">In</th><th class="num">Out</th><th class="num">Net</th></tr></thead><tbody>` +
      p.monthly_breakdown.map((m) => `<tr><td><strong>${esc(m.month_label)}</strong></td><td>${esc(m.fy)}</td><td class="num">${m.count}</td><td class="num text-green">${fmtINR(m.deposits)}</td><td class="num text-red">${fmtINR(m.withdrawals)}</td><td class="num"><strong>${fmtINR(m.net)}</strong></td></tr>`).join("") +
      `</tbody></table>`;
    renderPager("drawerPager", { page: 1, totalPages: 1, total: 0, pageSize: 100 });
  } else if (state.drawerMode === "year") {
    wrap.innerHTML = `<table class="data-table"><colgroup><col style="width:28%"/><col style="width:12%"/><col style="width:20%"/><col style="width:20%"/><col style="width:20%"/></colgroup><thead><tr><th>Financial Year</th><th class="num">Txns</th><th class="num">In</th><th class="num">Out</th><th class="num">Net</th></tr></thead><tbody>` +
      p.yearly_breakdown.map((y) => `<tr><td><strong>${esc(y.fy)}</strong></td><td class="num">${y.count}</td><td class="num text-green">${fmtINR(y.deposits)}</td><td class="num text-red">${fmtINR(y.withdrawals)}</td><td class="num"><strong>${fmtINR(y.net)}</strong></td></tr>`).join("") +
      `</tbody></table>`;
    renderPager("drawerPager", { page: 1, totalPages: 1, total: 0, pageSize: 100 });
  } else {
    wrap.innerHTML = `<table class="data-table"><colgroup><col style="width:10%"/><col style="width:14%"/><col style="width:10%"/><col style="width:10%"/><col style="width:10%"/><col style="width:11%"/><col style="width:23%"/><col style="width:12%"/></colgroup><thead><tr><th>Date</th><th>Account</th><th>Channel</th><th class="num">In</th><th class="num">Out</th><th class="num">Party Net</th><th>Particulars</th><th>Action</th></tr></thead><tbody>` +
      p.transactions.map((t) => {
        const rawDiff = t.raw_party && String(t.raw_party).trim().toUpperCase() !== String(t.party_name || "").trim().toUpperCase();
        const rmTitle = rawDiff
          ? `Remove from this party and restore '${String(t.raw_party).trim().toUpperCase()}'`
          : "Remove from this party (split into its own party)";
        return `<tr><td>${esc(t.date_display)}</td><td>${esc(t.account_label || t.source_file)}</td><td><span class="tag">${esc(t.channel)}</span></td><td class="num text-green">${t.deposit > 0 ? fmtINR(t.deposit) : ""}</td><td class="num text-red">${t.withdrawal > 0 ? fmtINR(t.withdrawal) : ""}</td><td class="num"><strong>${fmtINR(t.running_party_net)}</strong></td><td>${esc(t.particulars)}</td><td style="white-space:nowrap"><button type="button" class="btn btn-xs btn-secondary" data-drawer-edit-txn="${esc(t.txn_id)}" title="Edit transaction (party, category, particulars, amount)">Edit</button> <button type="button" class="btn btn-xs btn-danger" data-drawer-remove-txn="${esc(t.txn_id)}" title="${esc(rmTitle)}">Remove</button></td></tr>`;
      }).join("") +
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

function openPickClientModal(d) {
  const modal = document.getElementById("pickClientModal");
  const listEl = document.getElementById("pickClientList");
  if (!modal || !listEl) return;
  const clients = (d && d.clients) || [];
  const suggested = (d && d.suggested_client_id) || "";
  listEl.innerHTML = clients.map((c) => {
    const subParts = [];
    if (c.pan) subParts.push(`PAN: ${c.pan}`);
    if (c.gstin) subParts.push(`GSTIN: ${c.gstin}`);
    const isLast = c.id === suggested;
    return `
      <button type="button" class="pick-client-card" data-cid="${esc(c.id)}">
        <div>
          <div><strong>${esc(c.name)}</strong></div>
          ${subParts.length ? `<div class="pick-client-meta">${esc(subParts.join(" · "))}</div>` : ""}
        </div>
        <div style="display:flex;align-items:center;gap:6px">
          ${isLast ? `<span class="tag">Last Used</span>` : ""}
          <span class="btn btn-primary btn-sm">Open →</span>
        </div>
      </button>
    `;
  }).join("");
  modal.classList.remove("hidden");
}

async function selectClientById(cid, { onCancelRevertEl = null } = {}) {
  const selClient = document.getElementById("selClient");
  const prevCid = (state.data && state.data.active_client_id) || "";
  if (!cid || state.isSwitchingClient) {
    if (onCancelRevertEl) onCancelRevertEl.value = prevCid;
    return false;
  }

  state.isSwitchingClient = true;
  if (selClient) selClient.disabled = true;
  state.clientSwitchSeq += 1;
  const seq = state.clientSwitchSeq;
  abortInFlightFetches();

  try {
    const res = await fetch("/api/clients/select?scope=all&include_state=1", {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ client_id: cid }),
    });
    let out = null;
    try {
      out = await res.json();
    } catch (_) {
      out = null;
    }
    if (!res.ok || !out || !out.ok) {
      throw new Error((out && out.error) || `Failed to switch client (HTTP ${res.status})`);
    }
    if (seq !== state.clientSwitchSeq) return false;

    state.selectedParties.clear();
    state.txnById.clear();
    state.txnFilter = "ALL";
    resetPages();
    closePartyDrawer();
    state.filter = defaultFilterState();
    state.partyFilter = "ALL";
    state.partyStatusFilter = "";
    state.ycFilter = "ALL";
    const inpSearch = document.getElementById("inpSearch");
    if (inpSearch) inpSearch.value = "";

    const pm = document.getElementById("pickClientModal");
    if (pm) pm.classList.add("hidden");

    if (out.state) applyStatePayload(out.state);
    else await fetchState();
    return true;
  } catch (err) {
    if (onCancelRevertEl) onCancelRevertEl.value = prevCid;
    showToast((err && err.message) || "Failed to switch client");
    return false;
  } finally {
    state.isSwitchingClient = false;
    const hasClients = Boolean(state.data && state.data.clients && state.data.clients.length);
    if (selClient) selClient.disabled = !hasClients;
  }
}

function closePartyDrawer() {
  state.drawerParty = null;
  state.drawerPartyData = null;
  state.drawerPage = 1;
  document.getElementById("partyModal").classList.add("hidden");
}

async function removeTxnFromPartyDrawer(txnId) {
  const t = state.txnById.get(txnId);
  if (!t) return;
  const curParty = String(t.party_name || state.drawerParty || "").trim().toUpperCase();
  const rawParty = String(t.raw_party || "").trim().toUpperCase();
  const hasDistinctRaw = Boolean(rawParty && rawParty !== curParty);
  const targetParty = hasDistinctRaw ? rawParty : suggestSplitPartyName(curParty);

  const ok = await askConfirm(
    "Remove Transaction from Party",
    `Move this ${t.date_display} transaction (${t.deposit > 0 ? fmtINR(t.deposit) : fmtINR(t.withdrawal)}) out of "${curParty}" into "${targetParty}"?\n\nOnly this transaction will be moved and locked so it stays separated. Other transactions in "${curParty}" will not be changed.`,
    `Move to ${targetParty}`,
    "btn-danger-solid"
  );
  if (!ok) return;

  try {
    const qs = buildFilterQuery() + "&include_state=1";
    const res = await fetch("/api/transaction/override?" + qs, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        txn_id: t.txn_id,
        party_name: targetParty,
        entity_group: t.entity_group,
        apply_to_all_raw: false,
      }),
    });
    const out = await res.json();
    if (!res.ok) {
      showToast(out.error || "Failed to remove transaction from party");
      return;
    }
    if (hasDistinctRaw) {
      // Dismiss this pair so it is not re-suggested in Merge Suggestions
      fetch("/api/rules/dismiss-suggestion", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ a: curParty, b: rawParty }),
      }).catch(() => {});
    }
    showToast(`Moved transaction to "${targetParty}"`);
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
  } catch (err) {
    showToast("Failed to remove transaction from party");
  }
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
  try {
    const res = await fetch("/api/files/toggle", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file_name: fileName, excluded }),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(out.error || `Failed to update ${fileName}`);
      fetchState();
      return;
    }
    showToast(excluded ? `Excluded ${fileName}` : `Included ${fileName}`);
    fetchState();
  } catch (err) {
    showToast("Failed to update statement: " + ((err && err.message) || "network error"));
    fetchState();
  }
};

window.saveStatementMode = async function (btn) {
  const bar = btn && btn.closest(".stmt-mode-bar");
  if (!bar) return;
  const sourceFile = bar.dataset.file || "";
  const accountType = (bar.querySelector(".stmt-acct-type")?.value || "").trim();
  const balanceMode = (bar.querySelector(".stmt-bal-mode")?.value || "auto").trim();
  const swapDrCr = Boolean(bar.querySelector(".stmt-swap-drcr")?.checked);
  if (!sourceFile) return;

  btn.disabled = true;
  try {
    const res = await fetch("/api/statement/mode?" + buildFilterQuery() + "&include_state=1", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source_file: sourceFile,
        account_type: accountType,
        balance_mode: balanceMode,
        swap_dr_cr: swapDrCr,
      }),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(out.error || "Failed to update statement mode");
      return;
    }
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
    showToast(`Updated account/sign mode for ${sourceFile}`);
  } catch (err) {
    showToast("Failed to update statement mode: " + ((err && err.message) || "network error"));
  } finally {
    btn.disabled = false;
  }
};

window.confirmDeleteUploadedFile = async function (fn) {
  const ok = await askConfirm(
    "Remove Statement & Transactions?",
    `Remove "${fn}" from this client's workspace? This deletes the uploaded file, all imported transactions belonging to it, and any manual edits for that statement.`,
    "Remove Statement"
  );
  if (!ok) return;
  try {
    const res = await fetch("/api/files/" + encodeURIComponent(fn), { method: "DELETE" });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(out.error || `Failed to remove ${fn}`);
      return;
    }
    showToast("Removed " + fn + " and its transactions");
    fetchState();
  } catch (err) {
    showToast("Failed to remove statement: " + ((err && err.message) || "network error"));
  }
};

window.confirmDeleteVaultEntry = async function (id, label) {
  const ok = await askConfirm("Forget Saved Password?", `Remove stored password for "${label}" from this client's encrypted vault?`, "Forget Password");
  if (!ok) return;
  try {
    const res = await fetch("/api/vault/" + encodeURIComponent(id), { method: "DELETE" });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(out.error || "Failed to delete stored password");
      return;
    }
    showToast("Stored password forgotten");
    fetchState();
  } catch (err) {
    showToast("Failed to delete stored password: " + ((err && err.message) || "network error"));
  }
};

window.saveAccountHomeBranch = async function (acctNo, btn) {
  const inp = btn.parentElement.querySelector(".acct-hb-inp");
  const branch = inp ? inp.value.trim() : "";
  if (!branch) return;
  try {
    const res = await fetch("/api/settings/home-branch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ account_no: acctNo, home_branch: branch }),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(out.error || "Failed to update home branch");
      return;
    }
    showToast(`Home branch updated for ..${acctNo.slice(-4)}`);
    fetchState();
  } catch (err) {
    showToast("Failed to update home branch: " + ((err && err.message) || "network error"));
  }
};

window.jumpToMonth = function (monthKey) {
  state.filter.scope = "month";
  state.filter.month = monthKey;
  switchTab("party-tally");
  fetchState();
};

async function acceptSuggestionByIdx(idx, btn) {
  const sugs = (state.data && state.data.merge_suggestions) || [];
  const s = sugs[idx];
  if (!s) return;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Merging...";
  }
  try {
    const qs = buildFilterQuery() + "&include_state=1";
    const res = await fetch("/api/rules/merge?" + qs, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sources: [s.a, s.b], canonical: s.suggested_canonical }),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(out.error || "Merge failed");
      return;
    }
    showToast(`Merged into "${s.suggested_canonical}"`);
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
  } catch (err) {
    showToast("Merge failed: " + err.message);
  }
}

async function dismissSuggestionByIdx(idx, btn) {
  const sugs = (state.data && state.data.merge_suggestions) || [];
  const s = sugs[idx];
  if (!s) return;
  if (btn) btn.disabled = true;
  try {
    const qs = buildFilterQuery() + "&include_state=1";
    const res = await fetch("/api/rules/dismiss-suggestion?" + qs, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ a: s.a, b: s.b }),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (btn) btn.disabled = false;
      showToast(out.error || "Failed to ignore suggestion");
      return;
    }
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
  } catch (err) {
    if (btn) btn.disabled = false;
    showToast("Failed to ignore suggestion: " + ((err && err.message) || "network error"));
  }
}

async function mergeAllSuggestions(btn) {
  const sugs = (state.data && state.data.merge_suggestions) || [];
  if (!sugs.length) return;
  const ok = await askConfirm(
    "Merge All Suggestions?",
    `Automatically merge all ${sugs.length} suggested party variant pair(s) (< 90%)? You can undo any merged alias later in Rules & Import.`,
    `Merge All (${sugs.length})`,
    "btn-primary"
  );
  if (!ok) return;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Merging All...";
  }
  const origLabel = `Merge All (${sugs.length})`;
  try {
    const qs = buildFilterQuery() + "&include_state=1";
    const res = await fetch("/api/rules/merge-all?" + qs, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ min_score: 84 }),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok || out.error) {
      showToast(out.error || `Merge All failed (HTTP ${res.status})`);
      if (btn) {
        btn.disabled = false;
        btn.textContent = origLabel;
      }
      return;
    }
    showToast(`Merged ${out.merged_count || 0} party variant(s)`);
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
  } catch (err) {
    showToast(`Merge All error: ${err.message || err}`);
    if (btn) {
      btn.disabled = false;
      btn.textContent = origLabel;
    }
  }
}

window.promptUnlockExisting = function (fileName) {
  state.pendingPasswordAction = { type: "existing", fileName };
  document.getElementById("pwModalMsg").textContent = `"${fileName}" is password-protected. Enter its password to unlock.`;
  document.getElementById("inpPdfPassword").value = "";
  const skipBtn = document.getElementById("btnSkipPdfPassword");
  const cancelBtn = document.getElementById("btnCancelPdfPassword");
  if (skipBtn) skipBtn.classList.add("hidden");
  if (cancelBtn) cancelBtn.textContent = "Cancel";
  document.getElementById("passwordModal").classList.remove("hidden");
  document.getElementById("inpPdfPassword").focus();
};

function updateEditBalancePreview() {
  const t = state.editingTxn;
  if (!t) return;
  const typeVal = document.getElementById("editTxnType").value;
  const amtRaw = document.getElementById("editTxnAmount").value;
  const amtNum = Number(amtRaw);
  const openingInp = document.getElementById("editTxnOpening");

  let prevBal = t.prev_balance;
  if (t.is_first_row_in_statement && openingInp && openingInp.value.trim() !== "") {
    const ob = Number(openingInp.value);
    if (!Number.isNaN(ob)) prevBal = ob;
  }

  const previewEl = document.getElementById("editTxnBalPreview");
  if (prevBal === null || prevBal === undefined || Number.isNaN(amtNum)) {
    previewEl.classList.remove("is-mismatch");
    previewEl.innerHTML = `<strong>Original Parsed Balance:</strong> ${fmtINR(t.original_balance ?? t.balance)}`;
    return;
  }

  const newBal = typeVal === "DEPOSIT" ? (prevBal + amtNum) : (prevBal - amtNum);
  const opSym = typeVal === "DEPOSIT" ? "+" : "−";
  const origBal = t.original_balance ?? t.balance;
  const mismatchHtml = t.has_balance_mismatch
    ? `<div class="text-red" style="margin-top:4px"><strong>Current Status:</strong> Mismatch (${esc(t.mismatch_note)})</div>`
    : `<div class="text-green" style="margin-top:4px"><strong>Current Status:</strong> Running balance matches</div>`;

  previewEl.classList.toggle("is-mismatch", !!t.has_balance_mismatch);
  previewEl.innerHTML = `
    <div><strong>Previous Row Balance:</strong> ${fmtBalText(prevBal)}</div>
    <div><strong>Auto-Calculated Balance:</strong> ${fmtBalText(prevBal)} ${opSym} ${fmtINR(amtNum)} = <strong class="text-navy">${fmtBalText(newBal)}</strong></div>
    <div class="hint">Original Parsed Balance: ${fmtBalText(origBal, t.balance_type)}</div>
    ${mismatchHtml}
  `;
}

window.openEditTxn = function (txnId) {
  const t = state.txnById.get(txnId);
  if (!t) return;
  state.editingTxn = t;
  state.editingTxnOrig = {
    particulars: t.particulars || "",
    party_name: t.party_name || "",
    entity_group: t.entity_group || "",
  };

  const isDep = t.deposit > 0 && Number(t.withdrawal) === 0;
  const amt = isDep ? Number(t.deposit) : Number(t.withdrawal);
  document.getElementById("editTxnDesc").textContent = `${t.date_display} • ${t.source_file}${t.is_manual_row ? " • Manual Row" : ""}`;
  document.getElementById("editTxnParticulars").value = t.particulars || "";

  const origHint = document.getElementById("editTxnOrigPartHint");
  if (!t.is_manual_row && t.original_particulars && t.original_particulars !== t.particulars) {
    origHint.textContent = `Original parsed particulars: ${t.original_particulars}`;
    origHint.classList.remove("hidden");
  } else {
    origHint.textContent = "";
    origHint.classList.add("hidden");
  }

  const manualFields = document.getElementById("editTxnManualFields");
  if (t.is_manual_row) {
    manualFields.classList.remove("hidden");
    document.getElementById("editTxnDate").value = t.date || "";
    document.getElementById("editTxnChq").value = t.chq_no || "";
  } else {
    manualFields.classList.add("hidden");
    document.getElementById("editTxnDate").value = "";
    document.getElementById("editTxnChq").value = "";
  }

  document.getElementById("editTxnType").value = isDep ? "DEPOSIT" : "WITHDRAWAL";
  document.getElementById("editTxnAmount").value = amt.toFixed(2);
  document.getElementById("editTxnCascade").checked = false;

  const openWrap = document.getElementById("editTxnOpeningWrap");
  const openInp = document.getElementById("editTxnOpening");
  if (t.is_first_row_in_statement) {
    openWrap.classList.remove("hidden");
    const ovMap = (state.data && state.data.rules && state.data.rules.statement_opening_overrides) || {};
    openInp.value = ovMap[t.source_file] !== undefined ? ovMap[t.source_file] : (t.prev_balance !== null && t.prev_balance !== undefined ? Number(t.prev_balance).toFixed(2) : "");
  } else {
    openWrap.classList.add("hidden");
    openInp.value = "";
  }

  document.getElementById("editTxnParty").value = t.party_name;
  const grpSel = document.getElementById("editTxnGroup");
  grpSel.innerHTML = buildCategoryOptionsHtml(t.entity_group);
  grpSel.value = t.entity_group;
  document.getElementById("editTxnRemark").value = t.remark || "";
  document.getElementById("editTxnApplyAll").checked = false;
  document.getElementById("btnResetTxnOverride").classList.toggle("hidden", t.is_manual_row || !t.is_manually_edited);
  document.getElementById("btnDeleteManualTxn").classList.toggle("hidden", !t.is_manual_row);

  updateEditBalancePreview();
  document.getElementById("editTxnModal").classList.remove("hidden");
};

function updateAddTxnBalancePreview() {
  const previewEl = document.getElementById("addTxnBalPreview");
  const posVal = document.getElementById("addTxnPosition").value;
  const dateVal = document.getElementById("addTxnDate").value;
  const typeVal = document.getElementById("addTxnType").value;
  const amtNum = Number(document.getElementById("addTxnAmount").value);
  const autoBal = document.getElementById("addTxnAutoBal").checked;
  const rows = state.addTxnRows || [];

  let prevRow = null;
  if (posVal === "__START__") {
    prevRow = null;
  } else if (posVal === "__END__") {
    prevRow = rows.length ? rows[rows.length - 1] : null;
  } else if (posVal) {
    prevRow = rows.find((r) => r.txn_id === posVal) || null;
  } else if (dateVal && rows.length) {
    for (let i = rows.length - 1; i >= 0; i--) {
      if (rows[i].date <= dateVal) {
        prevRow = rows[i];
        break;
      }
    }
  }

  const prevBal = prevRow && prevRow.balance !== null && prevRow.balance !== undefined ? Number(prevRow.balance) : 0;
  if (!autoBal) {
    const manBal = Number(document.getElementById("addTxnBalance").value);
    const balTxt = Number.isNaN(manBal) ? "—" : fmtBalText(manBal);
    previewEl.innerHTML = `<div><strong>Previous Row Balance:</strong> ${prevRow ? fmtBalText(prevBal) : "₹0.00 (Beginning)"}</div><div><strong>Printed Balance:</strong> <strong class="text-navy">${balTxt}</strong></div>`;
    return;
  }
  if (Number.isNaN(amtNum) || document.getElementById("addTxnAmount").value.trim() === "") {
    previewEl.innerHTML = `<div><strong>Previous Row Balance:</strong> ${prevRow ? `${fmtBalText(prevBal)} (${esc(prevRow.date_display)})` : "₹0.00 (Start of Statement)"}</div><div class="hint">Enter an amount to preview the auto-calculated running balance.</div>`;
    return;
  }
  const newBal = typeVal === "DEPOSIT" ? (prevBal + amtNum) : (prevBal - amtNum);
  const opSym = typeVal === "DEPOSIT" ? "+" : "−";
  previewEl.innerHTML = `
    <div><strong>Previous Row Balance:</strong> ${prevRow ? `${fmtBalText(prevBal)} (${esc(prevRow.date_display)} · Row #${prevRow.stmt_seq})` : "₹0.00 (Start of Statement)"}</div>
    <div><strong>Auto-Calculated Balance:</strong> ${fmtBalText(prevBal)} ${opSym} ${fmtINR(amtNum)} = <strong class="text-navy">${fmtBalText(newBal)}</strong></div>
  `;
}

async function loadAddTxnStatementRows() {
  const sf = document.getElementById("addTxnStatement").value;
  const posSel = document.getElementById("addTxnPosition");
  if (!sf) {
    state.addTxnRows = [];
    posSel.innerHTML = `<option value="">Auto by Date</option><option value="__START__">Before Row 1</option><option value="__END__">At End</option>`;
    updateAddTxnBalancePreview();
    return;
  }
  try {
    const res = await fetch("/api/statement/rows?file=" + encodeURIComponent(sf));
    const data = await res.json();
    const rows = (data && data.rows) || [];
    state.addTxnRows = rows;
    const opts = [
      `<option value="">Auto by Date</option>`,
      `<option value="__START__">Before Row 1 (Start of Statement)</option>`,
      `<option value="__END__">At End of Statement</option>`,
    ];
    rows.forEach((r) => {
      const partShort = String(r.particulars || "").slice(0, 34);
      const mmTag = r.has_balance_mismatch ? " [MISMATCH BEFORE HERE]" : "";
      opts.push(`<option value="${esc(r.txn_id)}">After #${r.stmt_seq} (${esc(r.date_display)}) ${esc(partShort)}${mmTag}</option>`);
    });
    posSel.innerHTML = opts.join("");
    if (rows.length && !document.getElementById("addTxnDate").value) {
      document.getElementById("addTxnDate").value = rows[rows.length - 1].date || "";
    }
  } catch (err) {
    state.addTxnRows = [];
  }
  updateAddTxnBalancePreview();
}

function openAddTxnModal() {
  const stmts = (state.data && state.data.statements) || [];
  if (!stmts.length) {
    showToast("Import a statement first before adding a missing row.");
    return;
  }
  const selStmt = document.getElementById("addTxnStatement");
  selStmt.innerHTML = stmts.map((s) => `<option value="${esc(s.source_file)}">${esc(s.source_file)} (${esc(s.account_label || s.bank_name)})</option>`).join("");
  if (state.filter.scope === "file" && state.filter.file && stmts.some((s) => s.source_file === state.filter.file)) {
    selStmt.value = state.filter.file;
  }
  document.getElementById("addTxnDate").value = "";
  document.getElementById("addTxnType").value = "WITHDRAWAL";
  document.getElementById("addTxnAmount").value = "";
  document.getElementById("addTxnParticulars").value = "";
  document.getElementById("addTxnChq").value = "";
  document.getElementById("addTxnAutoBal").checked = true;
  document.getElementById("addTxnBalanceWrap").classList.add("hidden");
  document.getElementById("addTxnBalance").value = "";
  document.getElementById("addTxnCascade").checked = false;
  document.getElementById("addTxnParty").value = "";
  document.getElementById("addTxnGroup").value = "";
  document.getElementById("addTxnRemark").value = "";
  document.getElementById("addTxnModal").classList.remove("hidden");
  loadAddTxnStatementRows();
}

function _blankManualRow(defaultDate = "") {
  return {
    date: defaultDate,
    particulars: "",
    chq_no: "",
    withdrawal: "",
    deposit: "",
    balance: "0.00",
    balance_overridden: false,
  };
}

function recalcManualStatementRows() {
  const obRaw = document.getElementById("msOpeningBal").value.trim();
  const opening = obRaw === "" ? 0 : (parseFloat(obRaw) || 0);
  const balMode = document.getElementById("msBalanceMode").value || "standard";
  const liabMode = balMode === "liability_positive";

  let running = opening;
  let totWd = 0;
  let totDep = 0;
  let overriddenCount = 0;
  let mismatchCount = 0;

  state.manualStmtRows.forEach((row, idx) => {
    const wd = parseFloat(row.withdrawal) || 0;
    const dep = parseFloat(row.deposit) || 0;
    totWd += wd;
    totDep += dep;

    const expected = Math.round((liabMode ? (running + wd - dep) : (running + dep - wd)) * 100) / 100;
    if (!row.balance_overridden) {
      row.balance = expected.toFixed(2);
    }
    const balVal = parseFloat(row.balance);
    const hasNumBal = !Number.isNaN(balVal);
    const isMismatch = row.balance_overridden && (!hasNumBal || Math.abs(balVal - expected) > 0.005);
    if (row.balance_overridden) overriddenCount += 1;
    if (isMismatch) mismatchCount += 1;
    running = hasNumBal ? balVal : expected;

    const tr = document.querySelector(`#msRowsBody tr[data-idx="${idx}"]`);
    if (tr) {
      const balInp = tr.querySelector(".ms-col-bal");
      const rstBtn = tr.querySelector(".ms-reset-bal");
      if (balInp) {
        if (!row.balance_overridden) balInp.value = row.balance;
        balInp.classList.toggle("ms-bal-overridden", !!row.balance_overridden);
        balInp.classList.toggle("ms-bal-mismatch", !!isMismatch);
        balInp.title = isMismatch
          ? `Overridden (formula expected ${expected.toFixed(2)})`
          : (row.balance_overridden ? "Manually overridden balance" : "Auto-calculated balance");
      }
      if (rstBtn) rstBtn.classList.toggle("hidden", !row.balance_overridden);
    }
  });

  const bar = document.getElementById("msSummaryBar");
  if (bar) {
    const statusTag = mismatchCount > 0
      ? `<span class="tag status-paid">${mismatchCount} overridden row(s) differ from running math</span>`
      : (overriddenCount > 0
        ? `<span class="tag status-tallied">Balanced ✓ (${overriddenCount} overridden)</span>`
        : `<span class="tag status-tallied">Balanced ✓ (Auto-calculated)</span>`);
    bar.innerHTML = `
      <span>Opening: <strong>${fmtINR(opening)}</strong></span>
      <span>Total Debits: <strong class="text-red">${fmtINR(totWd)}</strong></span>
      <span>Total Credits: <strong class="text-green">${fmtINR(totDep)}</strong></span>
      <span>Closing: <strong>${fmtINR(running)}</strong></span>
      <span>Rows: <strong>${state.manualStmtRows.length}</strong></span>
      ${statusTag}
    `;
  }
}

function renderManualStmtRows() {
  const tbody = document.getElementById("msRowsBody");
  tbody.innerHTML = state.manualStmtRows.map((row, idx) => `
    <tr data-idx="${idx}">
      <td class="hint" style="text-align:center">${idx + 1}</td>
      <td><input type="date" class="control ms-col-date" value="${esc(row.date || "")}" /></td>
      <td><input type="text" class="control ms-col-part" value="${esc(row.particulars || "")}" placeholder="NEFT / UPI / Cash / Interest..." /></td>
      <td><input type="number" step="0.01" min="0" class="control num ms-col-wd" value="${esc(row.withdrawal || "")}" placeholder="0.00" /></td>
      <td><input type="number" step="0.01" min="0" class="control num ms-col-dep" value="${esc(row.deposit || "")}" placeholder="0.00" /></td>
      <td>
        <div class="ms-bal-cell">
          <input type="number" step="0.01" class="control ms-col-bal" value="${esc(row.balance || "")}" />
          <button type="button" class="ms-reset-bal ${row.balance_overridden ? "" : "hidden"}" title="Restore auto-calculated balance">↺</button>
        </div>
      </td>
      <td>
        <div class="ms-row-actions">
          <button type="button" class="btn btn-secondary btn-xs ms-row-ins" title="Insert row below">+</button>
          <button type="button" class="btn btn-danger btn-xs ms-row-del" title="Remove row">✕</button>
        </div>
      </td>
    </tr>
  `).join("");

  tbody.querySelectorAll("tr").forEach((tr) => {
    const idx = Number(tr.dataset.idx);
    tr.querySelector(".ms-col-date").addEventListener("input", (e) => {
      state.manualStmtRows[idx].date = e.target.value;
    });
    tr.querySelector(".ms-col-part").addEventListener("input", (e) => {
      state.manualStmtRows[idx].particulars = e.target.value;
    });
    tr.querySelector(".ms-col-wd").addEventListener("input", (e) => {
      state.manualStmtRows[idx].withdrawal = e.target.value;
      recalcManualStatementRows();
    });
    tr.querySelector(".ms-col-dep").addEventListener("input", (e) => {
      state.manualStmtRows[idx].deposit = e.target.value;
      recalcManualStatementRows();
    });
    tr.querySelector(".ms-col-bal").addEventListener("input", (e) => {
      state.manualStmtRows[idx].balance_overridden = true;
      state.manualStmtRows[idx].balance = e.target.value;
      recalcManualStatementRows();
    });
    tr.querySelector(".ms-reset-bal").addEventListener("click", () => {
      state.manualStmtRows[idx].balance_overridden = false;
      recalcManualStatementRows();
    });
    tr.querySelector(".ms-row-ins").addEventListener("click", () => {
      const defDate = state.manualStmtRows[idx].date || document.getElementById("msStartDate").value || "";
      state.manualStmtRows.splice(idx + 1, 0, _blankManualRow(defDate));
      renderManualStmtRows();
      const nxt = document.querySelector(`#msRowsBody tr[data-idx="${idx + 1}"] .ms-col-part`);
      if (nxt) nxt.focus();
    });
    tr.querySelector(".ms-row-del").addEventListener("click", () => {
      if (state.manualStmtRows.length <= 1) {
        state.manualStmtRows[0] = _blankManualRow(document.getElementById("msStartDate").value || "");
      } else {
        state.manualStmtRows.splice(idx, 1);
      }
      renderManualStmtRows();
    });
  });

  recalcManualStatementRows();
}

function addManualStmtRows(count = 1, focusNew = false) {
  const startIdx = state.manualStmtRows.length;
  const lastDate = startIdx > 0
    ? (state.manualStmtRows[startIdx - 1].date || document.getElementById("msStartDate").value || "")
    : (document.getElementById("msStartDate").value || "");
  for (let i = 0; i < count; i += 1) {
    state.manualStmtRows.push(_blankManualRow(lastDate));
  }
  renderManualStmtRows();
  if (focusNew) {
    const target = document.querySelector(`#msRowsBody tr[data-idx="${startIdx}"] .ms-col-date`);
    if (target) target.focus();
  }
}

async function openManualStatementModal(sourceFile = null) {
  if (!state.data || !state.data.active_client_id) {
    showToast("Create or select a client profile first.");
    return;
  }
  const prof = state.data.client_profile || {};
  state.manualStmtEditing = sourceFile || null;

  if (!sourceFile) {
    document.getElementById("manualStmtModalTitle").textContent = "Create New Statement";
    document.getElementById("btnSaveManualStmt").textContent = "Save Statement";
    document.getElementById("msName").value = "";
    document.getElementById("msStartDate").value = "";
    document.getElementById("msEndDate").value = "";
    document.getElementById("msOpeningBal").value = "";
    document.getElementById("msAccountHolder").value = prof.name || "";
    document.getElementById("msAccountNo").value = "";
    document.getElementById("msBankName").value = "";
    document.getElementById("msBranch").value = prof.default_home_branch || "SHILLONG";
    document.getElementById("msAccountType").value = "SAVINGS";
    document.getElementById("msBalanceMode").value = "standard";
    state.manualStmtRows = [_blankManualRow("")];
    renderManualStmtRows();
    document.getElementById("manualStmtModal").classList.remove("hidden");
    document.getElementById("msName").focus();
    return;
  }

  try {
    const res = await fetch("/api/statement/manual/" + encodeURIComponent(sourceFile));
    const out = await res.json();
    if (!res.ok || !out.statement) {
      showToast(out.error || "Could not load manual statement");
      return;
    }
    const s = out.statement;
    document.getElementById("manualStmtModalTitle").textContent = `Edit Statement — ${s.statement_name}`;
    document.getElementById("btnSaveManualStmt").textContent = "Update Statement";
    document.getElementById("msName").value = s.statement_name || "";
    document.getElementById("msStartDate").value = s.start_date || "";
    document.getElementById("msEndDate").value = s.end_date || "";
    document.getElementById("msOpeningBal").value = s.opening_balance || "";
    document.getElementById("msAccountHolder").value = s.account_holder || "";
    document.getElementById("msAccountNo").value = s.account_no || "";
    document.getElementById("msBankName").value = s.bank_name || "";
    document.getElementById("msBranch").value = s.branch || "";
    document.getElementById("msAccountType").value = s.account_type && s.account_type !== "UNKNOWN" ? s.account_type : "SAVINGS";
    document.getElementById("msBalanceMode").value = s.balance_mode === "liability_positive" ? "liability_positive" : "standard";
    state.manualStmtRows = (s.rows && s.rows.length) ? s.rows.map((r) => ({ ...r })) : [_blankManualRow("")];
    renderManualStmtRows();
    document.getElementById("manualStmtModal").classList.remove("hidden");
  } catch (err) {
    showToast("Failed to load statement: " + err.message);
  }
}
window.openManualStatementModal = openManualStatementModal;

async function saveManualStatement() {
  const statementName = document.getElementById("msName").value.trim();
  if (!statementName) {
    showToast("Please enter a Statement Name");
    document.getElementById("msName").focus();
    return;
  }

  // Drop trailing completely untouched blank rows if user added extra empty rows
  const rows = state.manualStmtRows.filter((r) =>
    (r.date || "").trim() || (r.particulars || "").trim() || (r.withdrawal || "").trim() || (r.deposit || "").trim()
  );
  if (!rows.length) {
    showToast("Enter at least one transaction row");
    return;
  }
  for (let i = 0; i < rows.length; i += 1) {
    if (!(rows[i].date || "").trim()) {
      showToast(`Row ${i + 1}: Date is required`);
      return;
    }
    if (!(rows[i].particulars || "").trim()) {
      showToast(`Row ${i + 1}: Transaction Details / Particulars is required`);
      return;
    }
  }

  const payload = {
    statement_name: statementName,
    start_date: document.getElementById("msStartDate").value,
    end_date: document.getElementById("msEndDate").value,
    opening_balance: document.getElementById("msOpeningBal").value.trim(),
    account_holder: document.getElementById("msAccountHolder").value.trim(),
    account_no: document.getElementById("msAccountNo").value.trim(),
    bank_name: document.getElementById("msBankName").value.trim(),
    branch: document.getElementById("msBranch").value.trim(),
    account_type: document.getElementById("msAccountType").value,
    balance_mode: document.getElementById("msBalanceMode").value,
    rows: rows.map((r) => ({
      date: r.date,
      particulars: r.particulars,
      chq_no: r.chq_no || "",
      withdrawal: r.withdrawal,
      deposit: r.deposit,
      balance: r.balance,
      balance_overridden: !!r.balance_overridden,
    })),
  };

  const btn = document.getElementById("btnSaveManualStmt");
  btn.disabled = true;
  try {
    const isEdit = !!state.manualStmtEditing;
    const qs = buildFilterQuery() + "&include_state=1";
    const url = isEdit
      ? `/api/statement/manual/${encodeURIComponent(state.manualStmtEditing)}?${qs}`
      : `/api/statement/manual?${qs}`;
    const res = await fetch(url, {
      method: isEdit ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const out = await res.json();
    if (!res.ok) {
      showToast(out.error || "Failed to save statement");
      return;
    }
    document.getElementById("manualStmtModal").classList.add("hidden");
    showToast(isEdit ? `Updated statement "${out.source_file}"` : `Created statement "${out.source_file}"`);
    if (out.state) applyStatePayload(out.state);
    else fetchState();
  } finally {
    btn.disabled = false;
  }
}

async function savePartyRemark(party, remark) {
  try {
    const res = await fetch("/api/party/remark", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ party, remark }),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(out.error || "Failed to save note for " + party);
      return;
    }
    showToast("Saved note for " + party);
    fetchState();
  } catch (err) {
    showToast("Failed to save note: " + ((err && err.message) || "network error"));
  }
}

function switchTab(tabId) {
  state.activeTab = tabId;
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabId));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === "tab-" + tabId));
  renderActiveTab();
}

function updateUploadProgressUI({ title, detail, percent, visible = true }) {
  const box = document.getElementById("uploadProgress");
  if (!box) return;
  if (!visible) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  document.getElementById("uploadProgressTitle").textContent = title || "Importing...";
  document.getElementById("uploadProgressDetail").textContent = detail || "";
  const pct = Math.max(0, Math.min(100, Math.round(percent || 0)));
  document.getElementById("uploadProgressPct").textContent = `${pct}%`;
  document.getElementById("uploadProgressBar").style.width = `${pct}%`;
}

function resetUploadState({ refresh = false } = {}) {
  state.uploadCancelled = true;
  if (state.uploadAbortController) {
    try { state.uploadAbortController.abort(); } catch (_) {}
    state.uploadAbortController = null;
  }
  state.uploadQueue = [];
  state.pendingPasswordAction = null;
  state.uploadBatchTotal = 0;
  state.uploadBatchDone = 0;
  state.isUploading = false;
  const pwModal = document.getElementById("passwordModal");
  if (pwModal) pwModal.classList.add("hidden");
  updateUploadProgressUI({ visible: false });
  const triggerBtn = document.getElementById("btnTriggerUpload");
  if (triggerBtn) {
    triggerBtn.disabled = false;
    triggerBtn.textContent = "Choose Statement File(s)";
  }
  if (refresh) fetchState();
}

async function skipCurrentLockedUpload() {
  const act = state.pendingPasswordAction;
  if (!act || act.type !== "upload") {
    const pwModal = document.getElementById("passwordModal");
    if (pwModal) pwModal.classList.add("hidden");
    state.pendingPasswordAction = null;
    return;
  }
  const skippedName = act.file ? act.file.name : (state.uploadQueue[0] ? state.uploadQueue[0].name : "file");
  if (state.uploadQueue.length) state.uploadQueue.shift();
  state.uploadBatchDone += 1;
  state.pendingPasswordAction = null;
  document.getElementById("passwordModal").classList.add("hidden");
  showToast(`Skipped ${skippedName} — you can unlock or remove it later from Locked PDF(s)`);
  if (state.uploadQueue.length) {
    await processUploadQueue();
  } else {
    resetUploadState({ refresh: true });
  }
}

function cancelPasswordPrompt() {
  const act = state.pendingPasswordAction;
  if (act && act.type === "upload") {
    resetUploadState({ refresh: true });
    showToast("Import cancelled (already imported files were kept)");
    return;
  }
  state.pendingPasswordAction = null;
  const pwModal = document.getElementById("passwordModal");
  if (pwModal) pwModal.classList.add("hidden");
}

async function uploadPdfWithOptionalPassword(file, password = "", savePassword = false, forceDup = false, fileIdx = 1, totalFiles = 1) {
  const jobId = "job_" + Date.now() + "_" + Math.random().toString(36).slice(2, 8);
  const fd = new FormData();
  fd.append("file", file);
  fd.append("job_id", jobId);
  if (password) fd.append("password", password);
  if (savePassword) fd.append("save_password", "true");
  if (forceDup) fd.append("force", "true");

  updateUploadProgressUI({
    title: `Importing ${fileIdx} of ${totalFiles}: ${file.name}`,
    detail: "Uploading statement...",
    percent: 8,
    visible: true,
  });

  const pollTimer = setInterval(async () => {
    try {
      const pr = await fetch("/api/upload/progress/" + encodeURIComponent(jobId));
      if (!pr.ok) return;
      const info = await pr.json();
      if (state.pendingPasswordAction && state.pendingPasswordAction.type === "upload") return;
      updateUploadProgressUI({
        title: `Importing ${fileIdx} of ${totalFiles}: ${file.name}`,
        detail: info.detail || "Processing...",
        percent: info.percent || 10,
        visible: true,
      });
    } catch (_) {}
  }, 250);

  let res;
  let data;
  state.uploadAbortController = new AbortController();
  try {
    res = await fetch("/api/upload", { method: "POST", body: fd, signal: state.uploadAbortController.signal });
    data = await res.json();
  } catch (err) {
    if (err && err.name === "AbortError") {
      return "cancelled";
    }
    throw err;
  } finally {
    state.uploadAbortController = null;
    clearInterval(pollTimer);
  }

  if (state.uploadCancelled) {
    return "cancelled";
  }

  if (res.status === 409 && data.duplicate) {
    const keepAnyway = await askConfirm(
      "Duplicate Statement Detected",
      `${data.message} Import anyway as a separate file?`,
      "Import Anyway",
      "btn-primary"
    );
    if (keepAnyway) {
      return uploadPdfWithOptionalPassword(file, password, savePassword, true, fileIdx, totalFiles);
    }
    return false;
  }

  if (res.status === 423 && data.password_required) {
    state.pendingPasswordAction = { type: "upload", file, fileIdx, totalFiles };
    updateUploadProgressUI({
      title: `Paused on ${fileIdx} of ${totalFiles}: ${file.name}`,
      detail: "Waiting for password — enter password, skip file, or cancel import.",
      percent: 100,
      visible: true,
    });
    document.getElementById("pwModalMsg").textContent = data.message || `"${file.name}" requires a password.`;
    document.getElementById("inpPdfPassword").value = "";
    const skipBtn = document.getElementById("btnSkipPdfPassword");
    const cancelBtn = document.getElementById("btnCancelPdfPassword");
    if (skipBtn) {
      const rem = Math.max(0, state.uploadQueue.length - 1);
      skipBtn.textContent = rem > 0 ? `Skip This File (${rem} left)` : "Skip This File";
      skipBtn.classList.remove("hidden");
    }
    if (cancelBtn) cancelBtn.textContent = "Cancel Import";
    document.getElementById("passwordModal").classList.remove("hidden");
    document.getElementById("inpPdfPassword").focus();
    return "waiting_password";
  }

  if (!res.ok) {
    showToast(data.error || "Upload failed");
    return false;
  }
  document.getElementById("passwordModal").classList.add("hidden");
  updateUploadProgressUI({
    title: `Imported ${fileIdx} of ${totalFiles}: ${file.name}`,
    detail: `Done (${data.statement ? data.statement.txn_count : 0} transactions)`,
    percent: 100,
    visible: true,
  });
  const autoNote = data.auto_merged_count ? ` • Auto-merged ${data.auto_merged_count} ≥90% variants` : "";
  const contraNote = data.contra_matched_pairs ? ` • Matched ${data.contra_matched_pairs} self-transfer (Contra) pair(s) → Self / Own Account` : "";
  showToast(`Imported ${file.name}${autoNote}${contraNote}`);
  return true;
}

async function processUploadQueue() {
  if (state.isUploading) return;
  state.isUploading = true;
  state.uploadCancelled = false;
  const triggerBtn = document.getElementById("btnTriggerUpload");
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = "Importing...";
  }
  try {
    while (state.uploadQueue.length && !state.uploadCancelled) {
      const fileIdx = state.uploadBatchDone + 1;
      const total = Math.max(state.uploadBatchTotal, fileIdx);
      const file = state.uploadQueue[0];
      const ext = file.name.split(".").pop().toLowerCase();
      if (ext === "pdf") {
        const outcome = await uploadPdfWithOptionalPassword(file, "", false, false, fileIdx, total);
        if (outcome === "waiting_password" || outcome === "cancelled") {
          return;
        }
        state.uploadQueue.shift();
        state.uploadBatchDone += 1;
      } else {
        state.uploadQueue.shift();
        state.uploadBatchDone += 1;
        updateUploadProgressUI({
          title: `Inspecting ${fileIdx} of ${total}: ${file.name}`,
          detail: "Detecting spreadsheet columns...",
          percent: 35,
          visible: true,
        });
        const fd = new FormData();
        fd.append("file", file);
        const res = await fetch("/api/upload/inspect", { method: "POST", body: fd });
        const info = await res.json();
        if (!res.ok) {
          showToast(info.error || "Could not inspect " + file.name);
        } else if (info.auto_detected) {
          const meta = info.detected_metadata || {};
          updateUploadProgressUI({
            title: `Importing ${fileIdx} of ${total}: ${file.name}`,
            detail: `Auto-detected ${meta.bank_name || "bank"} statement...`,
            percent: 65,
            visible: true,
          });
          const ufd = new FormData();
          ufd.append("file", file);
          ufd.append("mapping", JSON.stringify({
            header_row_index: info.header_row_index,
            column_map: info.suggested_mapping,
            bank_name: meta.bank_name || "Imported Statement",
            account_no: meta.account_no || "",
            account_type: meta.account_type || "UNKNOWN",
          }));
          let uRes = await fetch("/api/upload", { method: "POST", body: ufd });
          let uData = await uRes.json().catch(() => ({}));
          if (uRes.status === 409 && uData.duplicate) {
            const keepAnyway = await askConfirm(
              "Duplicate Statement Detected",
              `${uData.message} Import anyway as a separate file?`,
              "Import Anyway",
              "btn-primary"
            );
            if (keepAnyway) {
              ufd.append("force", "true");
              uRes = await fetch("/api/upload", { method: "POST", body: ufd });
              uData = await uRes.json().catch(() => ({}));
            } else {
              continue;
            }
          }
          if (!uRes.ok) {
            showToast(uData.error || "Import failed for " + file.name);
          } else {
            showToast(`Imported ${file.name} (${meta.bank_name || "Statement"})`);
          }
        } else {
          await openMappingModal(file, info);
        }
      }
    }
  } catch (err) {
    showToast("Import error: " + ((err && err.message) || "failed"));
    state.uploadQueue = [];
    state.pendingPasswordAction = null;
  } finally {
    state.isUploading = false;
    if (!state.pendingPasswordAction && triggerBtn) {
      triggerBtn.disabled = false;
      triggerBtn.textContent = "Choose Statement File(s)";
    }
    if (!state.pendingPasswordAction) {
      state.uploadBatchTotal = 0;
      state.uploadBatchDone = 0;
      updateUploadProgressUI({ visible: false });
    }
  }
  if (!state.pendingPasswordAction && !state.uploadCancelled) {
    fetchState();
  }
}

function enqueueFiles(fileList) {
  const arr = Array.from(fileList || []);
  if (!arr.length) return;
  if (!state.isUploading && !state.pendingPasswordAction && state.uploadQueue.length === 0) {
    state.uploadBatchTotal = 0;
    state.uploadBatchDone = 0;
    state.uploadCancelled = false;
  }
  state.uploadBatchTotal += arr.length;
  state.uploadQueue.push(...arr);
  if (!state.pendingPasswordAction) {
    processUploadQueue();
  }
}

function openMappingModal(file, info) {
  return new Promise((resolve) => {
    const modal = document.getElementById("mapModal");
    let settled = false;
    const finish = (imported) => {
      if (settled) return;
      settled = true;
      modal.classList.add("hidden");
      modal._onDismiss = null;
      resolve(imported);
    };
    modal._onDismiss = () => finish(false);
    modal.querySelectorAll(".modal-close").forEach((b) => {
      b.onclick = () => finish(false);
    });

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

    const meta = info.detected_metadata || {};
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
        <div><label><strong>Bank Name:</strong></label><input id="inpMapBankName" class="control" value="${esc(meta.bank_name || "Imported Statement")}" style="width:100%;margin-top:4px" /></div>
        <div><label><strong>Account Number:</strong></label><input id="inpMapAcctNo" class="control" value="${esc(meta.account_no || "")}" placeholder="Optional" style="width:100%;margin-top:4px" /></div>
      </div>
      <div style="margin-bottom:12px">
        <label><strong>Account Type:</strong></label>
        <select id="inpMapAcctType" class="control" style="width:100%;margin-top:4px">
          <option value="SAVINGS" ${meta.account_type === "SAVINGS" ? "selected" : ""}>Savings</option>
          <option value="CURRENT" ${meta.account_type === "CURRENT" ? "selected" : ""}>Current</option>
          <option value="CC" ${meta.account_type === "CC" ? "selected" : ""}>CC</option>
          <option value="OD" ${meta.account_type === "OD" ? "selected" : ""}>OD</option>
          <option value="LOAN" ${meta.account_type === "LOAN" ? "selected" : ""}>Loan</option>
        </select>
      </div>
      <div class="modal-actions">
        <button type="button" id="btnCancelMapImport" class="btn btn-secondary">Cancel</button>
        <button type="button" id="btnConfirmMapImport" class="btn btn-primary">Import Statement</button>
      </div>
    `;
    modal.classList.remove("hidden");

    const cancelBtn = document.getElementById("btnCancelMapImport");
    if (cancelBtn) cancelBtn.onclick = () => finish(false);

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
        account_no: document.getElementById("inpMapAcctNo").value.trim(),
        account_type: document.getElementById("inpMapAcctType").value || "UNKNOWN",
      }));
      let res = await fetch("/api/upload", { method: "POST", body: fd });
      let data = await res.json().catch(() => ({}));
      if (res.status === 409 && data.duplicate) {
        const keepAnyway = await askConfirm(
          "Duplicate Statement Detected",
          `${data.message} Import anyway as a separate file?`,
          "Import Anyway",
          "btn-primary"
        );
        if (!keepAnyway) {
          finish(false);
          return;
        }
        fd.append("force", "true");
        res = await fetch("/api/upload", { method: "POST", body: fd });
        data = await res.json().catch(() => ({}));
      }
      if (!res.ok) {
        showToast(data.error || "Import failed");
        return;
      }
      showToast("Imported " + file.name);
      finish(true);
    };
  });
}

document.addEventListener("DOMContentLoaded", () => {
  initBackupControls();
  document.querySelectorAll(".tab").forEach((b) => {
    b.addEventListener("click", () => switchTab(b.dataset.tab));
  });

  // Delegated click handler for Smart Merge Suggestions banner (no inline onclick quotes issue)
  const suggBanner = document.getElementById("suggestionsBanner");
  suggBanner.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const act = btn.dataset.action;
    if (act === "toggle-all-sugs") {
      state.showAllSuggestions = !state.showAllSuggestions;
      renderPartyTally();
    } else if (act === "merge-all") {
      mergeAllSuggestions(btn);
    } else if (act === "merge-one") {
      acceptSuggestionByIdx(Number(btn.dataset.idx), btn);
    } else if (act === "dismiss-one") {
      dismissSuggestionByIdx(Number(btn.dataset.idx), btn);
    }
  });

  // Delegated Undo handler for Saved Aliases table
  document.getElementById("aliasesBody").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-undo-idx]");
    if (!btn) return;
    const aliases = (state.data && state.data.rules && state.data.rules.aliases) || {};
    const entries = Object.entries(aliases);
    const pair = entries[Number(btn.dataset.undoIdx)];
    if (!pair) return;
    btn.disabled = true;
    try {
      const qs = buildFilterQuery() + "&include_state=1&raw=" + encodeURIComponent(pair[0]);
      const res = await fetch("/api/rules/alias?" + qs, { method: "DELETE" });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) {
        showToast(out.error || `Failed to undo alias (HTTP ${res.status})`);
        return;
      }
      showToast("Alias undone & marked ignored");
      if (out.state) applyStatePayload(out.state);
      else fetchState();
    } catch (err) {
      showToast("Failed to undo alias: " + ((err && err.message) || "network error"));
    } finally {
      btn.disabled = false;
    }
  });

  // Delegated listeners for dynamically rendered data-* controls (no inline onclick quotes)
  const auditStripChips = document.getElementById("auditStripChips");
  if (auditStripChips) {
    auditStripChips.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-audit-jump]");
      if (btn) window.jumpToAudit(btn.dataset.auditJump);
    });
  }
  const monthlySummaryBody = document.getElementById("monthlySummaryBody");
  if (monthlySummaryBody) {
    monthlySummaryBody.addEventListener("click", (e) => {
      const tr = e.target.closest("[data-month-jump]");
      if (tr) window.jumpToMonth(tr.dataset.monthJump);
    });
  }
  const accountHomeBranchRows = document.getElementById("accountHomeBranchRows");
  if (accountHomeBranchRows) {
    accountHomeBranchRows.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-save-hb]");
      if (btn) window.saveAccountHomeBranch(btn.dataset.saveHb, btn);
    });
  }
  const lockedFilesBanner = document.getElementById("lockedFilesBanner");
  if (lockedFilesBanner) {
    lockedFilesBanner.addEventListener("click", (e) => {
      const uBtn = e.target.closest("[data-unlock-file]");
      if (uBtn) {
        window.promptUnlockExisting(uBtn.dataset.unlockFile);
        return;
      }
      const dBtn = e.target.closest("[data-delete-file]");
      if (dBtn) window.confirmDeleteUploadedFile(dBtn.dataset.deleteFile);
    });
  }
  const loadedFilesList = document.getElementById("loadedFilesList");
  if (loadedFilesList) {
    loadedFilesList.addEventListener("change", (e) => {
      const chk = e.target.closest("[data-toggle-file]");
      if (chk) window.toggleStatementExcluded(chk.dataset.toggleFile, !chk.checked);
    });
    loadedFilesList.addEventListener("click", (e) => {
      const editBtn = e.target.closest("[data-edit-manual-stmt]");
      if (editBtn) {
        openManualStatementModal(editBtn.dataset.editManualStmt);
        return;
      }
      const delBtn = e.target.closest("[data-delete-file]");
      if (delBtn) {
        window.confirmDeleteUploadedFile(delBtn.dataset.deleteFile);
        return;
      }
      const modeBtn = e.target.closest("[data-save-stmt-mode]");
      if (modeBtn) window.saveStatementMode(modeBtn);
    });
  }
  const vaultBody = document.getElementById("vaultBody");
  if (vaultBody) {
    vaultBody.addEventListener("click", (e) => {
      const delBtn = e.target.closest("[data-vault-del-id]");
      if (delBtn) window.confirmDeleteVaultEntry(delBtn.dataset.vaultDelId, delBtn.dataset.vaultDelLabel || "");
    });
  }

  // Delegated listeners for Party Tally table & Yearly Comparison party click
  const partyTallyBody = document.getElementById("partyTallyBody");
  partyTallyBody.addEventListener("click", (e) => {
    const renBtn = e.target.closest("[data-rename-party]");
    if (renBtn) {
      e.stopPropagation();
      quickRenameParty(renBtn.dataset.renameParty);
      return;
    }
    if (e.target.closest("input, button, select")) return;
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
    } else if (e.target.classList.contains("party-cat-sel")) {
      assignPartyCategory([e.target.dataset.party], e.target.value, e.target.dataset.prevCat || "");
    }
  });

  const allTxnsBody = document.getElementById("allTxnsBody");
  if (allTxnsBody) {
    allTxnsBody.addEventListener("click", (e) => {
      const editBtn = e.target.closest("[data-edit-txn]");
      if (editBtn) window.openEditTxn(editBtn.dataset.editTxn);
    });
    allTxnsBody.addEventListener("change", (e) => {
      if (e.target.classList.contains("txn-cat-sel")) {
        assignTxnCategory(e.target.dataset.txnId, e.target.value, e.target.dataset.prevCat || "", e.target);
      }
    });
  }
  const selfOtherBody = document.getElementById("selfOtherBody");
  if (selfOtherBody) {
    selfOtherBody.addEventListener("change", (e) => {
      if (e.target.classList.contains("txn-cat-sel")) {
        assignTxnCategory(e.target.dataset.txnId, e.target.value, e.target.dataset.prevCat || "", e.target);
      }
    });
  }

  const drawerTableWrap = document.getElementById("drawerTableWrap");
  if (drawerTableWrap) {
    drawerTableWrap.addEventListener("click", (e) => {
      const editBtn = e.target.closest("[data-drawer-edit-txn]");
      if (editBtn) {
        window.openEditTxn(editBtn.dataset.drawerEditTxn);
        return;
      }
      const removeBtn = e.target.closest("[data-drawer-remove-txn]");
      if (removeBtn) {
        removeTxnFromPartyDrawer(removeBtn.dataset.drawerRemoveTxn);
      }
    });
  }

  document.getElementById("yearlyPartyWrap").addEventListener("click", (e) => {
    const tr = e.target.closest("tr.clickable");
    if (tr && tr.dataset.party) openPartyDrawer(tr.dataset.party);
  });

  // All Transactions filter pills
  document.querySelectorAll("[data-txnfilter]").forEach((b) => {
    b.addEventListener("click", () => {
      state.txnFilter = b.dataset.txnfilter;
      state.txnsPage = 1;
      document.querySelectorAll("[data-txnfilter]").forEach((x) => x.classList.toggle("active", x === b));
      renderAllTxns();
    });
  });

  // Client Switcher, Startup Picker, Create, Edit & Delete
  document.getElementById("selClient").addEventListener("change", (e) => {
    selectClientById(e.target.value, { onCancelRevertEl: e.target });
  });

  const pickList = document.getElementById("pickClientList");
  if (pickList) {
    pickList.addEventListener("click", async (e) => {
      const card = e.target.closest(".pick-client-card");
      if (!card || !card.dataset.cid || state.isSwitchingClient) return;
      const allCards = Array.from(pickList.querySelectorAll(".pick-client-card"));
      allCards.forEach((b) => { b.disabled = true; });
      const badge = card.querySelector(".btn");
      const prevTxt = badge ? badge.textContent : "";
      if (badge) badge.textContent = "Opening...";
      const ok = await selectClientById(card.dataset.cid);
      if (!ok) {
        allCards.forEach((b) => { b.disabled = false; });
        if (badge) badge.textContent = prevTxt;
      }
    });
  }
  const btnPickNew = document.getElementById("btnPickNewClient");
  if (btnPickNew) {
    btnPickNew.addEventListener("click", () => {
      const pm = document.getElementById("pickClientModal");
      if (pm) pm.classList.add("hidden");
      openClientModal("create");
    });
  }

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
    const out = await res.json().catch(() => ({}));
    if (!res.ok) return showToast(out.error || "Failed to save client");
    document.getElementById("clientModal").classList.add("hidden");
    if (!isEdit) {
      state.filter = defaultFilterState();
      state.partyFilter = "ALL";
      state.partyStatusFilter = "";
      state.ycFilter = "ALL";
      state.txnFilter = "ALL";
      state.selectedParties.clear();
      state.txnById.clear();
      state.clientsSignature = "";
      const sInp = document.getElementById("inpSearch");
      if (sInp) sInp.value = "";
      closePartyDrawer();
      resetPages();
    }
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
    try {
      const res = await fetch(`/api/clients/${encodeURIComponent(cid)}`, { method: "DELETE" });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) return showToast(out.error || `Failed to delete client (HTTP ${res.status})`);
      document.getElementById("deleteClientModal").classList.add("hidden");
      state.filter = defaultFilterState();
      state.partyFilter = "ALL";
      state.partyStatusFilter = "";
      state.ycFilter = "ALL";
      state.txnFilter = "ALL";
      state.selectedParties.clear();
      state.txnById.clear();
      state.clientsSignature = "";
      const sInp = document.getElementById("inpSearch");
      if (sInp) sInp.value = "";
      closePartyDrawer();
      resetPages();
      showToast("Client workspace deleted");
      fetchState();
    } catch (err) {
      showToast("Failed to delete client: " + ((err && err.message) || "network error"));
    }
  });

  // PDF Password Submit, Skip, Cancel & Enter-key handling
  const submitPwBtn = document.getElementById("btnSubmitPdfPassword");
  submitPwBtn.addEventListener("click", async () => {
    const pw = document.getElementById("inpPdfPassword").value;
    const savePw = document.getElementById("chkSavePdfPassword").checked;
    const act = state.pendingPasswordAction;
    if (!act || !pw) return;
    submitPwBtn.disabled = true;
    try {
      if (act.type === "upload") {
        const outcome = await uploadPdfWithOptionalPassword(act.file, pw, savePw, false, act.fileIdx || 1, act.totalFiles || 1);
        if (outcome !== "waiting_password" && outcome !== "cancelled") {
          state.uploadQueue.shift();
          state.uploadBatchDone += 1;
          state.pendingPasswordAction = null;
          if (state.uploadQueue.length) {
            await processUploadQueue();
          } else {
            resetUploadState({ refresh: true });
          }
        }
      } else if (act.type === "existing") {
        const res = await fetch("/api/files/unlock", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ file_name: act.fileName, password: pw, save_password: savePw }),
        });
        if (!res.ok) {
          showToast("Incorrect password. Please try again.");
          document.getElementById("inpPdfPassword").value = "";
          document.getElementById("inpPdfPassword").focus();
          return;
        }
        state.pendingPasswordAction = null;
        document.getElementById("passwordModal").classList.add("hidden");
        showToast("Unlocked " + act.fileName);
        fetchState();
      }
    } catch (err) {
      showToast("Unlock failed: " + ((err && err.message) || "error"));
    } finally {
      submitPwBtn.disabled = false;
    }
  });
  document.getElementById("inpPdfPassword").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submitPwBtn.click();
    }
  });
  document.getElementById("btnSkipPdfPassword").addEventListener("click", () => { skipCurrentLockedUpload(); });
  document.getElementById("btnCancelPdfPassword").addEventListener("click", () => { cancelPasswordPrompt(); });
  document.getElementById("btnCancelUpload").addEventListener("click", () => {
    resetUploadState({ refresh: true });
    showToast("Import cancelled");
  });

  // Scope & Filter controls
  document.querySelectorAll(".scope-pill[data-scope]").forEach((b) => {
    b.addEventListener("click", () => { state.filter.scope = b.dataset.scope; resetPages(); fetchState(); });
  });
  document.getElementById("selFy").addEventListener("change", (e) => { state.filter.fy = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selFile").addEventListener("change", (e) => { state.filter.file = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selMonth").addEventListener("change", (e) => { state.filter.month = e.target.value; resetPages(); fetchState(); });
  document.getElementById("inpFrom").addEventListener("change", (e) => { state.filter.date_from = e.target.value; resetPages(); fetchState(); });
  document.getElementById("inpTo").addEventListener("change", (e) => { state.filter.date_to = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selBank").addEventListener("change", (e) => { state.filter.bank = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selAcctType").addEventListener("change", (e) => { state.filter.account_type = e.target.value; resetPages(); fetchState(); });
  document.getElementById("selAccount").addEventListener("change", (e) => {
    const selOpt = e.target.options && e.target.options[e.target.selectedIndex];
    const val = e.target.value;
    if (val && selOpt && selOpt.dataset.isKey === "1") {
      state.filter.account_no = "";
      state.filter.account_keys = [val];
    } else {
      state.filter.account_no = val;
      state.filter.account_keys = [];
    }
    resetPages();
    fetchState();
  });
  document.getElementById("selChannel").addEventListener("change", (e) => { state.filter.channel = e.target.value; resetPages(); fetchState(); });

  let searchTimer = null;
  document.getElementById("inpSearch").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { state.filter.search = e.target.value; resetPages(); fetchState(); }, 220);
  });

  document.getElementById("btnResetFilters").addEventListener("click", () => {
    state.filter = defaultFilterState();
    state.partyFilter = "ALL";
    state.partyStatusFilter = "";
    state.ycFilter = "ALL";
    state.txnFilter = "ALL";
    document.getElementById("inpSearch").value = "";
    resetPages();
    fetchState();
  });

  const chkExclSelf = document.getElementById("chkExcludeSelf");
  if (chkExclSelf) {
    chkExclSelf.addEventListener("change", (e) => {
      state.filter.exclude_self = Boolean(e.target.checked);
      resetPages();
      fetchState();
    });
  }

  // Inline Date Range pickers (Party Tally & All Transactions)
  const syncInlineDate = (field, val) => {
    state.filter[field] = val || "";
    resetPages();
    fetchState();
  };
  ["inpPartyDateFrom", "inpTxnDateFrom"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("change", (e) => syncInlineDate("date_from", e.target.value));
  });
  ["inpPartyDateTo", "inpTxnDateTo"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("change", (e) => syncInlineDate("date_to", e.target.value));
  });
  ["btnClearPartyDates", "btnClearTxnDates"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("click", () => { state.filter.date_from = ""; state.filter.date_to = ""; resetPages(); fetchState(); });
  });

  // Modal triggers
  ["btnOpenFilterModal", "btnPartyOpenFilter", "btnTxnsOpenFilter"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("click", openFilterModal);
  });
  ["btnOpenCategoryModal", "btnPartyManageCats", "btnTxnsManageCats"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("click", openCategoryModal);
  });
  document.querySelectorAll(".btn-quick-new-cat").forEach((b) => {
    b.addEventListener("click", openCategoryModal);
  });
  const btnBulkCat = document.getElementById("btnBulkAssignCat");
  if (btnBulkCat) btnBulkCat.addEventListener("click", openBulkCategoryModal);
  const btnConfirmBulk = document.getElementById("btnConfirmBulkCat");
  if (btnConfirmBulk) {
    btnConfirmBulk.addEventListener("click", async () => {
      const cat = document.getElementById("selBulkCategory").value;
      const parties = Array.from(state.selectedParties);
      if (!parties.length || !cat) return;
      document.getElementById("bulkCategoryModal").classList.add("hidden");
      await assignPartyCategory(parties, cat);
    });
  }
  const drawerCatSel = document.getElementById("drawerCategorySelect");
  if (drawerCatSel) {
    drawerCatSel.addEventListener("change", (e) => {
      if (!state.drawerParty) return;
      const prev = (state.drawerPartyData && state.drawerPartyData.entity_group) || "";
      assignPartyCategory([state.drawerParty], e.target.value, prev);
    });
  }

  // Party Tally status filter pills (toggle on/off)
  document.querySelectorAll("[data-pstatus]").forEach((b) => {
    b.addEventListener("click", () => {
      state.partyStatusFilter = state.partyStatusFilter === b.dataset.pstatus ? "" : b.dataset.pstatus;
      state.partyPage = 1;
      document.querySelectorAll("[data-pstatus]").forEach((x) => x.classList.toggle("active", state.partyStatusFilter === x.dataset.pstatus));
      renderPartyTally();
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

  const inpPartySearch = document.getElementById("inpPartyQuickSearch");
  if (inpPartySearch) {
    inpPartySearch.addEventListener("input", (e) => {
      state.partyQuickSearch = e.target.value;
      state.partyPage = 1;
      renderPartyTally();
    });
  }

  document.getElementById("btnClearPartySelection").addEventListener("click", () => {
    state.selectedParties.clear();
    renderPartyTally();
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
    openManualMergeModal(Array.from(state.selectedParties));
  });

  document.getElementById("mergeSourcesList").addEventListener("click", (e) => {
    const chip = e.target.closest("button[data-chip-name]");
    if (!chip) return;
    const val = chip.dataset.chipName || "";
    document.getElementById("inpMergeCanonical").value = val;
    document.querySelectorAll("#mergeSourcesList .merge-chip").forEach((c) => {
      c.classList.toggle("active", c === chip);
    });
  });

  document.getElementById("btnMergeSingleParty").addEventListener("click", () => {
    const party = state.drawerParty;
    if (!party) return;
    closePartyDrawer();
    openManualMergeModal([party]);
  });

  document.getElementById("btnConfirmMerge").addEventListener("click", async () => {
    const canonical = document.getElementById("inpMergeCanonical").value.trim().toUpperCase();
    const sources = Array.from(state.selectedParties);
    if (!canonical || !sources.length) return;
    if (sources.length === 1 && sources[0] === canonical) {
      document.getElementById("mergeModal").classList.add("hidden");
      return;
    }
    try {
      const qs = buildFilterQuery() + "&include_state=1";
      const res = await fetch("/api/rules/merge?" + qs, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sources, canonical }),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) return showToast(out.error || `Failed to merge parties (HTTP ${res.status})`);
      state.selectedParties.clear();
      document.getElementById("mergeModal").classList.add("hidden");
      showToast(`Merged into "${canonical}"`);
      if (out.state) applyStatePayload(out.state);
      else fetchState();
    } catch (err) {
      showToast("Failed to merge parties: " + ((err && err.message) || "network error"));
    }
  });

  // Party Modal controls + Click-outside-to-close on all non-onboarding modals
  document.getElementById("btnCloseDrawer").addEventListener("click", closePartyDrawer);
  document.querySelectorAll(".modal").forEach((m) => {
    m.addEventListener("click", (e) => {
      if (e.target !== m) return;
      if (m.id === "pickClientModal" && state.data && state.data.pick_client_required) return;
      if (m.id === "clientModal" && state.data && state.data.needs_onboarding) return;
      if (m.id === "clientModal" && state.data && state.data.pick_client_required) {
        m.classList.add("hidden");
        openPickClientModal(state.data);
        return;
      }
      if (typeof m._onDismiss === "function") {
        m._onDismiss();
        return;
      }
      if (m.id === "partyModal") {
        closePartyDrawer();
        return;
      }
      if (m.id === "passwordModal") {
        cancelPasswordPrompt();
        return;
      }
      m.classList.add("hidden");
    });
  });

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
    downloadViaFetch(`/api/export/party?party=${encodeURIComponent(state.drawerParty)}&format=pdf&group_by=${grp}&` + buildFilterQuery(), "Party_Ledger.pdf");
  });
  document.getElementById("btnExportPartyXlsx").addEventListener("click", () => {
    if (!state.drawerParty) return;
    const grp = state.drawerMode === "month" ? "month" : (state.drawerMode === "year" ? "year" : "none");
    downloadViaFetch(`/api/export/party?party=${encodeURIComponent(state.drawerParty)}&format=xlsx&group_by=${grp}&` + buildFilterQuery(), "Party_Ledger.xlsx");
  });
  document.getElementById("btnExportPartyCsv").addEventListener("click", () => {
    if (!state.drawerParty) return;
    const grp = state.drawerMode === "month" ? "month" : (state.drawerMode === "year" ? "year" : "none");
    downloadViaFetch(`/api/export/party?party=${encodeURIComponent(state.drawerParty)}&format=csv&group_by=${grp}&` + buildFilterQuery(), "Party_Ledger.csv");
  });

  document.getElementById("btnSaveHomeBranch").addEventListener("click", async () => {
    const branch = document.getElementById("inpHomeBranch").value.trim();
    if (!branch) return;
    try {
      const res = await fetch("/api/settings/home-branch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ home_branch: branch }),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) return showToast(out.error || `Failed to save home branch (HTTP ${res.status})`);
      showToast("Default Home Branch set to " + branch.toUpperCase());
      fetchState();
    } catch (err) {
      showToast("Failed to save home branch: " + ((err && err.message) || "network error"));
    }
  });

  // Export dropdown
  document.getElementById("btnExportMenu").addEventListener("click", (e) => {
    e.stopPropagation();
    document.getElementById("exportDropdown").classList.toggle("hidden");
  });
  document.addEventListener("click", () => document.getElementById("exportDropdown").classList.add("hidden"));
  document.getElementById("dlPdfFull").addEventListener("click", (e) => {
    e.preventDefault();
    downloadViaFetch("/api/export/pdf?" + buildFilterQuery(), "LedgerLens_Audit_Report.pdf");
  });
  document.getElementById("dlExcelFull").addEventListener("click", (e) => {
    e.preventDefault();
    downloadViaFetch("/api/export/excel?" + buildFilterQuery(), "Cleaned_Bank_Statements.xlsx");
  });
  document.querySelectorAll(".dl-csv").forEach((a) => {
    a.addEventListener("click", (e) => {
      e.preventDefault();
      downloadViaFetch(`/api/export/csv?dataset=${encodeURIComponent(a.dataset.csv)}&` + buildFilterQuery(), `${a.dataset.csv}.csv`);
    });
  });

  // Verification modal (collapsible cards, Mismatches sorted first and expanded by default)
  const verifyBody = document.getElementById("verifyModalBody");
  verifyBody.addEventListener("click", (e) => {
    const jumpBtn = e.target.closest("button[data-jump-file]");
    if (jumpBtn) {
      e.preventDefault();
      e.stopPropagation();
      jumpToMismatchFilter(jumpBtn.dataset.jumpFile || "");
      return;
    }
    if (e.target.closest("#btnExpandAllVerify")) {
      verifyBody.querySelectorAll("details.verify-card").forEach((d) => { d.open = true; });
    } else if (e.target.closest("#btnCollapseAllVerify")) {
      verifyBody.querySelectorAll("details.verify-card").forEach((d) => { d.open = false; });
    }
  });

  document.getElementById("btnVerifyBadge").addEventListener("click", () => {
    const rawStmts = (state.data && state.data.statements) || [];
    if (!rawStmts.length) {
      verifyBody.innerHTML = `<p class="hint">No statements loaded yet.</p>`;
      document.getElementById("verifyModal").classList.remove("hidden");
      return;
    }

    const rankOf = (s) => (s.is_excluded ? 2 : (s.is_verified ? 1 : 0));
    const sortedStmts = rawStmts.slice().sort((a, b) => {
      const ra = rankOf(a);
      const rb = rankOf(b);
      if (ra !== rb) return ra - rb;
      if (ra === 0) {
        const ea = (a.balance_errors && a.balance_errors.length) || 0;
        const eb = (b.balance_errors && b.balance_errors.length) || 0;
        if (ea !== eb) return eb - ea;
      }
      return String(a.source_file || "").localeCompare(String(b.source_file || ""));
    });

    const mismatchCnt = sortedStmts.filter((s) => !s.is_excluded && !s.is_verified).length;
    const verifiedCnt = sortedStmts.filter((s) => !s.is_excluded && s.is_verified).length;
    const excludedCnt = sortedStmts.filter((s) => s.is_excluded).length;

    const toolbarHtml = `
      <div class="verify-toolbar">
        <div class="verify-summary-counts">
          ${mismatchCnt ? `<span class="tag badge-mismatch">${mismatchCnt} Mismatch</span>` : ""}
          <span class="tag status-tallied">${verifiedCnt} Verified</span>
          ${excludedCnt ? `<span class="tag status-excluded">${excludedCnt} Excluded</span>` : ""}
          <span class="hint">Click any statement header to expand or collapse details.</span>
        </div>
        <div style="display:flex;gap:6px">
          <button type="button" id="btnExpandAllVerify" class="btn btn-secondary btn-xs">Expand All</button>
          <button type="button" id="btnCollapseAllVerify" class="btn btn-secondary btn-xs">Collapse All</button>
        </div>
      </div>
    `;

    const cardsHtml = sortedStmts.map((s) => {
      const isMismatch = !s.is_excluded && !s.is_verified;
      const errCount = (s.balance_errors && s.balance_errors.length) || 0;
      const statusCls = s.is_excluded ? "status-excluded" : (s.is_verified ? "status-tallied" : "badge-mismatch");
      const statusTxt = s.is_excluded ? "EXCLUDED" : (s.is_verified ? "100% VERIFIED" : `MISMATCH${errCount ? ` (${errCount})` : ""}`);
      const ovMsg = buildStatementOverlapMessage(s, state.data && state.data.deduplicate_overlaps !== false);
      const sortedPages = (s.page_checks || []).slice().sort((a, b) => {
        if (Boolean(a.ok) !== Boolean(b.ok)) return a.ok ? 1 : -1;
        return Number(a.page_no) - Number(b.page_no);
      });

      return `
        <details class="verify-card ${isMismatch ? "verify-card-mismatch" : ""}" ${isMismatch ? "open" : ""}>
          <summary class="verify-card-summary">
            <span class="verify-card-title">
              <strong>${esc(s.source_file)}</strong>
              <span class="hint">(${esc(s.account_label || s.bank_name)} • ${s.txn_count} txns)</span>
            </span>
            <span class="verify-card-actions">
              ${ovMsg ? `<span class="tag badge-overlap" title="${esc(ovMsg)}">Overlap</span>` : ""}
              <span class="tag ${statusCls}">${esc(statusTxt)}</span>
              ${isMismatch ? `<button type="button" class="btn btn-primary btn-xs" data-jump-file="${esc(s.source_file)}">Review Mismatches →</button>` : ""}
            </span>
          </summary>
          <div class="verify-card-body">
            ${ovMsg ? `<div class="overlap-note" style="margin:0 0 8px">${esc(ovMsg)}</div>` : ""}
            <p class="hint" style="margin-top:0">${esc(s.verification_mode)} • Withdrawals: ${fmtINR(s.computed_withdrawals)} (Printed: ${fmtINR(s.expected_withdrawals)}) • Deposits: ${fmtINR(s.computed_deposits)} (Printed: ${fmtINR(s.expected_deposits)}) • Closing: ${fmtBalText(s.closing_balance)}</p>
            ${errCount ? `<div class="suggestions-banner" style="background:var(--red-bg);border-color:var(--red-border);color:var(--red);margin:8px 0"><strong>Balance Mismatch Details (${errCount}):</strong><ul style="margin:4px 0 0;padding-left:18px">${s.balance_errors.slice(0, 10).map((e) => `<li>${esc(e)}</li>`).join("")}</ul></div>` : ""}
            ${sortedPages.length ? `<table class="data-table"><colgroup><col style="width:12%"/><col style="width:15%"/><col style="width:15%"/><col style="width:15%"/><col style="width:15%"/><col style="width:18%"/><col style="width:10%"/></colgroup><thead><tr><th>Page</th><th class="num">Computed W</th><th class="num">Printed W</th><th class="num">Computed D</th><th class="num">Printed D</th><th class="num">Closing Bal</th><th>Status</th></tr></thead><tbody>` +
              sortedPages.map((pc) => `<tr class="${pc.ok ? "" : "row-mismatch"}"><td>Page ${pc.page_no}</td><td class="num">${fmtINR(pc.computed_w)}</td><td class="num">${fmtINR(pc.expected_w)}</td><td class="num">${fmtINR(pc.computed_d)}</td><td class="num">${fmtINR(pc.expected_d)}</td><td class="num">${fmtBalHtml(pc.closing_balance)}</td><td><span class="tag ${pc.ok ? "status-tallied" : "badge-mismatch"}">${pc.ok ? "OK" : "FAIL"}</span></td></tr>`).join("") +
              `</tbody></table>` : ""}
          </div>
        </details>
      `;
    }).join("");

    verifyBody.innerHTML = toolbarHtml + cardsHtml;
    document.getElementById("verifyModal").classList.remove("hidden");
  });

  // Live balance preview listeners inside Edit Transaction modal
  ["editTxnType", "editTxnAmount", "editTxnOpening"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.addEventListener("input", updateEditBalancePreview);
      el.addEventListener("change", updateEditBalancePreview);
    }
  });

  document.getElementById("btnSaveTxnOverride").addEventListener("click", async () => {
    const t = state.editingTxn;
    if (!t) return;
    const particularsVal = document.getElementById("editTxnParticulars").value.trim();
    if (!particularsVal) {
      return showToast("Particulars / description cannot be empty");
    }
    const amtRaw = document.getElementById("editTxnAmount").value.trim();
    if (amtRaw === "" || Number(amtRaw) < 0 || Number.isNaN(Number(amtRaw))) {
      return showToast("Enter a valid non-negative amount");
    }

    const orig = state.editingTxnOrig || {};
    const particularsChanged = particularsVal !== (orig.particulars || "");
    const partyInput = document.getElementById("editTxnParty").value.trim();
    const groupInput = document.getElementById("editTxnGroup").value;
    const existingOv = (state.data && state.data.rules && state.data.rules.txn_overrides && state.data.rules.txn_overrides[t.txn_id]) || null;
    const partyChanged = partyInput.toUpperCase() !== String(orig.party_name || "").toUpperCase();
    const groupChanged = groupInput !== (orig.entity_group || "");

    const origIsDep = Number(t.deposit) > 0 && Number(t.withdrawal) === 0;
    const origType = origIsDep ? "DEPOSIT" : "WITHDRAWAL";
    const origAmt = (origIsDep ? Number(t.deposit) : Number(t.withdrawal)).toFixed(2);
    const typeVal = document.getElementById("editTxnType").value;
    const cascadeChecked = document.getElementById("editTxnCascade").checked;
    const numericChanged = typeVal !== origType || Number(amtRaw).toFixed(2) !== origAmt;
    let openingChanged = false;
    let openingVal = "";
    if (t.is_first_row_in_statement) {
      openingVal = document.getElementById("editTxnOpening").value.trim();
      const ovMap = (state.data && state.data.rules && state.data.rules.statement_opening_overrides) || {};
      const origOpening = ovMap[t.source_file] !== undefined
        ? String(ovMap[t.source_file]).trim()
        : (t.prev_balance !== null && t.prev_balance !== undefined ? Number(t.prev_balance).toFixed(2) : "");
      openingChanged = openingVal !== origOpening;
    }
    const shouldRecalc = numericChanged || cascadeChecked || openingChanged || Boolean(t.has_balance_mismatch);

    const payload = {
      txn_id: t.txn_id,
      raw_party: t.raw_party,
      particulars: particularsVal,
      remark: document.getElementById("editTxnRemark").value,
      apply_to_all_raw: document.getElementById("editTxnApplyAll").checked,
    };
    if (partyChanged) {
      payload.party_name = partyInput;
    } else if (existingOv && existingOv.party_name && !particularsChanged) {
      payload.party_name = existingOv.party_name;
    }
    if (groupChanged) {
      payload.entity_group = groupInput;
    }
    if (shouldRecalc || t.is_manual_row) {
      payload.txn_type = typeVal;
      payload.amount = amtRaw;
      payload.recalc_balance = true;
      payload.cascade_balance = cascadeChecked;
    }
    if (t.is_manual_row) {
      const dateVal = document.getElementById("editTxnDate").value.trim();
      if (!dateVal) return showToast("Date is required");
      payload.date = dateVal;
      payload.chq_no = document.getElementById("editTxnChq").value.trim();
    }
    if (t.is_first_row_in_statement) {
      payload.opening_balance = openingVal;
    }

    let moveWholePartyAfterSave = false;
    if (groupChanged && !partyChanged && Number(t.party_txn_count || 0) > 1 && !payload.apply_to_all_raw) {
      const scopeChoice = await askTxnCategoryScope({
        txnId: t.txn_id,
        partyName: orig.party_name || t.party_name || "",
        txnCount: Number(t.party_txn_count || 0),
        newCategory: groupInput,
        prevCategory: orig.entity_group || "",
      });
      if (scopeChoice.action === "cancel") return;
      if (scopeChoice.action === "rename_single") {
        payload.party_name = scopeChoice.newPartyName;
      } else if (scopeChoice.action === "move_all") {
        moveWholePartyAfterSave = true;
      }
    }

    const qs = buildFilterQuery() + "&include_state=1";
    const saveBtn = document.getElementById("btnSaveTxnOverride");
    if (saveBtn) saveBtn.disabled = true;
    try {
      const res = await fetch("/api/transaction/override?" + (moveWholePartyAfterSave ? buildFilterQuery() : qs), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      let out = {};
      try {
        out = await res.json();
      } catch (_) {
        out = {};
      }
      if (!res.ok) return showToast(out.error || `Failed to save edit (HTTP ${res.status})`);
      if (moveWholePartyAfterSave && orig.party_name) {
        const resAll = await fetch("/api/party/category?" + qs, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ parties: [orig.party_name], category_code: groupInput }),
        });
        let outAll = {};
        try {
          outAll = await resAll.json();
        } catch (_) {
          outAll = {};
        }
        if (!resAll.ok) return showToast(outAll.error || "Saved row edit, but failed to move whole party");
        out = outAll;
      }
      document.getElementById("editTxnModal").classList.add("hidden");
      showToast(
        moveWholePartyAfterSave
          ? `Saved edit & moved all ${t.party_txn_count} rows of ${orig.party_name} → ${getCatMeta(groupInput).label}`
          : (shouldRecalc ? "Saved edit — balance recalculated" : "Saved transaction edit")
      );
      if (out.state) applyStatePayload(out.state);
      else fetchState();
    } catch (err) {
      showToast("Failed to save edit: " + ((err && err.message) || "network error"));
    } finally {
      if (saveBtn) saveBtn.disabled = false;
    }
  });

  document.getElementById("btnResetTxnOverride").addEventListener("click", async () => {
    const t = state.editingTxn;
    if (!t) return;
    try {
      const qs = buildFilterQuery() + "&include_state=1";
      const res = await fetch("/api/transaction/override?" + qs, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ txn_id: t.txn_id, reset: true }),
      });
      const out = await res.json().catch(() => ({}));
      if (!res.ok) return showToast(out.error || `Failed to reset transaction (HTTP ${res.status})`);
      document.getElementById("editTxnModal").classList.add("hidden");
      showToast("Restored original parsed values");
      if (out.state) applyStatePayload(out.state);
      else fetchState();
    } catch (err) {
      showToast("Failed to reset transaction: " + ((err && err.message) || "network error"));
    }
  });

  document.getElementById("btnDeleteManualTxn").addEventListener("click", async () => {
    const t = state.editingTxn;
    if (!t || !t.is_manual_row) return;
    const ok = await askConfirm(
      "Delete Manual Transaction?",
      `Remove this manually added row (${t.date_display} • ${t.particulars}) from ${t.source_file}?`,
      "Delete Row"
    );
    if (!ok) return;
    const qs = buildFilterQuery() + "&include_state=1";
    const res = await fetch("/api/transaction/manual/" + encodeURIComponent(t.txn_id) + "?" + qs, {
      method: "DELETE",
    });
    const out = await res.json();
    if (!res.ok) return showToast(out.error || "Failed to delete manual row");
    document.getElementById("editTxnModal").classList.add("hidden");
    showToast("Deleted manual transaction");
    if (out.state) applyStatePayload(out.state);
    else fetchState();
  });

  // Add Missing Transaction Modal listeners
  const btnOpenAdd = document.getElementById("btnOpenAddTxn");
  if (btnOpenAdd) btnOpenAdd.addEventListener("click", openAddTxnModal);
  const selAddStmt = document.getElementById("addTxnStatement");
  if (selAddStmt) selAddStmt.addEventListener("change", loadAddTxnStatementRows);
  const chkAddAutoBal = document.getElementById("addTxnAutoBal");
  if (chkAddAutoBal) {
    chkAddAutoBal.addEventListener("change", (e) => {
      document.getElementById("addTxnBalanceWrap").classList.toggle("hidden", !!e.target.checked);
      updateAddTxnBalancePreview();
    });
  }
  ["addTxnDate", "addTxnPosition", "addTxnType", "addTxnAmount", "addTxnBalance"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.addEventListener("input", updateAddTxnBalancePreview);
      el.addEventListener("change", updateAddTxnBalancePreview);
    }
  });
  const btnSaveAdd = document.getElementById("btnSaveAddTxn");
  if (btnSaveAdd) {
    btnSaveAdd.addEventListener("click", async () => {
      const sourceFile = document.getElementById("addTxnStatement").value;
      const dateVal = document.getElementById("addTxnDate").value.trim();
      const particulars = document.getElementById("addTxnParticulars").value.trim();
      const amtRaw = document.getElementById("addTxnAmount").value.trim();
      const autoBal = document.getElementById("addTxnAutoBal").checked;
      const balRaw = document.getElementById("addTxnBalance").value.trim();

      if (!sourceFile) return showToast("Select a statement file");
      if (!dateVal) return showToast("Enter transaction date");
      if (!particulars) return showToast("Enter particulars / description");
      if (amtRaw === "" || Number(amtRaw) < 0 || Number.isNaN(Number(amtRaw))) {
        return showToast("Enter a valid non-negative amount");
      }
      if (!autoBal && (balRaw === "" || Number.isNaN(Number(balRaw)))) {
        return showToast("Enter printed balance or enable auto-calculate");
      }

      const payload = {
        source_file: sourceFile,
        date: dateVal,
        insert_after_txn_id: document.getElementById("addTxnPosition").value,
        txn_type: document.getElementById("addTxnType").value,
        amount: amtRaw,
        particulars,
        chq_no: document.getElementById("addTxnChq").value.trim(),
        recalc_balance: autoBal,
        balance: autoBal ? null : balRaw,
        cascade_balance: document.getElementById("addTxnCascade").checked,
        party_name: document.getElementById("addTxnParty").value.trim(),
        entity_group: document.getElementById("addTxnGroup").value,
        remark: document.getElementById("addTxnRemark").value.trim(),
      };
      const qs = buildFilterQuery() + "&include_state=1";
      const res = await fetch("/api/transaction/add?" + qs, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const out = await res.json();
      if (!res.ok) return showToast(out.error || "Failed to add transaction");
      document.getElementById("addTxnModal").classList.add("hidden");
      showToast("Added missing transaction row");
      if (out.state) applyStatePayload(out.state);
      else fetchState();
    });
  }

  // Multi-file Drag & Drop + File Picker + Overlap Deduplication Toggle
  const chkDedup = document.getElementById("chkDedupOverlaps");
  if (chkDedup) {
    chkDedup.addEventListener("change", async (e) => {
      const enabled = !!e.target.checked;
      const qs = buildFilterQuery() + "&include_state=1";
      const res = await fetch("/api/settings/dedup?" + qs, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      const out = await res.json();
      if (!res.ok) {
        showToast(out.error || "Failed to update deduplication setting");
        return;
      }
      showToast(enabled ? "Cross-statement deduplication enabled" : "Cross-statement deduplication disabled");
      if (out.state) applyStatePayload(out.state);
      else fetchState();
    });
  }
  const chkAutoMerge = document.getElementById("chkAutoMergeOnImport");
  if (chkAutoMerge) {
    chkAutoMerge.addEventListener("change", async (e) => {
      const enabled = !!e.target.checked;
      const qs = buildFilterQuery() + "&include_state=1";
      const res = await fetch("/api/settings/auto-merge?" + qs, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      const out = await res.json();
      if (!res.ok) {
        showToast(out.error || "Failed to update auto-merge setting");
        return;
      }
      showToast(enabled ? "Auto-merge enabled for new imports only (≥90%)" : "Auto-merge on import disabled");
      if (out.state) applyStatePayload(out.state);
      else fetchState();
    });
  }
  const btnPairContraRules = document.getElementById("btnPairContraRules");
  if (btnPairContraRules) {
    btnPairContraRules.addEventListener("click", () => pairExistingContraTransfers());
  }
  document.getElementById("btnOpenUpload").addEventListener("click", () => switchTab("rules-import"));
  document.getElementById("btnNewManualStmt").addEventListener("click", () => openManualStatementModal(null));
  const btnMsImport = document.getElementById("btnCreateManualStmtImport");
  if (btnMsImport) btnMsImport.addEventListener("click", () => openManualStatementModal(null));
  document.getElementById("btnMsAddRow").addEventListener("click", () => addManualStmtRows(1, true));
  document.getElementById("btnMsAdd5Rows").addEventListener("click", () => addManualStmtRows(5, false));
  document.getElementById("msOpeningBal").addEventListener("input", () => recalcManualStatementRows());
  document.getElementById("msBalanceMode").addEventListener("change", () => recalcManualStatementRows());
  document.getElementById("msStartDate").addEventListener("change", (e) => {
    const val = e.target.value;
    if (val && state.manualStmtRows.length && !state.manualStmtRows[0].date) {
      state.manualStmtRows[0].date = val;
      const firstDateInp = document.querySelector('#msRowsBody tr[data-idx="0"] .ms-col-date');
      if (firstDateInp) firstDateInp.value = val;
    }
  });
  document.getElementById("btnSaveManualStmt").addEventListener("click", saveManualStatement);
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
      if (!m) return;
      if (m.id === "passwordModal") {
        cancelPasswordPrompt();
        return;
      }
      if (m.id === "clientModal" && state.data && state.data.pick_client_required) {
        m.classList.add("hidden");
        openPickClientModal(state.data);
        return;
      }
      if (typeof m._onDismiss === "function") {
        m._onDismiss();
        return;
      }
      m.classList.add("hidden");
    });
  });

  bindFilterModalControls();

  // Keyboard shortcuts: Esc closes topmost modal/drawer, '/' focuses Search, 'f' opens Filters modal
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      const openModals = Array.from(document.querySelectorAll(".modal:not(.hidden)"));
      if (openModals.length) {
        let top = openModals[0];
        let topZ = Number.parseInt(window.getComputedStyle(top).zIndex, 10) || 0;
        for (let i = 1; i < openModals.length; i += 1) {
          const z = Number.parseInt(window.getComputedStyle(openModals[i]).zIndex, 10) || 0;
          if (z >= topZ) {
            top = openModals[i];
            topZ = z;
          }
        }
        if (top.id === "pickClientModal" && state.data && state.data.pick_client_required) return;
        if (top.id === "clientModal" && state.data && state.data.needs_onboarding) return;
        if (top.id === "clientModal" && state.data && state.data.pick_client_required) {
          top.classList.add("hidden");
          openPickClientModal(state.data);
          return;
        }
        if (top.id === "passwordModal") {
          cancelPasswordPrompt();
          return;
        }
        if (typeof top._onDismiss === "function") {
          top._onDismiss();
          return;
        }
        if (top.id === "partyModal") {
          closePartyDrawer();
          return;
        }
        top.classList.add("hidden");
      }
    } else if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
      e.preventDefault();
      document.getElementById("inpSearch").focus();
    } else if ((e.key === "f" || e.key === "F") && !e.ctrlKey && !e.metaKey && !e.altKey && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
      e.preventDefault();
      openFilterModal();
    }
  });

  fetchState();
});

// =========================================================================
// CATEGORY MANAGER (SHARED BETWEEN RULES & IMPORT TAB AND MODAL)
// =========================================================================
function openCategoryModal() {
  renderCategoryManager("modalCategoryManagerHost");
  document.getElementById("categoryModal").classList.remove("hidden");
}

function renderCategoryManager(hostId) {
  const host = document.getElementById(hostId);
  if (!host || !state.data) return;

  const cats = getAllCategories();
  const presets = (state.data && state.data.starter_category_presets) || [];
  const existingLabels = new Set(cats.map((c) => c.label.toLowerCase()));
  const availPresets = presets.filter((p) => !existingLabels.has(String(p.label || "").toLowerCase()));
  const q = (state.catMgrSearch || "").trim().toLowerCase();
  const filteredCats = q
    ? cats.filter((c) => c.label.toLowerCase().includes(q) || c.code.toLowerCase().includes(q))
    : cats;

  host.innerHTML = `
    <div class="cat-mgr-create">
      <input type="text" class="control cat-new-label" placeholder="New category name (e.g. Family, Fixed Deposit, Business)..." style="flex:1;min-width:220px" />
      <input type="color" class="cat-color-input cat-new-color" value="#059669" title="Category badge color" />
      <label class="file-toggle" style="margin:0"><input type="checkbox" class="cat-new-tally" checked /><span>Show in Party Tally</span></label>
      <button type="button" class="btn btn-primary btn-sm cat-btn-create">+ Add Category</button>
    </div>
    ${availPresets.length ? `
      <div class="cat-mgr-presets">
        <span class="hint" style="font-weight:600">Quick add:</span>
        ${availPresets.map((p) => `<button type="button" class="cat-preset-chip" data-preset-label="${esc(p.label)}" data-preset-color="${esc(p.color)}"><span class="cat-dot" style="background:${esc(p.color)}"></span>+ ${esc(p.label)}</button>`).join("")}
      </div>
    ` : ""}
    <div class="cat-mgr-search-row">
      <input type="search" class="control control-sm cat-mgr-search" value="${esc(state.catMgrSearch)}" placeholder="Search categories to rename or toggle in Party Tally..." style="min-width:260px;flex:1" />
      <div style="display:flex;gap:6px;align-items:center">
        <button type="button" class="btn btn-ghost btn-xs cat-toggle-all" data-val="1">Check All</button>
        <button type="button" class="btn btn-ghost btn-xs cat-toggle-all" data-val="0">Uncheck All</button>
        <span class="hint">${filteredCats.length} / ${cats.length} shown</span>
      </div>
    </div>
    <div class="table-wrap" style="max-height:360px;overflow-y:auto">
      <table class="data-table">
        <colgroup>
          <col style="width:7%" />
          <col style="width:27%" />
          <col style="width:12%" />
          <col style="width:10%" />
          <col style="width:11%" />
          <col style="width:11%" />
          <col style="width:10%" />
          <col style="width:12%" />
        </colgroup>
        <thead>
          <tr>
            <th>Color</th>
            <th>Category Name (Editable)</th>
            <th>Type</th>
            <th class="num">Txns</th>
            <th class="num">In (₹)</th>
            <th class="num">Out (₹)</th>
            <th style="text-align:center">In Tally</th>
            <th>Action</th>
          </tr>
        </thead>
        <tbody>
          ${filteredCats.map((c) => `
            <tr data-cat-code="${esc(c.code)}">
              <td><input type="color" class="cat-color-input cat-row-color" value="${esc(c.color || "#64748b")}" title="Change color" /></td>
              <td><input type="text" class="control control-sm cat-row-label" value="${esc(c.label)}" style="width:100%" /></td>
              <td><span class="tag">${c.is_builtin ? "Built-in" : "Custom"}</span></td>
              <td class="num">${c.txn_count || 0}</td>
              <td class="num text-green">${fmtINR(c.total_deposits || 0)}</td>
              <td class="num text-red">${fmtINR(c.total_withdrawals || 0)}</td>
              <td style="text-align:center"><input type="checkbox" class="cat-row-tally" ${c.include_in_party_tally !== false ? "checked" : ""} title="Show in Party Tally & Yearly Comparison" /></td>
              <td>
                <div style="display:flex;gap:4px">
                  <button type="button" class="btn btn-secondary btn-xs cat-row-save">Save</button>
                  ${c.is_builtin ? "" : `<button type="button" class="btn btn-danger btn-xs cat-row-del" title="Delete custom category">Del</button>`}
                </div>
              </td>
            </tr>
          `).join("") || `<tr><td colspan="8" class="hint" style="text-align:center;padding:16px">No categories match your search.</td></tr>`}
        </tbody>
      </table>
    </div>
  `;

  const searchInp = host.querySelector(".cat-mgr-search");
  if (searchInp) {
    searchInp.addEventListener("input", (e) => {
      state.catMgrSearch = e.target.value;
      const pos = e.target.selectionStart;
      renderCategoryManager(hostId);
      const nextInp = host.querySelector(".cat-mgr-search");
      if (nextInp) {
        nextInp.focus();
        try { nextInp.setSelectionRange(pos, pos); } catch (_) {}
      }
    });
  }

  const createBtn = host.querySelector(".cat-btn-create");
  const newLabelInp = host.querySelector(".cat-new-label");
  const createHandler = async () => {
    const label = (newLabelInp.value || "").trim();
    const color = host.querySelector(".cat-new-color").value || "#4f46e5";
    const includeInTally = Boolean(host.querySelector(".cat-new-tally").checked);
    if (!label) { showToast("Enter a category name"); return; }
    await createCategoryApi(label, color, includeInTally);
  };
  if (createBtn) createBtn.onclick = createHandler;
  if (newLabelInp) {
    newLabelInp.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); createHandler(); }
    });
  }

  host.querySelectorAll("[data-preset-label]").forEach((btn) => {
    btn.onclick = () => createCategoryApi(btn.dataset.presetLabel, btn.dataset.presetColor, true);
  });

  host.querySelectorAll(".cat-toggle-all").forEach((btn) => {
    btn.onclick = async () => {
      const val = btn.dataset.val === "1";
      for (const c of filteredCats) {
        if (Boolean(c.include_in_party_tally) !== val) {
          await updateCategoryApi(c.code, { include_in_party_tally: val }, { silent: true });
        }
      }
      showToast(val ? "Enabled shown categories in Party Tally" : "Hidden shown categories from Party Tally");
      fetchState();
    };
  });

  host.querySelectorAll("tr[data-cat-code]").forEach((tr) => {
    const code = tr.dataset.catCode;
    const lblInp = tr.querySelector(".cat-row-label");
    const clrInp = tr.querySelector(".cat-row-color");
    const tallyChk = tr.querySelector(".cat-row-tally");
    const saveBtn = tr.querySelector(".cat-row-save");
    const delBtn = tr.querySelector(".cat-row-del");

    const doSave = async () => {
      const lbl = (lblInp.value || "").trim();
      if (!lbl) { showToast("Category name cannot be empty"); return; }
      await updateCategoryApi(code, { label: lbl, color: clrInp.value, include_in_party_tally: tallyChk.checked });
    };
    if (saveBtn) saveBtn.onclick = doSave;
    if (lblInp) lblInp.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); doSave(); } });
    if (tallyChk) tallyChk.onchange = () => updateCategoryApi(code, { include_in_party_tally: tallyChk.checked });
    if (clrInp) clrInp.onchange = () => updateCategoryApi(code, { color: clrInp.value });
    if (delBtn) {
      delBtn.onclick = async () => {
        const ok = await askConfirm(
          "Delete Custom Category",
          `Delete "${lblInp.value}"? Any parties or transactions using it will be reassigned to Third Party.`,
          "Delete",
          "btn-danger-solid"
        );
        if (!ok) return;
        await deleteCategoryApi(code, "THIRD_PARTY");
      };
    }
  });
}

async function createCategoryApi(label, color, includeInTally = true) {
  try {
    const res = await fetch("/api/categories?" + buildFilterQuery() + "&include_state=1", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label, color, include_in_party_tally: includeInTally }),
    });
    const out = await res.json();
    if (!res.ok) { showToast(out.error || "Could not create category"); return; }
    showToast(`Added category "${label}"`);
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
    renderCategoryManager("rulesCategoryManagerHost");
    renderCategoryManager("modalCategoryManagerHost");
  } catch (err) {
    showToast("Failed to create category");
  }
}

async function updateCategoryApi(code, patch, { silent = false } = {}) {
  try {
    const res = await fetch(`/api/categories/${encodeURIComponent(code)}?` + buildFilterQuery() + "&include_state=1", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    const out = await res.json();
    if (!res.ok) { showToast(out.error || "Update failed"); return; }
    if (!silent) {
      showToast(`Updated "${out.category.label}"`);
      if (out.state) applyStatePayload(out.state);
      else await fetchState();
      renderCategoryManager("rulesCategoryManagerHost");
      renderCategoryManager("modalCategoryManagerHost");
    }
  } catch (err) {
    if (!silent) showToast("Failed to update category");
  }
}

async function deleteCategoryApi(code, reassignTo = "THIRD_PARTY") {
  try {
    const qs = new URLSearchParams({ reassign_to: reassignTo, include_state: "1" }).toString() + "&" + buildFilterQuery();
    const res = await fetch(`/api/categories/${encodeURIComponent(code)}?` + qs, { method: "DELETE" });
    const out = await res.json();
    if (!res.ok) { showToast(out.error || "Delete failed"); return; }
    // Remove deleted code from active filters if selected
    if (state.filter.party_mode === code) state.filter.party_mode = "";
    state.filter.include_categories = (state.filter.include_categories || []).filter((x) => x !== code);
    state.filter.exclude_categories = (state.filter.exclude_categories || []).filter((x) => x !== code);
    showToast("Category deleted");
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
    renderCategoryManager("rulesCategoryManagerHost");
    renderCategoryManager("modalCategoryManagerHost");
  } catch (err) {
    showToast("Failed to delete category");
  }
}

// =========================================================================
// INLINE PARTY / TXN CATEGORY ASSIGNMENT, BULK ASSIGN & QUICK RENAME
// =========================================================================
function openBulkCategoryModal() {
  const arr = Array.from(state.selectedParties);
  if (!arr.length) return;
  document.getElementById("bulkCatCountLabel").textContent = `Assigning category to ${arr.length} selected party(s).`;
  document.getElementById("bulkCatPartiesList").innerHTML = arr.map((p) => `<span class="tag">${esc(p)}</span>`).join("");
  document.getElementById("selBulkCategory").innerHTML = buildCategoryOptionsHtml("THIRD_PARTY");
  document.getElementById("bulkCategoryModal").classList.remove("hidden");
}

async function assignPartyCategory(parties, categoryCode, prevCode = "") {
  const list = (parties || []).filter(Boolean);
  if (!list.length) return;
  try {
    const res = await fetch("/api/party/category?" + buildFilterQuery() + "&include_state=1", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ parties: list, category_code: categoryCode }),
    });
    const out = await res.json();
    if (!res.ok) { showToast(out.error || "Failed to assign category"); return; }
    const catLbl = getCatMeta(categoryCode).label;
    const prevMap = out.previous || {};
    showToast(
      list.length === 1 ? `Moved ${list[0]} → ${catLbl}` : `Assigned ${list.length} parties → ${catLbl}`,
      async () => {
        for (const p of list) {
          await fetch("/api/party/category?" + buildFilterQuery(), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ party: p, category_code: prevMap[p] !== undefined ? prevMap[p] : prevCode }),
          });
        }
        await fetchState();
      }
    );
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
  } catch (err) {
    showToast("Failed to assign category");
  }
}

async function pairExistingContraTransfers() {
  const ok = await askConfirm(
    "Auto-Pair Existing Contra Transfers",
    "Scan all currently loaded statements for matching inter-account self-transfers (±3 days) and unify unlocked pairs under SELF TRANSFER (Account A ↔ Account B) in Self / Own Account so they cancel to ₹0.00? Manually locked categories and parties will not be changed.",
    "Auto-Pair Contra",
    "btn-primary"
  );
  if (!ok) return;
  try {
    const qs = buildFilterQuery() + "&include_state=1";
    const res = await fetch("/api/rules/pair-contra?" + qs, { method: "POST" });
    const out = await res.json();
    if (!res.ok) { showToast(out.error || "Failed to auto-pair Contra transfers"); return; }
    const lockedNote = out.skipped_locked_rows ? ` (${out.skipped_locked_rows} locked row(s) left untouched)` : "";
    if (out.updated_rows > 0) {
      showToast(`Paired ${out.matched_pairs} Contra transfer(s) — updated ${out.updated_rows} row(s)${lockedNote}`);
    } else if (out.matched_pairs > 0) {
      showToast(`All ${out.matched_pairs} Contra pair(s) are already unified${lockedNote}`);
    } else {
      showToast("No matching inter-account Contra transfers found");
    }
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
  } catch (err) {
    showToast("Failed to auto-pair Contra transfers");
  }
}

function suggestSplitPartyName(baseName) {
  const clean = String(baseName || "").trim().toUpperCase();
  const used = new Set();
  ((state.data && state.data.party_tallies) || []).forEach((p) => {
    if (p && p.party_name) used.add(String(p.party_name).trim().toUpperCase());
  });
  state.txnById.forEach((t) => {
    if (t && t.party_name) used.add(String(t.party_name).trim().toUpperCase());
  });
  let idx = 1;
  while (used.has(`${clean}-${idx}`)) idx += 1;
  return `${clean}-${idx}`;
}

function askTxnCategoryScope({ partyName, txnCount, newCategory, prevCategory }) {
  return new Promise((resolve) => {
    const modal = document.getElementById("txnCatScopeModal");
    if (!modal) {
      resolve({ action: "single_only" });
      return;
    }
    const newLbl = getCatMeta(newCategory).label;
    const prevLbl = getCatMeta(prevCategory).label;
    const suggestedName = suggestSplitPartyName(partyName);

    document.getElementById("txnCatScopeMsg").textContent =
      `"${partyName}" currently has ${txnCount} transactions in "${prevLbl}". Changing only this row to "${newLbl}" would put one party name in two categories. How would you like to apply this change?`;

    const btnAll = document.getElementById("btnTxnCatMoveAll");
    const btnRename = document.getElementById("btnTxnCatRenameSingle");
    const btnSingle = document.getElementById("btnTxnCatMoveSingleOnly");
    const inpSplit = document.getElementById("inpTxnCatSplitName");

    btnAll.textContent = `Move All ${txnCount} Transactions of "${partyName}" → ${newLbl}`;
    btnSingle.textContent = `Move Only This Row to "${newLbl}" (Keep "${partyName}")`;
    inpSplit.value = suggestedName;

    modal.classList.remove("hidden");
    inpSplit.focus();
    inpSplit.select();

    let settled = false;
    const cleanup = (result) => {
      if (settled) return;
      settled = true;
      modal.classList.add("hidden");
      delete modal._onDismiss;
      btnAll.onclick = null;
      btnRename.onclick = null;
      btnSingle.onclick = null;
      inpSplit.onkeydown = null;
      modal.querySelectorAll(".modal-close").forEach((b) => { b.onclick = null; });
      resolve(result);
    };

    modal._onDismiss = () => cleanup({ action: "cancel" });
    btnAll.onclick = () => cleanup({ action: "move_all" });
    btnSingle.onclick = () => cleanup({ action: "single_only" });
    const confirmRename = () => {
      const nextName = (inpSplit.value || "").trim().toUpperCase();
      if (!nextName) {
        showToast("Enter a new party name to separate this row");
        inpSplit.focus();
        return;
      }
      if (nextName === String(partyName || "").trim().toUpperCase()) {
        showToast("Choose a different party name, or use Option 3 to keep the same name");
        inpSplit.focus();
        return;
      }
      cleanup({ action: "rename_single", newPartyName: nextName });
    };
    btnRename.onclick = confirmRename;
    inpSplit.onkeydown = (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        confirmRename();
      }
    };
    modal.querySelectorAll(".modal-close").forEach((b) => {
      b.onclick = () => cleanup({ action: "cancel" });
    });
  });
}

async function assignTxnCategory(txnId, categoryCode, prevCode = "", selectEl = null) {
  const t = state.txnById.get(txnId);
  const partyName = (t && t.party_name) || "";
  const txnCount = (t && Number(t.party_txn_count)) || 1;
  let renamePartyTo = "";

  if (partyName && txnCount > 1 && categoryCode !== prevCode) {
    const choice = await askTxnCategoryScope({
      txnId,
      partyName,
      txnCount,
      newCategory: categoryCode,
      prevCategory: prevCode,
    });
    if (choice.action === "cancel") {
      if (selectEl) selectEl.value = prevCode;
      return;
    }
    if (choice.action === "move_all") {
      await assignPartyCategory([partyName], categoryCode, prevCode);
      return;
    }
    if (choice.action === "rename_single") {
      renamePartyTo = choice.newPartyName || "";
    }
  }

  try {
    const body = {
      txn_id: txnId,
      entity_group: categoryCode,
    };
    if (renamePartyTo) {
      body.party_name = renamePartyTo;
    }
    const res = await fetch("/api/transaction/override?" + buildFilterQuery() + "&include_state=1", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const out = await res.json();
    if (!res.ok) {
      if (selectEl) selectEl.value = prevCode;
      showToast(out.error || "Failed to update transaction category");
      return;
    }
    const catLbl = getCatMeta(categoryCode).label;
    const msg = renamePartyTo
      ? `Separated row as "${renamePartyTo}" → ${catLbl}`
      : `Transaction moved → ${catLbl}`;
    showToast(msg, async () => {
      const undoBody = { txn_id: txnId, entity_group: prevCode };
      if (renamePartyTo && partyName) undoBody.party_name = partyName;
      await fetch("/api/transaction/override?" + buildFilterQuery(), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(undoBody),
      });
      await fetchState();
    });
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
  } catch (err) {
    if (selectEl) selectEl.value = prevCode;
    showToast("Failed to update transaction category");
  }
}

function quickRenameParty(oldName) {
  if (!oldName) return;
  openManualMergeModal([oldName]);
}

// =========================================================================
// ADVANCED FILTER MODAL & SAVED FILTER VIEWS
// =========================================================================
function _presetStorageKey() {
  const cid = (state.data && state.data.active_client_id) || "default";
  return `ledgerlens_filter_views_${cid}`;
}

function loadFilterPresets() {
  try {
    const raw = localStorage.getItem(_presetStorageKey());
    const arr = raw ? JSON.parse(raw) : [];
    return Array.isArray(arr) ? arr : [];
  } catch (_) {
    return [];
  }
}

function saveFilterPresets(arr) {
  try { localStorage.setItem(_presetStorageKey(), JSON.stringify(arr)); } catch (_) {}
}

function openFilterModal() {
  if (!state.data) return;
  const f = state.filter;
  document.getElementById("fmDateFrom").value = f.date_from || "";
  document.getElementById("fmDateTo").value = f.date_to || "";
  document.getElementById("fmAmountField").value = f.amount_field || "any";
  document.getElementById("fmAmountOp").value = f.amount_op || "";
  document.getElementById("fmAmountVal").value = f.amount_val || "";
  document.getElementById("fmAmountMax").value = f.amount_max || "";
  document.getElementById("fmAmountMax").classList.toggle("hidden", f.amount_op !== "between");
  document.getElementById("fmPartyName").value = f.party_name || "";
  document.getElementById("fmSearch").value = f.search || "";

  if (f.include_categories && f.include_categories.length) {
    state.fmMode = "include";
    state.fmSelectedCats = new Set(f.include_categories);
  } else {
    state.fmMode = "exclude";
    const s = new Set(f.exclude_categories || []);
    if (f.exclude_self) s.add("SELF_OWN");
    state.fmSelectedCats = s;
  }
  state.fmCatSearch = "";
  const cs = document.getElementById("inpFmCatSearch");
  if (cs) cs.value = "";
  state.fmSelectedAccts = new Set(f.account_keys || []);
  state.fmAcctSearch = "";
  const as = document.getElementById("inpFmAcctSearch");
  if (as) as.value = "";
  syncFmModeButtons();
  renderFmCategories();
  renderFmAccounts();
  renderFmSavedPresets();
  document.getElementById("filterModal").classList.remove("hidden");
}

function renderFmAccounts() {
  const grid = document.getElementById("fmAcctGrid");
  if (!grid) return;
  const k = (state.data && state.data.kpis) || {};
  const avail = k.available_account_summaries || k.account_summaries || [];
  const q = (state.fmAcctSearch || "").trim().toLowerCase();
  const list = avail.filter((a) => !q || (a.account_label || "").toLowerCase().includes(q) || (a.account_no || "").toLowerCase().includes(q));

  grid.innerHTML = list.map((a) => {
    const key = a.account_key || a.account_no || a.account_label;
    const checked = state.fmSelectedAccts.has(key) ? "checked" : "";
    const tag = a.is_credit_facility ? "CC/OD" : (a.account_type || "BANK");
    return `
      <label class="fm-cat-item" title="${esc(a.account_label)} (${esc(tag)}) — ${fmtBalText(a.closing_balance, a.closing_balance_type)}">
        <span class="fm-cat-item-left">
          <input type="checkbox" class="fm-acct-chk" value="${esc(key)}" ${checked} />
          <span>${esc(a.account_label)}</span>
        </span>
        <span class="fm-cat-item-stats">${esc(tag)} · ${a.count || 0}</span>
      </label>
    `;
  }).join("") || `<div class="hint">No accounts match your search.</div>`;

  grid.querySelectorAll(".fm-acct-chk").forEach((chk) => {
    chk.onchange = () => {
      if (chk.checked) state.fmSelectedAccts.add(chk.value);
      else state.fmSelectedAccts.delete(chk.value);
    };
  });
}

function syncFmModeButtons() {
  const bExc = document.getElementById("btnFmModeExclude");
  const bInc = document.getElementById("btnFmModeInclude");
  if (bExc) bExc.classList.toggle("active", state.fmMode === "exclude");
  if (bInc) bInc.classList.toggle("active", state.fmMode === "include");
}

function renderFmCategories() {
  const grid = document.getElementById("fmCatGrid");
  if (!grid) return;
  const q = (state.fmCatSearch || "").trim().toLowerCase();
  const cats = getAllCategories().filter((c) => !q || c.label.toLowerCase().includes(q) || c.code.toLowerCase().includes(q));
  const isExcl = state.fmMode === "exclude";

  grid.innerHTML = cats.map((c) => {
    const checked = state.fmSelectedCats.has(c.code) ? "checked" : "";
    const vol = (c.total_deposits || 0) + (c.total_withdrawals || 0);
    return `
      <label class="fm-cat-item ${isExcl ? "fm-cat-item-excl" : ""}" title="${esc(c.label)}: In ${fmtINR(c.total_deposits || 0)} | Out ${fmtINR(c.total_withdrawals || 0)}">
        <span class="fm-cat-item-left">
          <input type="checkbox" class="fm-cat-chk" value="${esc(c.code)}" ${checked} />
          <span class="cat-dot" style="background:${esc(c.color || "#64748b")}"></span>
          <span>${esc(c.label)}</span>
        </span>
        <span class="fm-cat-item-stats">${c.txn_count || 0} · ${fmtINR(vol)}</span>
      </label>
    `;
  }).join("") || `<div class="hint">No categories match your search.</div>`;

  grid.querySelectorAll(".fm-cat-chk").forEach((chk) => {
    chk.onchange = () => {
      if (chk.checked) state.fmSelectedCats.add(chk.value);
      else state.fmSelectedCats.delete(chk.value);
    };
  });
}

function renderFmSavedPresets() {
  const host = document.getElementById("fmSavedPresets");
  if (!host) return;
  const presets = loadFilterPresets();
  if (!presets.length) {
    host.innerHTML = `<span class="hint">No saved views yet. Configure filters above and click Save View for 1-click recall.</span>`;
    return;
  }
  host.innerHTML = presets.map((p, idx) => `
    <span class="fm-preset-pill">
      <button type="button" data-apply-preset="${idx}">${esc(p.name)}</button>
      <button type="button" class="fm-preset-del" data-del-preset="${idx}" title="Delete view">✕</button>
    </span>
  `).join("");
  host.querySelectorAll("[data-apply-preset]").forEach((b) => {
    b.onclick = () => {
      const p = presets[Number(b.dataset.applyPreset)];
      if (!p || !p.filter) return;
      state.filter = { ...defaultFilterState(), ...p.filter };
      state.partyFilter = state.filter.party_mode || "ALL";
      state.ycFilter = state.filter.party_mode || "ALL";
      const sInp = document.getElementById("inpSearch");
      if (sInp) sInp.value = state.filter.search || "";
      document.getElementById("filterModal").classList.add("hidden");
      resetPages();
      fetchState();
      showToast(`Applied view "${p.name}"`);
    };
  });
  host.querySelectorAll("[data-del-preset]").forEach((b) => {
    b.onclick = () => {
      const arr = loadFilterPresets();
      arr.splice(Number(b.dataset.delPreset), 1);
      saveFilterPresets(arr);
      renderFmSavedPresets();
    };
  });
}

function _buildFilterFromModal() {
  const f = { ...state.filter };
  f.date_from = document.getElementById("fmDateFrom").value || "";
  f.date_to = document.getElementById("fmDateTo").value || "";
  f.amount_field = document.getElementById("fmAmountField").value || "any";
  f.amount_op = document.getElementById("fmAmountOp").value || "";
  f.amount_val = document.getElementById("fmAmountVal").value.trim();
  f.amount_max = document.getElementById("fmAmountMax").value.trim();
  f.party_name = document.getElementById("fmPartyName").value.trim();
  f.search = document.getElementById("fmSearch").value.trim();

  const sel = Array.from(state.fmSelectedCats);
  if (state.fmMode === "include") {
    f.include_categories = sel;
    f.exclude_categories = [];
    f.exclude_self = false;
  } else {
    f.include_categories = [];
    f.exclude_self = sel.includes("SELF_OWN");
    f.exclude_categories = sel.filter((x) => x !== "SELF_OWN");
  }
  const selAccts = Array.from(state.fmSelectedAccts || []);
  f.account_keys = selAccts;
  if (selAccts.length) f.account_no = "";
  return f;
}

function applyDatePreset(kind) {
  const today = new Date();
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const fromEl = document.getElementById("fmDateFrom");
  const toEl = document.getElementById("fmDateTo");
  if (kind === "all") { fromEl.value = ""; toEl.value = ""; return; }
  if (kind === "this_month") {
    fromEl.value = iso(new Date(today.getFullYear(), today.getMonth(), 1));
    toEl.value = iso(today);
    return;
  }
  if (kind === "last_90") {
    const start = new Date(today.getTime() - 90 * 86400000);
    fromEl.value = iso(start);
    toEl.value = iso(today);
    return;
  }
  const fyStartYear = today.getMonth() >= 3 ? today.getFullYear() : today.getFullYear() - 1;
  if (kind === "this_fy") {
    fromEl.value = `${fyStartYear}-04-01`;
    toEl.value = `${fyStartYear + 1}-03-31`;
  } else if (kind === "last_fy") {
    fromEl.value = `${fyStartYear - 1}-04-01`;
    toEl.value = `${fyStartYear}-03-31`;
  }
}

function bindFilterModalControls() {
  const opSel = document.getElementById("fmAmountOp");
  if (opSel) {
    opSel.addEventListener("change", () => {
      document.getElementById("fmAmountMax").classList.toggle("hidden", opSel.value !== "between");
    });
  }
  const clrAmt = document.getElementById("btnFmClearAmt");
  if (clrAmt) {
    clrAmt.addEventListener("click", () => {
      document.getElementById("fmAmountOp").value = "";
      document.getElementById("fmAmountVal").value = "";
      document.getElementById("fmAmountMax").value = "";
      document.getElementById("fmAmountMax").classList.add("hidden");
    });
  }
  document.querySelectorAll("[data-datepreset]").forEach((b) => {
    b.addEventListener("click", () => applyDatePreset(b.dataset.datepreset));
  });
  document.querySelectorAll("[data-fmmode]").forEach((b) => {
    b.addEventListener("click", () => {
      state.fmMode = b.dataset.fmmode;
      syncFmModeButtons();
      renderFmCategories();
    });
  });
  const catSearch = document.getElementById("inpFmCatSearch");
  if (catSearch) {
    catSearch.addEventListener("input", (e) => {
      state.fmCatSearch = e.target.value;
      renderFmCategories();
    });
  }
  const acctSearch = document.getElementById("inpFmAcctSearch");
  if (acctSearch) {
    acctSearch.addEventListener("input", (e) => {
      state.fmAcctSearch = e.target.value;
      renderFmAccounts();
    });
  }
  const btnAcctAll = document.getElementById("btnFmAcctSelectAll");
  if (btnAcctAll) {
    btnAcctAll.addEventListener("click", () => {
      const k = (state.data && state.data.kpis) || {};
      const avail = k.available_account_summaries || k.account_summaries || [];
      const q = (state.fmAcctSearch || "").trim().toLowerCase();
      avail
        .filter((a) => !q || (a.account_label || "").toLowerCase().includes(q) || (a.account_no || "").toLowerCase().includes(q))
        .forEach((a) => {
          state.fmSelectedAccts.add(a.account_key || a.account_no || a.account_label);
        });
      renderFmAccounts();
    });
  }
  const btnAcctClr = document.getElementById("btnFmAcctClear");
  if (btnAcctClr) {
    btnAcctClr.addEventListener("click", () => {
      state.fmSelectedAccts.clear();
      renderFmAccounts();
    });
  }
  const btnNoSelf = document.getElementById("btnFmCatPresetNoSelf");
  if (btnNoSelf) {
    btnNoSelf.addEventListener("click", () => {
      state.fmMode = "exclude";
      state.fmSelectedCats = new Set(["SELF_OWN"]);
      syncFmModeButtons();
      renderFmCategories();
    });
  }
  const btnCatClr = document.getElementById("btnFmCatClear");
  if (btnCatClr) {
    btnCatClr.addEventListener("click", () => {
      state.fmSelectedCats.clear();
      renderFmCategories();
    });
  }
  const btnSave = document.getElementById("btnSaveFilterPreset");
  if (btnSave) {
    btnSave.addEventListener("click", () => {
      const nameInp = document.getElementById("inpSavePresetName");
      const name = (nameInp.value || "").trim();
      if (!name) { showToast("Enter a name for this filter view"); return; }
      const arr = loadFilterPresets();
      arr.push({ name, filter: _buildFilterFromModal() });
      saveFilterPresets(arr);
      nameInp.value = "";
      renderFmSavedPresets();
      showToast(`Saved view "${name}"`);
    });
  }
  const btnReset = document.getElementById("btnFmResetAll");
  if (btnReset) {
    btnReset.addEventListener("click", () => {
      state.filter = defaultFilterState();
      state.partyFilter = "ALL";
      state.partyStatusFilter = "";
      state.ycFilter = "ALL";
      state.txnFilter = "ALL";
      const sInp = document.getElementById("inpSearch");
      if (sInp) sInp.value = "";
      document.getElementById("filterModal").classList.add("hidden");
      resetPages();
      fetchState();
    });
  }
  const btnApply = document.getElementById("btnFmApply");
  if (btnApply) {
    btnApply.addEventListener("click", () => {
      state.filter = _buildFilterFromModal();
      const sInp = document.getElementById("inpSearch");
      if (sInp) sInp.value = state.filter.search || "";
      document.getElementById("filterModal").classList.add("hidden");
      resetPages();
      fetchState();
    });
  }
}

// --- Portable Workspace Backup & Restore (Overwrite) ---
function initBackupControls() {
  const menuLink = document.getElementById("menuBackupRestore");
  if (menuLink) {
    menuLink.addEventListener("click", (e) => {
      e.preventDefault();
      const dd = document.getElementById("exportDropdown");
      if (dd) dd.classList.add("hidden");
      switchTab("rules-import");
      const card = document.getElementById("backupRestoreCard");
      if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  const chkVault = document.getElementById("chkBackupIncludeVault");
  const passWrap = document.getElementById("backupExportPassWrap");
  const inpExportPass = document.getElementById("inpBackupExportPass");
  const btnExport = document.getElementById("btnExportBackup");
  const exportStatus = document.getElementById("backupExportStatus");

  if (chkVault && passWrap) {
    chkVault.addEventListener("change", () => {
      passWrap.classList.toggle("hidden", !chkVault.checked);
      if (chkVault.checked && inpExportPass) inpExportPass.focus();
    });
  }

  if (btnExport) {
    btnExport.addEventListener("click", async () => {
      const scopeEl = document.querySelector('input[name="backupExportScope"]:checked');
      const scope = scopeEl ? scopeEl.value : "all";
      const includeVault = Boolean(chkVault && chkVault.checked);
      const passphrase = inpExportPass ? inpExportPass.value : "";

      if (includeVault && !passphrase) {
        if (exportStatus) exportStatus.textContent = "Enter a passphrase to encrypt the password vault.";
        if (inpExportPass) inpExportPass.focus();
        return;
      }

      btnExport.disabled = true;
      if (exportStatus) exportStatus.textContent = "Creating backup...";
      try {
        const resp = await fetch("/api/backup/export", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            scope,
            client_id: (state.data && state.data.active_client_id) || "",
            include_vault: includeVault,
            passphrase,
            bundle_linked_folders: true,
          }),
        });
        if (!resp.ok) {
          let errMsg = "Export failed";
          try {
            const errJson = await resp.json();
            if (errJson && errJson.error) errMsg = errJson.error;
          } catch (_) {}
          if (exportStatus) exportStatus.textContent = errMsg;
          showToast(errMsg);
          return;
        }
        const blob = await resp.blob();
        const cd = resp.headers.get("Content-Disposition") || "";
        const m = cd.match(/filename="([^"]+)"/);
        const filename = m ? m[1] : "LedgerLens_Backup.zip";
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        if (exportStatus) exportStatus.textContent = `Downloaded ${filename}`;
        showToast(`Backup exported: ${filename}`);
      } catch (err) {
        const msg = `Export error: ${err.message || err}`;
        if (exportStatus) exportStatus.textContent = msg;
        showToast(msg);
      } finally {
        btnExport.disabled = false;
      }
    });
  }

  const btnChoose = document.getElementById("btnChooseBackupFile");
  const inpFile = document.getElementById("inpBackupFile");
  const lblFileName = document.getElementById("backupSelectedFileName");
  const inspectBox = document.getElementById("backupInspectBox");
  const inspectSummary = document.getElementById("backupInspectSummary");
  const selMode = document.getElementById("selBackupImportMode");
  const optOverwriteActive = document.getElementById("optBackupOverwriteActive");
  const optCreateNew = document.getElementById("optBackupCreateNew");
  const vaultWrap = document.getElementById("backupImportVaultWrap");
  const inpImportPass = document.getElementById("inpBackupImportPass");
  const chkSkipVault = document.getElementById("chkBackupSkipVault");
  const btnRestore = document.getElementById("btnRestoreBackup");
  const btnCancel = document.getElementById("btnCancelBackupRestore");
  const importStatus = document.getElementById("backupImportStatus");

  let pendingBackupFile = null;
  let pendingInspect = null;

  function resetRestoreUi() {
    pendingBackupFile = null;
    pendingInspect = null;
    if (inpFile) inpFile.value = "";
    if (lblFileName) lblFileName.textContent = "No file selected";
    if (inspectBox) inspectBox.classList.add("hidden");
    if (inspectSummary) inspectSummary.innerHTML = "";
    if (inpImportPass) inpImportPass.value = "";
    if (chkSkipVault) chkSkipVault.checked = false;
  }

  if (btnChoose && inpFile) {
    btnChoose.addEventListener("click", () => inpFile.click());
  }
  if (btnCancel) {
    btnCancel.addEventListener("click", () => {
      resetRestoreUi();
      if (importStatus) importStatus.textContent = "";
    });
  }
  if (chkSkipVault && inpImportPass) {
    chkSkipVault.addEventListener("change", () => {
      inpImportPass.disabled = chkSkipVault.checked;
    });
  }

  if (inpFile) {
    inpFile.addEventListener("change", async () => {
      const file = inpFile.files && inpFile.files[0];
      if (!file) return;
      pendingBackupFile = file;
      pendingInspect = null;
      if (lblFileName) lblFileName.textContent = file.name;
      if (importStatus) importStatus.textContent = "Inspecting backup archive...";
      if (inspectBox) inspectBox.classList.add("hidden");

      const fd = new FormData();
      fd.append("file", file);
      try {
        const resp = await fetch("/api/backup/inspect", { method: "POST", body: fd });
        const data = await resp.json();
        if (!resp.ok || data.error) {
          const msg = data.error || "Invalid backup file";
          if (importStatus) importStatus.textContent = msg;
          showToast(msg);
          return;
        }
        pendingInspect = data;
        const clients = data.clients || [];
        const isSingle = clients.length === 1;
        const hasActiveClient = Boolean(state.data && state.data.active_client_id);
        if (optOverwriteActive) optOverwriteActive.classList.toggle("hidden", !isSingle || !hasActiveClient);
        if (optCreateNew) optCreateNew.classList.toggle("hidden", !isSingle);
        if (selMode) selMode.value = "overwrite_matching";

        if (vaultWrap) vaultWrap.classList.toggle("hidden", !data.has_vault);
        if (chkSkipVault) chkSkipVault.checked = false;
        if (inpImportPass) {
          inpImportPass.value = "";
          inpImportPass.disabled = false;
        }

        const rowsHtml = clients.map((c) => {
          const badge = c.will_overwrite
            ? `<span style="color:#b45309;font-weight:600">WILL OVERWRITE</span>`
            : `<span style="color:#15803d;font-weight:600">NEW</span>`;
          return `<li><strong>${esc(c.name)}</strong> (${esc(c.id)}) — ${Number(c.statement_count || 0)} statements, ${Number(c.file_count || 0)} files · ${badge}</li>`;
        }).join("");
        const keptNote = (data.unrelated_local_ids && data.unrelated_local_ids.length)
          ? `<div class="hint" style="margin-top:4px">${data.unrelated_local_ids.length} other local client(s) will be kept unless you choose "Replace entire workspace".</div>`
          : "";
        if (inspectSummary) {
          inspectSummary.innerHTML =
            `<div><strong>Exported:</strong> ${esc(data.exported_at || "Unknown")} (${esc(data.scope || "all")})</div>` +
            `<ul style="margin:6px 0 4px 18px;padding:0">${rowsHtml}</ul>${keptNote}`;
        }
        if (inspectBox) inspectBox.classList.remove("hidden");
        if (importStatus) importStatus.textContent = "";
      } catch (err) {
        const msg = `Inspect error: ${err.message || err}`;
        if (importStatus) importStatus.textContent = msg;
        showToast(msg);
      }
    });
  }

  if (btnRestore) {
    btnRestore.addEventListener("click", async () => {
      if (!pendingBackupFile || !pendingInspect) return;
      const mode = selMode ? selMode.value : "overwrite_matching";
      const skipVault = Boolean(chkSkipVault && chkSkipVault.checked);
      const passphrase = inpImportPass ? inpImportPass.value : "";

      if (pendingInspect.has_vault && !skipVault && !passphrase) {
        if (importStatus) importStatus.textContent = "Enter the backup passphrase or check 'Skip restoring saved PDF passwords'.";
        if (inpImportPass) inpImportPass.focus();
        return;
      }

      const activeCid = (state.data && state.data.active_client_id) || "";
      const activeName = (state.data && state.data.client_profile && state.data.client_profile.name) || activeCid || "current client";
      const overwriteCount = (pendingInspect.will_overwrite_ids || []).length;
      const confirmMsg = mode === "overwrite_all"
        ? "This will REPLACE your entire local workspace with the backup (removing local clients not in the backup). Continue?"
        : mode === "overwrite_client"
          ? `This will OVERWRITE the active client "${activeName}" (${activeCid}) with the backup data. Continue?`
          : overwriteCount > 0
            ? `This will OVERWRITE ${overwriteCount} existing local client(s) with the backup data (unrelated clients will be kept). Continue?`
            : "Import this backup into your workspace?";
      const ok = await askConfirm(
        "Restore Workspace Backup",
        confirmMsg,
        "Restore",
        mode === "overwrite_all" ? "btn-danger-solid" : "btn-primary"
      );
      if (!ok) return;

      btnRestore.disabled = true;
      if (importStatus) importStatus.textContent = "Restoring backup...";
      try {
        const fd = new FormData();
        fd.append("file", pendingBackupFile);
        fd.append("mode", mode);
        fd.append("target_client_id", activeCid);
        fd.append("passphrase", passphrase);
        fd.append("skip_vault", skipVault ? "1" : "0");

        const resp = await fetch("/api/backup/import?include_state=1", { method: "POST", body: fd });
        const data = await resp.json();
        if (!resp.ok || data.error) {
          const msg = data.error || "Restore failed";
          if (importStatus) importStatus.textContent = msg;
          showToast(msg);
          return;
        }
        resetRestoreUi();
        const ov = (data.overwritten_clients || []).length;
        const imp = (data.imported_clients || []).length;
        const msg = `Restored ${imp} client(s)${ov ? ` (${ov} overwritten)` : ""}.`;
        if (importStatus) importStatus.textContent = msg;
        showToast(msg);
        state.filter = defaultFilterState();
        state.partyFilter = "ALL";
        state.partyStatusFilter = "";
        state.ycFilter = "ALL";
        state.txnFilter = "ALL";
        state.selectedParties.clear();
        state.txnById.clear();
        state.clientsSignature = "";
        const sInp = document.getElementById("inpSearch");
        if (sInp) sInp.value = "";
        resetPages();
        closePartyDrawer();
        if (data.state) applyStatePayload(data.state);
        else fetchState();
      } catch (err) {
        const msg = `Restore error: ${err.message || err}`;
        if (importStatus) importStatus.textContent = msg;
        showToast(msg);
      } finally {
        btnRestore.disabled = false;
      }
    });
  }
}

/* --- SELF / OWN TRANSFER FINDER & REVIEW MODAL --- */
const _stModalState = {
  data: null,
  tab: "pairs",
  selected: new Set(),
  edits: new Map(), // pair_id -> { party_name, entity_group }
  unmatchedEdits: new Map(), // txn_id -> { party_name, entity_group }
  bound: false,
  searchTimer: null,
};

function _stConfMeta(conf) {
  if (conf === "high") return { cls: "st-conf-high", cardCls: "st-card-high", label: "High" };
  if (conf === "medium") return { cls: "st-conf-med", cardCls: "st-card-med", label: "Medium" };
  return { cls: "st-conf-low", cardCls: "st-card-low", label: "Amount + Date Only" };
}

function _stUpdateSelectedHint() {
  const el = document.getElementById("stSelectedHint");
  if (el) el.textContent = `${_stModalState.selected.size} selected`;
}

function _stBindOnce() {
  if (_stModalState.bound) return;
  _stModalState.bound = true;

  const openBtn = document.getElementById("btnOpenSelfTransferModal");
  if (openBtn) openBtn.addEventListener("click", () => openSelfTransferModal());

  const refreshBtn = document.getElementById("btnStRefresh");
  if (refreshBtn) refreshBtn.addEventListener("click", () => fetchSelfTransferCandidates());

  ["selStMaxDays", "selStScope", "chkStOnlyUnclassified", "chkStAmountOnly"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("change", () => fetchSelfTransferCandidates());
  });

  const inpSearch = document.getElementById("inpStSearch");
  if (inpSearch) {
    inpSearch.addEventListener("input", () => {
      if (_stModalState.searchTimer) clearTimeout(_stModalState.searchTimer);
      _stModalState.searchTimer = setTimeout(() => fetchSelfTransferCandidates(), 220);
    });
  }

  ["btnStTabPairs", "btnStTabUnmatched"].forEach((id) => {
    const btn = document.getElementById(id);
    if (btn) {
      btn.addEventListener("click", () => {
        _stModalState.tab = btn.dataset.sttab || "pairs";
        renderSelfTransferModal();
      });
    }
  });

  const selHighMed = document.getElementById("btnStSelectHighMed");
  if (selHighMed) {
    selHighMed.addEventListener("click", () => {
      _stModalState.selected.clear();
      const pairs = (_stModalState.data && _stModalState.data.pairs) || [];
      pairs.forEach((p) => {
        if ((p.confidence === "high" || p.confidence === "medium") && p.needs_review) {
          _stModalState.selected.add(p.pair_id);
        }
      });
      renderSelfTransferModal();
    });
  }

  const selNone = document.getElementById("btnStSelectNone");
  if (selNone) {
    selNone.addEventListener("click", () => {
      _stModalState.selected.clear();
      renderSelfTransferModal();
    });
  }

  const btnApplySel = document.getElementById("btnStApplySelected");
  if (btnApplySel) {
    btnApplySel.addEventListener("click", async () => {
      const pairs = (_stModalState.data && _stModalState.data.pairs) || [];
      const bulkParty = String((document.getElementById("inpStBulkParty") || {}).value || "").trim().toUpperCase();
      const bulkCat = String((document.getElementById("selStBulkCat") || {}).value || "").trim().toUpperCase();
      const owLock = Boolean((document.getElementById("chkStOverwriteLocked") || {}).checked);
      const items = [];
      pairs.forEach((p) => {
        if (!_stModalState.selected.has(p.pair_id)) return;
        const ed = _stModalState.edits.get(p.pair_id) || {};
        items.push({
          debit_txn_id: p.debit.txn_id,
          credit_txn_id: p.credit.txn_id,
          party_name: bulkParty || ed.party_name || p.suggested_party_name,
          entity_group: bulkCat || ed.entity_group || p.suggested_category || "SELF_OWN",
          overwrite_locked: owLock,
        });
      });
      if (!items.length) {
        showToast("Select at least one pair to apply");
        return;
      }
      await applySelfTransferUpdates({ items });
    });
  }

  const modal = document.getElementById("selfTransferModal");
  if (modal) {
    modal.addEventListener("click", async (e) => {
      const applyPairBtn = e.target.closest("[data-st-apply-pair]");
      if (applyPairBtn) {
        const pid = applyPairBtn.dataset.stApplyPair;
        const pairs = (_stModalState.data && _stModalState.data.pairs) || [];
        const p = pairs.find((x) => x.pair_id === pid);
        if (!p) return;
        const ed = _stModalState.edits.get(pid) || {};
        const owLock = Boolean((document.getElementById("chkStOverwriteLocked") || {}).checked);
        await applySelfTransferUpdates({
          items: [{
            debit_txn_id: p.debit.txn_id,
            credit_txn_id: p.credit.txn_id,
            party_name: ed.party_name || p.suggested_party_name,
            entity_group: ed.entity_group || p.suggested_category || "SELF_OWN",
            overwrite_locked: owLock,
          }],
        });
        return;
      }
      const applySingleBtn = e.target.closest("[data-st-apply-single]");
      if (applySingleBtn) {
        const tid = applySingleBtn.dataset.stApplySingle;
        const rows = (_stModalState.data && _stModalState.data.unmatched_self) || [];
        const row = rows.find((x) => x.txn_id === tid);
        if (!row) return;
        const ed = _stModalState.unmatchedEdits.get(tid) || {};
        await applySelfTransferUpdates({
          single_updates: [{
            txn_id: tid,
            party_name: ed.party_name || row.party_name,
            entity_group: ed.entity_group || row.entity_group,
            overwrite_locked: true,
          }],
        });
      }
    });

    modal.addEventListener("change", (e) => {
      const chk = e.target.closest("[data-st-select]");
      if (chk) {
        const pid = chk.dataset.stSelect;
        if (chk.checked) _stModalState.selected.add(pid);
        else _stModalState.selected.delete(pid);
        _stUpdateSelectedHint();
        return;
      }
      const catSel = e.target.closest("[data-st-cat]");
      if (catSel) {
        const pid = catSel.dataset.stCat;
        const cur = _stModalState.edits.get(pid) || {};
        cur.entity_group = catSel.value;
        _stModalState.edits.set(pid, cur);
        return;
      }
      const uCatSel = e.target.closest("[data-st-ucat]");
      if (uCatSel) {
        const tid = uCatSel.dataset.stUcat;
        const cur = _stModalState.unmatchedEdits.get(tid) || {};
        cur.entity_group = uCatSel.value;
        _stModalState.unmatchedEdits.set(tid, cur);
      }
    });

    modal.addEventListener("input", (e) => {
      const pInp = e.target.closest("[data-st-party]");
      if (pInp) {
        const pid = pInp.dataset.stParty;
        const cur = _stModalState.edits.get(pid) || {};
        cur.party_name = pInp.value;
        _stModalState.edits.set(pid, cur);
        return;
      }
      const uInp = e.target.closest("[data-st-uparty]");
      if (uInp) {
        const tid = uInp.dataset.stUparty;
        const cur = _stModalState.unmatchedEdits.get(tid) || {};
        cur.party_name = uInp.value;
        _stModalState.unmatchedEdits.set(tid, cur);
      }
    });
  }
}

async function openSelfTransferModal() {
  _stBindOnce();
  const modal = document.getElementById("selfTransferModal");
  if (!modal) return;
  modal.classList.remove("hidden");
  _stModalState.tab = "pairs";
  const bulkCat = document.getElementById("selStBulkCat");
  if (bulkCat) {
    bulkCat.innerHTML = `<option value="">Keep row category</option>${buildCategoryOptionsHtml("SELF_OWN").replace(/ selected/g, "")}`;
  }
  await fetchSelfTransferCandidates();
}

async function fetchSelfTransferCandidates() {
  const pairsEl = document.getElementById("stPairsView");
  if (pairsEl) pairsEl.innerHTML = `<div class="hint" style="padding:18px;text-align:center">Scanning statements for self/own transfers...</div>`;
  const maxDays = (document.getElementById("selStMaxDays") || {}).value || "3";
  const scope = (document.getElementById("selStScope") || {}).value || "all";
  const onlyUn = Boolean((document.getElementById("chkStOnlyUnclassified") || {}).checked);
  const incAmt = Boolean((document.getElementById("chkStAmountOnly") || {}).checked);
  const search = String((document.getElementById("inpStSearch") || {}).value || "").trim();

  let qs = `max_days=${encodeURIComponent(maxDays)}&include_amount_only=${incAmt ? "1" : "0"}&only_unclassified=${onlyUn ? "1" : "0"}`;
  if (search) qs += `&search=${encodeURIComponent(search)}`;
  if (scope === "filtered") {
    qs += `&respect_filter=1&${buildFilterQuery()}`;
  }

  try {
    const res = await fetch(`/api/self-transfers/candidates?${qs}`);
    const out = await res.json();
    if (!res.ok) {
      showToast(out.error || "Failed to scan self-transfers");
      return;
    }
    _stModalState.data = out;
    _stModalState.selected.clear();
    _stModalState.edits.clear();
    _stModalState.unmatchedEdits.clear();
    (out.pairs || []).forEach((p) => {
      _stModalState.edits.set(p.pair_id, {
        party_name: p.suggested_party_name,
        entity_group: p.suggested_category || "SELF_OWN",
      });
      if ((p.confidence === "high" || p.confidence === "medium") && p.needs_review) {
        _stModalState.selected.add(p.pair_id);
      }
    });
    renderSelfTransferModal();
  } catch (err) {
    showToast("Failed to scan self-transfers");
    if (pairsEl) pairsEl.innerHTML = `<div class="hint" style="padding:18px;text-align:center">Scan failed. Please try again.</div>`;
  }
}

function _stRenderLeg(leg, dirLabel) {
  const isOut = dirLabel === "OUT";
  const amtCls = isOut ? "text-red" : "text-green";
  const lockBadges = [];
  if (leg.category_locked) lockBadges.push('<span class="tag" title="Category locked">Cat 🔒</span>');
  if (leg.party_locked) lockBadges.push('<span class="tag" title="Party locked">Party 🔒</span>');
  return `
    <div class="st-leg">
      <div class="st-leg-head">
        <span>${esc(dirLabel)} · ${esc(leg.date_display)} · ${esc(leg.account_label)}</span>
        <span class="${amtCls}">${fmtINR(leg.amount)}</span>
      </div>
      <div class="st-leg-part">${esc(leg.particulars)}</div>
      <div class="st-leg-sub">
        <span>Party: <strong>${esc(leg.party_name || "—")}</strong></span>
        <span class="tag">${esc(leg.entity_group_label || leg.entity_group)}</span>
        ${leg.reference_no ? `<span>Ref: ${esc(leg.reference_no)}</span>` : ""}
        ${lockBadges.join("")}
      </div>
    </div>
  `;
}

function renderSelfTransferModal() {
  const data = _stModalState.data;
  if (!data) return;
  const s = data.summary || {};
  const pairs = data.pairs || [];
  const unmatched = data.unmatched_self || [];

  const pillsEl = document.getElementById("stSummaryPills");
  if (pillsEl) {
    pillsEl.innerHTML = `
      <span class="tag">${s.total_pairs || 0} Pairs</span>
      <span class="tag ${s.needs_review_count > 0 ? "st-conf-med" : "st-conf-high"}">${s.needs_review_count || 0} Needs Review</span>
      <span class="tag st-conf-low">${s.low_confidence_count || 0} Amount-Only</span>
      <span class="tag">${s.unmatched_self_count || 0} Unmatched Self (Net ${fmtINR(s.unmatched_self_net || 0)})</span>
    `;
  }
  const pcEl = document.getElementById("stPairsCount");
  if (pcEl) pcEl.textContent = String(pairs.length);
  const ucEl = document.getElementById("stUnmatchedCount");
  if (ucEl) ucEl.textContent = String(unmatched.length);

  const isPairs = _stModalState.tab === "pairs";
  document.getElementById("btnStTabPairs")?.classList.toggle("active", isPairs);
  document.getElementById("btnStTabUnmatched")?.classList.toggle("active", !isPairs);
  document.getElementById("stPairsView")?.classList.toggle("hidden", !isPairs);
  document.getElementById("stUnmatchedView")?.classList.toggle("hidden", isPairs);
  document.getElementById("stPairsFooter")?.classList.toggle("hidden", !isPairs);

  const pairsView = document.getElementById("stPairsView");
  if (pairsView) {
    if (!pairs.length) {
      pairsView.innerHTML = `<div class="hint" style="padding:24px;text-align:center">No matching pairs found for the current filters. Try widening the day window or turning off "Needs Review Only".</div>`;
    } else {
      pairsView.innerHTML = pairs.map((p) => {
        const cm = _stConfMeta(p.confidence);
        const checked = _stModalState.selected.has(p.pair_id) ? "checked" : "";
        const ed = _stModalState.edits.get(p.pair_id) || { party_name: p.suggested_party_name, entity_group: p.suggested_category || "SELF_OWN" };
        return `
          <div class="st-pair-card ${cm.cardCls}">
            <div class="st-pair-top">
              <div class="st-pair-meta">
                <input type="checkbox" data-st-select="${esc(p.pair_id)}" ${checked} />
                <span class="tag ${cm.cls}">${esc(cm.label)}</span>
                <span class="tag">${esc(p.match_detail)}</span>
                <strong>${fmtINR(p.amount)}</strong>
                ${p.needs_review ? '<span class="tag status-paid">Needs Review</span>' : '<span class="tag status-tallied">Unified</span>'}
                ${p.has_locked_leg ? '<span class="tag">🔒 Locked</span>' : ""}
              </div>
              <button type="button" class="btn btn-secondary btn-sm" data-st-apply-pair="${esc(p.pair_id)}">Apply Pair</button>
            </div>
            <div class="st-legs-grid">
              ${_stRenderLeg(p.debit, "OUT")}
              ${_stRenderLeg(p.credit, "IN")}
            </div>
            <div class="st-pair-edit">
              <label class="st-ctrl-label">Party Name
                <input type="text" class="control control-sm" style="min-width:290px" data-st-party="${esc(p.pair_id)}" value="${esc(ed.party_name)}" />
              </label>
              <label class="st-ctrl-label">Category
                <select class="control control-sm" data-st-cat="${esc(p.pair_id)}">${buildCategoryOptionsHtml(ed.entity_group)}</select>
              </label>
            </div>
          </div>
        `;
      }).join("");
    }
  }

  const unView = document.getElementById("stUnmatchedView");
  if (unView) {
    if (!unmatched.length) {
      unView.innerHTML = `<div class="hint" style="padding:24px;text-align:center">No unmatched Self / Own rows! All Self / Own transfers in this scope are paired.</div>`;
    } else {
      unView.innerHTML = unmatched.map((u) => {
        const ed = _stModalState.unmatchedEdits.get(u.txn_id) || { party_name: u.party_name, entity_group: u.entity_group };
        const amtCls = u.direction === "OUT" ? "text-red" : "text-green";
        return `
          <div class="st-unmatched-row">
            <div style="flex:1;min-width:260px">
              <div><strong>${esc(u.date_display)}</strong> · ${esc(u.account_label)} · <span class="${amtCls}"><strong>${esc(u.direction)} ${fmtINR(u.amount)}</strong></span></div>
              <div class="st-leg-part">${esc(u.particulars)}</div>
              ${u.reference_no ? `<div class="st-leg-sub">Ref: ${esc(u.reference_no)}</div>` : ""}
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
              <input type="text" class="control control-sm" style="width:190px" data-st-uparty="${esc(u.txn_id)}" value="${esc(ed.party_name)}" />
              <select class="control control-sm" data-st-ucat="${esc(u.txn_id)}">${buildCategoryOptionsHtml(ed.entity_group)}</select>
              <button type="button" class="btn btn-secondary btn-sm" data-st-apply-single="${esc(u.txn_id)}">Save</button>
            </div>
          </div>
        `;
      }).join("");
    }
  }
  _stUpdateSelectedHint();
}

async function applySelfTransferUpdates(payload) {
  try {
    const qs = buildFilterQuery() + "&include_state=1";
    const res = await fetch(`/api/self-transfers/apply?${qs}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const out = await res.json();
    if (!res.ok) {
      showToast(out.error || "Failed to apply self-transfer changes");
      return;
    }
    const lockNote = out.skipped_locked_rows ? ` (${out.skipped_locked_rows} locked field(s) skipped)` : "";
    showToast(`Updated ${out.updated_rows || 0} row(s)${lockNote}`);
    if (out.state) applyStatePayload(out.state);
    else await fetchState();
    await fetchSelfTransferCandidates();
  } catch (err) {
    showToast("Failed to apply self-transfer changes");
  }
}

document.addEventListener("DOMContentLoaded", () => {
  _stBindOnce();
});

