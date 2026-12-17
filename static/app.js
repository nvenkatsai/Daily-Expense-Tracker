(() => {
  "use strict";

  const COLORS = [
    "#f5a623", "#22c55e", "#38bdf8", "#a855f7",
    "#fb7185", "#facc15", "#2dd4bf", "#f97316",
  ];

  const state = {
    lobbyMembers: ["Person A", "Person B", "Person C"],
    roomCode: null,
    snapshot: null,
    allTransactions: [],
    pendingMutations: 0,
    snapshotEpoch: 0,
    recentLocalEvents: new Map(),
    activePlayer: "",
    ownerToken: "",
    isOwner: false,
    notepadDirty: false,
    notepadSaving: false,
    selectedCategory: "General",
    splitMemberIds: null,
    editingTxId: null,
    editSplitMemberIds: null,
    pendingSettle: null,
    personalData: null,
    ws: null,
    wsReconnectTimer: null,
    wsFailures: 0,
    pollTimer: null,
    filters: {
      month: "",
      date_from: "",
      date_to: "",
      member_id: "",
      category: "",
    },
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function todayIso() {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, "0");
    const d = String(now.getDate()).padStart(2, "0");
    return `${y}-${m}-${d}`;
  }

  function formatMoney(amount, currency = "₹") {
    const num = Number(amount) || 0;
    const abs = Math.abs(num).toFixed(2);
    return num < 0 ? `-${currency}${abs}` : `${currency}${abs}`;
  }

  function formatDateHeading(isoDate) {
    const today = todayIso();
    const dObj = new Date(`${isoDate}T00:00:00`);
    const yObj = new Date();
    yObj.setDate(yObj.getDate() - 1);
    const yesterday = `${yObj.getFullYear()}-${String(yObj.getMonth() + 1).padStart(2, "0")}-${String(yObj.getDate()).padStart(2, "0")}`;

    const pretty = Number.isNaN(dObj.getTime())
      ? isoDate
      : dObj.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric", year: "numeric" });

    if (isoDate === today) return { label: "Today", sub: pretty };
    if (isoDate === yesterday) return { label: "Yesterday", sub: pretty };
    return { label: pretty, sub: isoDate };
  }

  function formatFlatTitle(raw) {
    const trimmed = String(raw || "").trim();
    if (!trimmed) return "Flat";
    if (/^flat\b/i.test(trimmed)) return trimmed;
    if (/^[a-z0-9-]+$/i.test(trimmed)) return `Flat ${trimmed}`;
    return trimmed;
  }

  function syncHeroFlatPreview() {
    const input = $("roomNameInput");
    const prefixEl = $("heroFlatPrefix");
    const numberEl = $("heroFlatNumber");
    if (!input || !prefixEl || !numberEl) return;

    const trimmed = input.value.trim();
    if (!trimmed) {
      prefixEl.textContent = "FLAT ";
      numberEl.textContent = "NUMBER";
      return;
    }
    if (/^flat\b[\s:-]*/i.test(trimmed)) {
      const rest = trimmed.replace(/^flat\b[\s:-]*/i, "").trim();
      prefixEl.textContent = "FLAT ";
      numberEl.textContent = (rest || "NUMBER").toUpperCase();
      return;
    }
    prefixEl.textContent = "FLAT ";
    numberEl.textContent = trimmed.toUpperCase();
  }

  function initials(name) {
    const parts = String(name || "?").trim().split(/\s+/);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return parts[0].slice(0, 2).toUpperCase();
  }

  function showToast(message, variant = "info") {
    const container = $("toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${variant === "error" ? "toast-error" : variant === "success" ? "toast-success" : ""}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => {
      el.remove();
    }, variant === "error" ? 7000 : 3600);
  }

  function pushActivity() {
    // Activity feed removed per UI configuration
  }

  // Recent rooms persistence
  function getRecentRooms() {
    try {
      return JSON.parse(localStorage.getItem("squadroom_recent") || "[]");
    } catch {
      return [];
    }
  }

  function saveRecentRoom(room, refreshList = false) {
    const list = getRecentRooms().filter((r) => r.code !== room.code);
    list.unshift({ code: room.code, name: room.name, currency: room.currency });
    localStorage.setItem("squadroom_recent", JSON.stringify(list.slice(0, 6)));
    if (refreshList) renderRecentRooms();
  }

  function removeRecentRoom(code) {
    if (!code) return;
    const target = String(code).trim().toUpperCase();
    try {
      const list = getRecentRooms().filter((r) => String(r.code || "").toUpperCase() !== target);
      localStorage.setItem("squadroom_recent", JSON.stringify(list));
      localStorage.removeItem(`squadroom_player_${target}`);
    } catch {
      // Ignore storage errors
    }
  }

  function getCachedSnapshot(code) {
    try {
      const raw = localStorage.getItem(`squadroom_snap_${code}`);
      return raw ? JSON.parse(raw) : null;
    } catch {
      return null;
    }
  }

  function saveCachedSnapshot(code, snap) {
    if (!code || !snap || !snap.room) return;
    try {
      const safeSnap = { ...snap };
      delete safeSnap.owner_token;
      localStorage.setItem(`squadroom_snap_${code}`, JSON.stringify(safeSnap));
    } catch {
      // Ignore storage quota errors
    }
  }

  function clearCachedSnapshot(code) {
    if (!code) return;
    try {
      localStorage.removeItem(`squadroom_snap_${code}`);
    } catch {
      // Ignore
    }
  }

  async function renderRecentRooms() {
    const container = $("recentRoomsList");
    const cached = getRecentRooms();
    if (cached.length && !container.querySelector(".recent-item")) {
      container.innerHTML = cached
        .map(
          (r) => `
          <div class="recent-item" data-room-code="${escapeHtml(r.code)}">
            <span><strong>${escapeHtml(r.name)}</strong></span>
            <span class="recent-code">#${escapeHtml(r.code)}</span>
          </div>`
        )
        .join("");
      container.querySelectorAll(".recent-item").forEach((el) => {
        el.addEventListener("click", () => {
          enterRoom(el.dataset.roomCode);
        });
      });
    }
    try {
      let data;
      if (window.__PREFETCH_ROOMS__) {
        const p = window.__PREFETCH_ROOMS__;
        window.__PREFETCH_ROOMS__ = null;
        data = await p;
      } else {
        data = await apiRequest("/api/rooms", { headers: getLobbyRoomHeaders() });
      }
      const list = data.rooms || [];
      if (!list.length) {
        container.innerHTML = `<p class="muted-text">No joined flats yet. Create a flat or enter a code/link to join.</p>`;
        return;
      }
      container.innerHTML = list
        .map(
          (r) => `
          <div class="recent-item" data-room-code="${escapeHtml(r.code)}">
            <div>
              <strong>${escapeHtml(r.name)}</strong>
              <div class="muted-text">${r.member_count} squad • ${formatMoney(r.total_expense, r.currency)} spent</div>
            </div>
            <span class="recent-code">#${escapeHtml(r.code)}</span>
          </div>`
        )
        .join("");

      container.querySelectorAll(".recent-item").forEach((el) => {
        el.addEventListener("click", () => {
          enterRoom(el.dataset.roomCode);
        });
      });
    } catch {
      const fallback = getRecentRooms();
      if (!fallback.length) {
        container.innerHTML = `<p class="muted-text">No rooms found.</p>`;
        return;
      }
      container.innerHTML = fallback
        .map(
          (r) => `
          <div class="recent-item" data-room-code="${escapeHtml(r.code)}">
            <span><strong>${escapeHtml(r.name)}</strong></span>
            <span class="recent-code">#${escapeHtml(r.code)}</span>
          </div>`
        )
        .join("");
      container.querySelectorAll(".recent-item").forEach((el) => {
        el.addEventListener("click", () => {
          enterRoom(el.dataset.roomCode);
        });
      });
    }
  }

  // Lobby member chips
  function renderLobbyMembers() {
    const container = $("lobbyMembersChips");
    container.innerHTML = state.lobbyMembers
      .map((name, idx) => {
        const color = COLORS[idx % COLORS.length];
        return `
          <span class="member-chip">
            <span class="chip-dot" style="background:${color}"></span>
            <span>${escapeHtml(name)}</span>
            <button type="button" class="chip-remove" data-idx="${idx}" title="Remove">&times;</button>
          </span>`;
      })
      .join("");

    container.querySelectorAll(".chip-remove").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.idx);
        if (state.lobbyMembers.length <= 1) {
          showToast("A room needs at least 1 squad member.", "error");
          return;
        }
        state.lobbyMembers.splice(idx, 1);
        renderLobbyMembers();
      });
    });
  }

  function addLobbyMember() {
    const input = $("newLobbyMemberInput");
    const name = input.value.trim();
    if (!name) return;
    if (state.lobbyMembers.some((m) => m.toLowerCase() === name.toLowerCase())) {
      showToast(`'${name}' is already in the list.`, "error");
      return;
    }
    state.lobbyMembers.push(name);
    input.value = "";
    renderLobbyMembers();
  }

  function getDeviceId() {
    let id = localStorage.getItem("squadroom_device_id");
    if (!id) {
      id =
        typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
          ? crypto.randomUUID()
          : `dev-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
      localStorage.setItem("squadroom_device_id", id);
    }
    return id;
  }

  function getLobbyRoomHeaders() {
    const tokens = {};
    const joinedCodes = new Set();
    for (const r of getRecentRooms()) {
      if (r && r.code) joinedCodes.add(String(r.code).trim().toUpperCase());
    }
    try {
      for (let i = 0; i < localStorage.length; i += 1) {
        const k = localStorage.key(i);
        if (!k) continue;
        if (k.startsWith("squadroom_owner_")) {
          const val = localStorage.getItem(k);
          const code = k.slice("squadroom_owner_".length).trim().toUpperCase();
          if (val && code) {
            tokens[code] = val;
            joinedCodes.add(code);
          }
        } else if (k.startsWith("squadroom_player_")) {
          const code = k.slice("squadroom_player_".length).trim().toUpperCase();
          if (code) joinedCodes.add(code);
        } else if (k.startsWith("squadroom_snap_")) {
          const code = k.slice("squadroom_snap_".length).trim().toUpperCase();
          if (code) joinedCodes.add(code);
        }
      }
    } catch {
      // Ignore storage errors
    }
    const headers = {};
    if (Object.keys(tokens).length) headers["X-Owner-Tokens"] = JSON.stringify(tokens);
    if (joinedCodes.size) headers["X-Joined-Rooms"] = JSON.stringify(Array.from(joinedCodes));
    return headers;
  }

  let approvalPollTimer = null;
  let gateRoomCode = null;

  // API helper
  async function apiRequest(url, options = {}) {
    const ownerHeaders = state.ownerToken ? { "X-Owner-Token": state.ownerToken } : {};
    const { headers: extraHeaders, ...restOptions } = options;
    const res = await fetch(url, {
      ...restOptions,
      headers: {
        "Content-Type": "application/json",
        "X-Device-Id": getDeviceId(),
        ...ownerHeaders,
        ...(extraHeaders || {}),
      },
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.detail || `Request failed (${res.status})`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function stopApprovalPolling() {
    if (approvalPollTimer) {
      clearInterval(approvalPollTimer);
      approvalPollTimer = null;
    }
  }

  function showApprovalGate(code, roomName, accessStatus) {
    document.documentElement.classList.remove("boot-to-room");
    gateRoomCode = code;
    $("lobbyView").classList.add("hidden");
    $("roomView").classList.add("hidden");
    $("approvalGateView").classList.remove("hidden");

    $("gateRoomName").textContent = formatFlatTitle(roomName || code);
    $("gateRoomCode").textContent = `#${code}`;

    const banner = $("gatePendingBanner");
    const bannerText = $("gatePendingText");
    const reqBtn = $("requestApprovalBtn");
    if (accessStatus === "pending") {
      banner.classList.remove("hidden", "is-rejected");
      bannerText.textContent = "Waiting for Flat Admin approval... checking automatically.";
      reqBtn.textContent = "RESEND REQUEST";
      startApprovalPolling(code);
    } else if (accessStatus === "rejected") {
      stopApprovalPolling();
      banner.classList.remove("hidden");
      banner.classList.add("is-rejected");
      bannerText.textContent = "Access was rejected or revoked by the Flat Admin. You can request again.";
      reqBtn.textContent = "REQUEST ADMIN APPROVAL";
    } else {
      stopApprovalPolling();
      banner.classList.add("hidden");
      banner.classList.remove("is-rejected");
      reqBtn.textContent = "REQUEST ADMIN APPROVAL";
    }
  }

  function startApprovalPolling(code) {
    stopApprovalPolling();
    approvalPollTimer = setInterval(async () => {
      if (!gateRoomCode || gateRoomCode !== code) {
        stopApprovalPolling();
        return;
      }
      try {
        await apiRequest(`/api/rooms/${encodeURIComponent(code)}`);
        stopApprovalPolling();
        gateRoomCode = null;
        await enterRoom(code);
      } catch (err) {
        if (err.status === 403 && err.data?.access_status === "rejected") {
          showApprovalGate(code, err.data?.room_name, "rejected");
        }
      }
    }, 3000);
  }

  function hasActiveFilters() {
    return Boolean(
      state.filters.month ||
      state.filters.date_from ||
      state.filters.date_to ||
      state.filters.member_id ||
      state.filters.category
    );
  }

  function buildFilterQuery() {
    const params = new URLSearchParams();
    if (state.filters.month) params.set("month", state.filters.month);
    if (state.filters.date_from) params.set("date_from", state.filters.date_from);
    if (state.filters.date_to) params.set("date_to", state.filters.date_to);
    if (state.filters.member_id) params.set("member_id", state.filters.member_id);
    if (state.filters.category) params.set("category", state.filters.category);
    const qs = params.toString();
    return qs ? `?${qs}` : "";
  }

  function toCents(amount) {
    return Math.round((Number(amount) || 0) * 100);
  }

  function splitAmountEquallyCents(totalCents, memberIds) {
    if (!memberIds.length) return [];
    const base = Math.floor(totalCents / memberIds.length);
    const rem = totalCents % memberIds.length;
    return memberIds.map((mid, idx) => ({
      member_id: mid,
      share_cents: base + (idx < rem ? 1 : 0),
    }));
  }

  function filterTransactionsLocal(allTxs, filters) {
    const monthStr = (filters.month || "").trim();
    const monthPrefix = /^\d{4}-\d{2}$/.test(monthStr) ? `${monthStr}-` : "";
    const dateFrom = filters.date_from || "";
    const dateTo = filters.date_to || "";
    const catLower = filters.category && filters.category.toLowerCase() !== "all"
      ? filters.category.toLowerCase()
      : "";
    const memberId = filters.member_id ? Number(filters.member_id) : null;

    return allTxs.filter((tx) => {
      const txDate = tx.tx_date || "";
      if (monthPrefix && !txDate.startsWith(monthPrefix)) return false;
      if (dateFrom && txDate < dateFrom) return false;
      if (dateTo && txDate > dateTo) return false;
      if (catLower && String(tx.category || "").toLowerCase() !== catLower) return false;
      if (memberId !== null) {
        const isPayer = Number(tx.paid_by_member_id) === memberId;
        const inSplits = (tx.splits || []).some((sp) => Number(sp.member_id) === memberId);
        if (!isPayer && !inSplits) return false;
      }
      return true;
    });
  }

  function computeBalancesLocal(members, allTxs) {
    const stats = new Map();
    members.forEach((m) => {
      stats.set(Number(m.id), {
        expense_paid_cents: 0,
        expense_share_cents: 0,
        total_paid_cents: 0,
        total_share_cents: 0,
      });
    });

    allTxs.forEach((tx) => {
      const payerId = Number(tx.paid_by_member_id);
      const amt = Number(tx.amount_cents) || 0;
      const isExpense = (tx.tx_type || "expense") === "expense";
      const payerStats = stats.get(payerId);
      if (payerStats) {
        payerStats.total_paid_cents += amt;
        if (isExpense) payerStats.expense_paid_cents += amt;
      }
      (tx.splits || []).forEach((sp) => {
        const st = stats.get(Number(sp.member_id));
        const share = Number(sp.share_cents) || 0;
        if (st) {
          st.total_share_cents += share;
          if (isExpense) st.expense_share_cents += share;
        }
      });
    });

    return members.map((m) => {
      const mid = Number(m.id);
      const st = stats.get(mid);
      const netCents = st.total_paid_cents - st.total_share_cents;
      return {
        member_id: mid,
        name: m.name,
        color: m.color,
        expense_paid_cents: st.expense_paid_cents,
        expense_paid: Math.round(st.expense_paid_cents) / 100,
        expense_share_cents: st.expense_share_cents,
        expense_share: Math.round(st.expense_share_cents) / 100,
        net_cents: netCents,
        net_amount: Math.round(netCents) / 100,
      };
    });
  }

  function computeSettlementsLocal(balances) {
    const creditors = balances
      .filter((b) => b.net_cents > 0)
      .map((b) => ({ member_id: b.member_id, name: b.name, color: b.color, remaining: b.net_cents }))
      .sort((a, b) => (b.remaining - a.remaining) || (a.member_id - b.member_id));
    const debtors = balances
      .filter((b) => b.net_cents < 0)
      .map((b) => ({ member_id: b.member_id, name: b.name, color: b.color, remaining: -b.net_cents }))
      .sort((a, b) => (b.remaining - a.remaining) || (a.member_id - b.member_id));

    const transfers = [];
    let ci = 0;
    let di = 0;
    while (ci < creditors.length && di < debtors.length) {
      const cred = creditors[ci];
      const debt = debtors[di];
      const amt = Math.min(cred.remaining, debt.remaining);
      if (amt > 0) {
        transfers.push({
          from_member_id: debt.member_id,
          from_name: debt.name,
          from_color: debt.color,
          to_member_id: cred.member_id,
          to_name: cred.name,
          to_color: cred.color,
          amount_cents: amt,
          amount: amt / 100,
        });
        cred.remaining -= amt;
        debt.remaining -= amt;
      }
      if (cred.remaining === 0) ci += 1;
      if (debt.remaining === 0) di += 1;
    }
    return transfers;
  }

  function buildDailyReportLocal(members, filteredTxs) {
    const memberMap = new Map(members.map((m) => [Number(m.id), m]));
    const grouped = new Map();
    const sortedTxs = [...filteredTxs].sort((a, b) => {
      if (a.tx_date !== b.tx_date) return a.tx_date < b.tx_date ? 1 : -1;
      return (Number(b.id) || 0) - (Number(a.id) || 0);
    });
    sortedTxs.forEach((tx) => {
      if (!grouped.has(tx.tx_date)) grouped.set(tx.tx_date, []);
      grouped.get(tx.tx_date).push(tx);
    });

    const dates = [...grouped.keys()].sort((a, b) => (a < b ? 1 : a > b ? -1 : 0));
    return dates.map((txDate) => {
      const dayTxs = grouped.get(txDate);
      let expenseTotalCents = 0;
      let settlementTotalCents = 0;
      const byPayer = new Map();

      dayTxs.forEach((t) => {
        const amt = Number(t.amount_cents) || 0;
        if ((t.tx_type || "expense") === "expense") {
          expenseTotalCents += amt;
          const pid = Number(t.paid_by_member_id);
          byPayer.set(pid, (byPayer.get(pid) || 0) + amt);
        } else {
          settlementTotalCents += amt;
        }
      });

      const memberBreakdown = [...byPayer.entries()]
        .sort((a, b) => b[1] - a[1])
        .filter(([mid]) => memberMap.has(mid))
        .map(([mid, cents]) => {
          const m = memberMap.get(mid);
          return {
            member_id: mid,
            name: m.name,
            color: m.color,
            paid_cents: cents,
            paid_amount: cents / 100,
          };
        });

      return {
        date: txDate,
        expense_total_cents: expenseTotalCents,
        expense_total: expenseTotalCents / 100,
        settlement_total_cents: settlementTotalCents,
        settlement_total: settlementTotalCents / 100,
        tx_count: dayTxs.length,
        member_breakdown: memberBreakdown,
        transactions: dayTxs,
      };
    });
  }

  function rebuildLocalSnapshot(baseSnap, members, allTxs, filters, joinRequests) {
    const filteredTxs = hasActiveFilters()
      ? filterTransactionsLocal(allTxs, filters)
      : allTxs;
    const balances = computeBalancesLocal(members, allTxs);
    const settlements = computeSettlementsLocal(balances);
    const dailyReport = buildDailyReportLocal(members, filteredTxs);

    let totalExpenseCents = 0;
    const catTotals = new Map();
    const catCounts = new Map();
    const currentMonth = todayIso().slice(0, 7);
    let currentMonthSpendCents = 0;

    allTxs.forEach((t) => {
      if ((t.tx_type || "expense") !== "expense") return;
      const amt = Number(t.amount_cents) || 0;
      totalExpenseCents += amt;
      const catName = String(t.category || "General").trim() || "General";
      catTotals.set(catName, (catTotals.get(catName) || 0) + amt);
      catCounts.set(catName, (catCounts.get(catName) || 0) + 1);
      if (String(t.tx_date || "").startsWith(`${currentMonth}-`)) {
        currentMonthSpendCents += amt;
      }
    });

    const categoryBreakdown = [...catTotals.entries()]
      .sort((a, b) => (b[1] - a[1]) || a[0].toLowerCase().localeCompare(b[0].toLowerCase()))
      .map(([cat, cents]) => ({
        category: cat,
        amount_cents: cents,
        amount: cents / 100,
        tx_count: catCounts.get(cat) || 0,
        percent: totalExpenseCents > 0 ? Math.round((cents / totalExpenseCents) * 1000) / 10 : 0,
      }));

    let filteredExpenseCents = 0;
    filteredTxs.forEach((t) => {
      if ((t.tx_type || "expense") === "expense") filteredExpenseCents += Number(t.amount_cents) || 0;
    });

    return {
      ...baseSnap,
      members,
      balances,
      settlements,
      category_breakdown: categoryBreakdown,
      daily_report: dailyReport,
      transactions: filteredTxs,
      join_requests: joinRequests !== undefined ? joinRequests : (baseSnap.join_requests || []),
      summary: {
        total_expense_cents: totalExpenseCents,
        total_expense: totalExpenseCents / 100,
        filtered_expense_cents: filteredExpenseCents,
        filtered_expense: filteredExpenseCents / 100,
        current_month: currentMonth,
        current_month_spend_cents: currentMonthSpendCents,
        current_month_spend: currentMonthSpendCents / 100,
        transaction_count: allTxs.length,
        filtered_count: filteredTxs.length,
        member_count: members.length,
      },
    };
  }

  function applyLocalFiltersNow() {
    if (!state.snapshot) return false;
    const nextSnap = rebuildLocalSnapshot(
      state.snapshot,
      state.snapshot.members || [],
      state.allTransactions,
      state.filters
    );
    applySnapshot(nextSnap, { keepAllTransactions: true });
    return true;
  }

  async function runOptimisticMutation(buildNextState, requestFn, successToast = "", reconcileFn = null) {
    if (!state.snapshot) return;
    const prevAllTxs = state.allTransactions;
    const prevSnap = state.snapshot;

    const { nextAllTxs, nextSnap } = buildNextState(prevSnap, prevAllTxs);
    state.snapshotEpoch += 1;
    state.allTransactions = nextAllTxs;
    applySnapshot(nextSnap, { keepAllTransactions: true, skipDiskCache: true });
    if (successToast) showToast(successToast, "success");

    state.pendingMutations += 1;
    try {
      const res = await requestFn();
      state.pendingMutations = Math.max(0, state.pendingMutations - 1);
      if (res && res.snapshot) {
        if (state.pendingMutations === 0) {
          applyServerSnapshotWithFilters(res.snapshot);
        }
      } else if (res && reconcileFn) {
        const reconciled = reconcileFn(res, state.snapshot, state.allTransactions);
        if (reconciled) {
          state.allTransactions = reconciled.nextAllTxs;
          applySnapshot(reconciled.nextSnap, {
            keepAllTransactions: true,
            skipDiskCache: state.pendingMutations > 0,
          });
        }
      } else if (state.pendingMutations === 0 && state.snapshot) {
        saveCachedSnapshot(state.snapshot.room?.code, state.snapshot);
      }
      return res;
    } catch (err) {
      state.pendingMutations = Math.max(0, state.pendingMutations - 1);
      if (state.pendingMutations === 0) {
        state.snapshotEpoch += 1;
        state.allTransactions = prevAllTxs;
        applySnapshot(prevSnap, { keepAllTransactions: true });
      }
      throw err;
    }
  }

  function applyServerSnapshotWithFilters(serverSnap, opts = {}) {
    state.allTransactions = serverSnap.transactions || [];
    if (hasActiveFilters()) {
      const filteredSnap = rebuildLocalSnapshot(
        serverSnap,
        serverSnap.members || [],
        state.allTransactions,
        state.filters,
        serverSnap.join_requests
      );
      applySnapshot(filteredSnap, { ...opts, keepAllTransactions: true });
    } else {
      applySnapshot(serverSnap, opts);
    }
  }

  function handleRoomAccessRevoked(err) {
    if (!err || err.status !== 403 || !err.data?.access_status || !state.roomCode) {
      return false;
    }
    const code = state.roomCode;
    clearCachedSnapshot(code);
    removeRecentRoom(code);
    if (state.wsReconnectTimer) {
      clearTimeout(state.wsReconnectTimer);
      state.wsReconnectTimer = null;
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.ws) {
      state.ws.onclose = null;
      state.ws.close();
      state.ws = null;
    }
    state.roomCode = null;
    showApprovalGate(code, err.data.room_name || code, err.data.access_status);
    return true;
  }

  async function refreshRoomSnapshot() {
    if (!state.roomCode) return;
    const startEpoch = state.snapshotEpoch;
    try {
      const snap = await apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}`);
      if (state.pendingMutations === 0 && state.snapshotEpoch === startEpoch) {
        applyServerSnapshotWithFilters(snap);
      }
    } catch (err) {
      if (handleRoomAccessRevoked(err)) return;
      throw err;
    }
  }

  const ROOM_VIEW_PANES = {
    entry: "roomEntryPane",
    report: "roomReportPane",
    categories: "roomCategoriesPane",
    budget: "roomBudgetPane",
    personal: "roomPersonalPane",
    notepad: "roomNotepadPane",
    squad: "roomSquadPane",
    approvals: "roomApprovalsPane",
  };

  function closeRoomMenu() {
    const dropdown = $("roomMenuDropdown");
    const btn = $("roomMenuBtn");
    if (dropdown) dropdown.classList.add("hidden");
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  function setRoomTab(view) {
    const target = ROOM_VIEW_PANES[view] ? view : "entry";
    Object.entries(ROOM_VIEW_PANES).forEach(([key, paneId]) => {
      const el = $(paneId);
      if (el) el.classList.toggle("hidden", key !== target);
    });
    document.querySelectorAll("#roomMenuDropdown [data-room-view]").forEach((item) => {
      item.classList.toggle("active", item.dataset.roomView === target);
    });
    closeRoomMenu();
    window.scrollTo(0, 0);
    if (target === "personal") {
      loadPersonalEntries().catch(() => {});
    }
  }

  // Enter / Leave Room
  function activateRoomView(snap) {
    stopApprovalPolling();
    gateRoomCode = null;

    state.roomCode = snap.room.code;
    state.isOwner = Boolean(snap.room.is_owner);
    state.notepadDirty = false;
    state.notepadSaving = false;
    state.splitMemberIds = null;
    state.editingTxId = null;
    state.editSplitMemberIds = null;
    state.pendingSettle = null;
    state.personalData = null;
    state.filters = { month: "", date_from: "", date_to: "", member_id: "", category: "" };
    if ($("filterMonth")) $("filterMonth").value = "";
    $("filterFrom").value = "";
    $("filterTo").value = "";
    $("filterMember").value = "";
    $("filterCategory").value = "";
    if ($("txPaidBy")) $("txPaidBy").value = "";
    if ($("editTxModal")) $("editTxModal").classList.add("hidden");
    if ($("settleConfirmModal")) $("settleConfirmModal").classList.add("hidden");
    if ($("personalDateInput")) $("personalDateInput").value = todayIso();

    localStorage.setItem("squadroom_last_room", state.roomCode);

    const savedIdentity = localStorage.getItem(`squadroom_player_${state.roomCode}`) || "";
    const memberNames = snap.members.map((m) => m.name);
    if (savedIdentity && memberNames.includes(savedIdentity)) {
      state.activePlayer = savedIdentity;
    } else {
      state.activePlayer = memberNames[0] || "";
    }

    saveRecentRoom(snap.room);
    const url = new URL(window.location.href);
    url.searchParams.set("room", state.roomCode);
    window.history.replaceState({}, "", url.toString());

    document.documentElement.classList.remove("boot-to-room");
    $("lobbyView").classList.add("hidden");
    $("approvalGateView").classList.add("hidden");
    $("roomView").classList.remove("hidden");
    setRoomTab("entry");
    $("txDate").value = todayIso();
    $("todayLabel").textContent = `Today: ${todayIso()}`;

    applySnapshot(snap);

    window.scrollTo(0, 0);
    requestAnimationFrame(() => {
      try {
        $("txAmount")?.focus({ preventScroll: true });
      } catch {
        // Ignore focus errors
      }
    });
  }

  function startRealtimeSync(snap) {
    const isVercelHost = window.location.hostname.endsWith(".vercel.app");
    if (snap?.ws_supported === false || (snap?.ws_supported === undefined && isVercelHost)) {
      if (state.wsReconnectTimer) {
        clearTimeout(state.wsReconnectTimer);
        state.wsReconnectTimer = null;
      }
      if (state.ws) {
        state.ws.onclose = null;
        state.ws.close();
        state.ws = null;
      }
      startPollingFallback();
      return;
    }
    connectWebSocket();
  }

  async function enterRoom(rawCode, prefetchedSnap = null) {
    const code = String(rawCode || "").trim().toUpperCase();
    if (!code) return;

    state.ownerToken = localStorage.getItem(`squadroom_owner_${code}`) || "";
    const startEpoch = state.snapshotEpoch;
    const cachedSnap = !prefetchedSnap ? getCachedSnapshot(code) : null;
    if (cachedSnap) {
      activateRoomView(cachedSnap);
      startRealtimeSync(cachedSnap);
    }

    try {
      let snap = prefetchedSnap;
      if (!snap) {
        if (window.__PREFETCH_ROOM__ && window.__PREFETCH_ROOM__.code === code) {
          const p = window.__PREFETCH_ROOM__.promise;
          window.__PREFETCH_ROOM__ = null;
          snap = await p;
        } else {
          snap = await apiRequest(`/api/rooms/${encodeURIComponent(code)}`);
        }
      }
      if (!cachedSnap) {
        activateRoomView(snap);
        startRealtimeSync(snap);
      } else if (
        state.roomCode === code &&
        state.pendingMutations === 0 &&
        state.snapshotEpoch === startEpoch
      ) {
        applyServerSnapshotWithFilters(snap);
        if (snap.ws_supported === false) {
          startRealtimeSync(snap);
        }
      }
    } catch (err) {
      document.documentElement.classList.remove("boot-to-room");
      clearCachedSnapshot(code);
      if (err.status === 403 && err.data?.access_status) {
        removeRecentRoom(code);
        if (cachedSnap && state.roomCode === code) {
          state.roomCode = null;
          if (state.ws) {
            state.ws.onclose = null;
            state.ws.close();
            state.ws = null;
          }
        }
        showApprovalGate(code, err.data.room_name || code, err.data.access_status);
        return;
      }
      if (err.status === 404) {
        removeRecentRoom(code);
      }
      if (err.status === 404 && localStorage.getItem("squadroom_last_room") === code) {
        localStorage.removeItem("squadroom_last_room");
        if (cachedSnap && state.roomCode === code) {
          leaveRoom();
        }
      }
      if (!cachedSnap && !state.roomCode) {
        $("lobbyView").classList.remove("hidden");
        renderRecentRooms();
      }
      showToast(err.message || "Could not join flat.", "error");
    }
  }

  function leaveRoom() {
    document.documentElement.classList.remove("boot-to-room");
    closeRoomMenu();
    closeSettleConfirmModal();
    state.personalData = null;
    stopApprovalPolling();
    gateRoomCode = null;
    localStorage.removeItem("squadroom_last_room");
    if (state.wsReconnectTimer) {
      clearTimeout(state.wsReconnectTimer);
      state.wsReconnectTimer = null;
    }
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    state.wsFailures = 0;
    if (state.ws) {
      state.ws.onclose = null;
      state.ws.close();
      state.ws = null;
    }
    state.roomCode = null;
    state.snapshot = null;
    state.allTransactions = [];
    state.pendingMutations = 0;
    state.ownerToken = "";
    state.isOwner = false;
    state.notepadDirty = false;
    state.notepadSaving = false;
    const url = new URL(window.location.href);
    url.searchParams.delete("room");
    window.history.replaceState({}, "", url.toString());

    $("roomView").classList.add("hidden");
    $("approvalGateView").classList.add("hidden");
    $("lobbyView").classList.remove("hidden");
    document.title = "Daily Expense Tracker (DET)";
    syncHeroFlatPreview();
    renderRecentRooms();
  }

  // WebSocket Live Sync
  function setWsPill(mode, label) {
    const pill = $("wsStatusPill");
    pill.className = `ws-pill ws-${mode}`;
    $("wsStatusText").textContent = label;
  }

  function startPollingFallback() {
    if (state.pollTimer || !state.roomCode) return;
    setWsPill("live", "AUTO SYNC");
    state.pollTimer = setInterval(async () => {
      if (!state.roomCode || document.hidden || state.pendingMutations > 0) return;
      try {
        await refreshRoomSnapshot();
      } catch {
        // Ignore transient poll error
      }
    }, 5000);
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.roomCode && state.pollTimer && state.pendingMutations === 0) {
      refreshRoomSnapshot().catch(() => { });
    }
  });

  async function syncAfterMutation(res, event, payload) {
    if (res && res.snapshot) {
      applyServerSnapshotWithFilters(res.snapshot);
    }
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
      handleLiveEvent(event, payload);
    }
  }

  function connectWebSocket() {
    if (!state.roomCode) return;
    if (state.ws) {
      state.ws.onclose = null;
      state.ws.close();
    }

    setWsPill("connecting", "CONNECTING");
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const playerParam = encodeURIComponent(state.activePlayer || "");
    const deviceParam = encodeURIComponent(getDeviceId());
    const tokenParam = state.ownerToken ? `&owner_token=${encodeURIComponent(state.ownerToken)}` : "";
    const wsUrl = `${proto}//${window.location.host}/ws/rooms/${encodeURIComponent(state.roomCode)}?player=${playerParam}&device_id=${deviceParam}${tokenParam}`;
    const ws = new WebSocket(wsUrl);
    state.ws = ws;

    ws.onopen = () => {
      state.wsFailures = 0;
      if (state.pollTimer) {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
      }
      setWsPill("live", "LIVE SYNC");
    };

    ws.onmessage = async (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }

      if (msg.event === "pong") return;

      if (msg.snapshot) {
        if (
          (msg.event === "connected" || msg.event === "presence_changed") &&
          state.snapshot &&
          state.snapshot.room?.code === msg.snapshot.room?.code
        ) {
          state.snapshot.online_members = msg.snapshot.online_members || [];
          renderSquadRoster(
            state.snapshot.balances,
            state.snapshot.online_members,
            state.snapshot.room.currency || "₹"
          );
        } else if (state.pendingMutations > 0) {
          // Wait for in-flight optimistic mutation response to reconcile cleanly
        } else if (state.isOwner && msg.event === "join_request_updated") {
          await refreshRoomSnapshot();
        } else {
          applyServerSnapshotWithFilters(msg.snapshot, { fromWs: true });
        }
      }

      handleLiveEvent(msg.event, msg.payload || {});
    };

    ws.onclose = (ev) => {
      state.wsFailures += 1;
      if (!state.roomCode) return;
      if (ev && ev.code === 4403) {
        clearCachedSnapshot(state.roomCode);
        refreshRoomSnapshot().catch(() => { });
        return;
      }
      if (ev && ev.code === 4004) {
        leaveRoom();
        return;
      }
      if (state.wsFailures >= 2) {
        startPollingFallback();
        return;
      }
      setWsPill("offline", "RECONNECTING");
      state.wsReconnectTimer = setTimeout(() => {
        connectWebSocket();
      }, 2000);
    };

    ws.onerror = () => {
      setWsPill("offline", "DISCONNECTED");
    };
  }

  function markLocalEvent(key) {
    state.recentLocalEvents.set(key, Date.now() + 8000);
  }

  function consumeLocalEvent(key) {
    const exp = state.recentLocalEvents.get(key);
    if (!exp) return false;
    state.recentLocalEvents.delete(key);
    return Date.now() <= exp;
  }

  function handleLiveEvent(event, payload) {
    const currency = state.snapshot?.room?.currency || "₹";
    if (event === "tx_added" && payload.transaction) {
      const tx = payload.transaction;
      if (consumeLocalEvent(`tx_added:${tx.title}:${tx.amount_cents}:${tx.tx_date}`)) {
        return;
      }
      const msg = `${tx.paid_by_name} added ${formatMoney(tx.amount, currency)} • ${tx.title}`;
      pushActivity(msg);
      showToast(msg, "success");
    } else if (event === "tx_updated" && payload.transaction) {
      const tx = payload.transaction;
      if (consumeLocalEvent(`tx_updated:${tx.id}:${tx.amount_cents}:${tx.title}`)) {
        return;
      }
      showToast(`Updated ${tx.title} (${formatMoney(tx.amount, currency)})`, "info");
    } else if (event === "tx_deleted" && payload.transaction) {
      const tx = payload.transaction;
      const msg = `Removed "${tx.title}" (${formatMoney(tx.amount, currency)})`;
      pushActivity(msg);
    } else if (event === "member_added" && payload.member) {
      if (consumeLocalEvent(`member_added:${String(payload.member.name || "").toLowerCase()}`)) {
        return;
      }
      const msg = `${payload.member.name} joined the squad!`;
      pushActivity(msg);
      showToast(msg, "info");
    } else if (event === "member_removed" && payload.member) {
      pushActivity(`${payload.member.name} left the squad.`);
    } else if (event === "join_request_updated" && payload.request && state.isOwner) {
      showToast(`${payload.request.requester_name} requested approval to join!`, "info");
    } else if (event === "notepad_updated" && payload.notepad) {
      const note = payload.notepad;
      if (consumeLocalEvent(`notepad_updated:${note.notepad_updated_at || ""}`)) {
        return;
      }
      const who = note.notepad_updated_by || "A roommate";
      showToast(`${who} updated the room notepad.`, "info");
    } else if (event === "budget_updated" && payload.budget) {
      const b = payload.budget;
      if (consumeLocalEvent(`budget_updated:${b.monthly_budget_cents}`)) {
        return;
      }
      showToast(
        b.monthly_budget_cents > 0
          ? `Monthly budget updated to ${formatMoney(b.monthly_budget, currency)}`
          : "Monthly budget cleared.",
        "info"
      );
    } else if (event === "presence_changed" && payload.player) {
      if (payload.status === "joined") {
        pushActivity(`${payload.player} is now online in the room.`);
      } else if (payload.status === "left") {
        pushActivity(`${payload.player} went offline.`);
      }
    }
  }

  // Render full snapshot
  function applySnapshot(
    snap,
    { fromWs = false, keepAllTransactions = false, skipDiskCache = false } = {}
  ) {
    state.snapshot = snap;
    if (!keepAllTransactions && !hasActiveFilters() && Array.isArray(snap.transactions)) {
      state.allTransactions = snap.transactions;
    }
    if (!skipDiskCache && snap.room?.code && !hasActiveFilters()) {
      saveCachedSnapshot(snap.room.code, snap);
    }
    const { room, members, online_members, summary, balances, settlements, daily_report } = snap;
    const currency = room.currency || "₹";

    if (!fromWs && typeof room.is_owner === "boolean") {
      state.isOwner = room.is_owner;
    }

    const displayTitle = formatFlatTitle(room.name);
    $("hudRoomName").textContent = displayTitle;
    $("hudRoomCode").textContent = room.code;
    document.title = `${displayTitle} // Daily Expense Tracker (DET)`;
    document.querySelectorAll(".curr-sym").forEach((el) => {
      el.textContent = currency;
    });

    // Owner access badge & action
    const ownerBadge = $("ownerBadge");
    const ownerActionBtn = $("ownerActionBtn");
    const addMemberForm = $("addMemberForm");
    if (ownerBadge && ownerActionBtn) {
      if (state.isOwner) {
        ownerBadge.textContent = "OWNER";
        ownerBadge.className = "tag-pill tag-green";
        ownerActionBtn.textContent = "Owner Key";
        ownerActionBtn.title = "Copy Owner Key to use on another device";
        ownerActionBtn.classList.toggle("hidden", !state.ownerToken);
      } else {
        ownerBadge.textContent = "MEMBER";
        ownerBadge.className = "tag-pill tag-amber";
        ownerActionBtn.textContent = "Unlock Owner";
        ownerActionBtn.title = "Enter the Owner Key to unlock admin actions";
        ownerActionBtn.classList.remove("hidden");
      }
    }
    if (addMemberForm) {
      addMemberForm.classList.toggle("hidden", !state.isOwner);
    }

    // Active identity (resolved automatically from joined/saved identity or first member)
    const prevPlayer = state.activePlayer;
    if (!members.some((m) => m.name === prevPlayer)) {
      state.activePlayer = members[0]?.name || "";
    }

    // Paid by & Filter Member selects
    const paidBySelect = $("txPaidBy");
    const prevPaidBy = paidBySelect.value;
    paidBySelect.innerHTML = members
      .map((m) => `<option value="${m.id}">${escapeHtml(m.name)}</option>`)
      .join("");
    if (prevPaidBy && members.some((m) => String(m.id) === String(prevPaidBy))) {
      paidBySelect.value = prevPaidBy;
    } else {
      const me = members.find((m) => m.name === state.activePlayer);
      if (me) paidBySelect.value = String(me.id);
    }

    const filterMemberSelect = $("filterMember");
    const prevFilterMember = filterMemberSelect.value;
    filterMemberSelect.innerHTML =
      `<option value="">All Squad</option>` +
      members.map((m) => `<option value="${m.id}">${escapeHtml(m.name)}</option>`).join("");
    filterMemberSelect.value = prevFilterMember;

    // Squad Roster Cards
    renderSquadRoster(balances, online_members, currency);

    // Settlements
    renderSettlements(settlements, currency);

    // Equal Split Member Selector
    renderSplitControls(members, currency);

    // Shared Room Notepad
    renderRoomNotepad(room);

    // Admin Join Requests & Access
    renderJoinRequests(snap.join_requests || []);

    // KPIs
    $("kpiTotalSpend").textContent = formatMoney(summary.total_expense, currency);
    $("kpiEntryCount").textContent = String(summary.filtered_count);

    const myBal = balances.find((b) => b.name === state.activePlayer);
    const kpiMyNet = $("kpiMyNet");
    if (myBal) {
      kpiMyNet.textContent = formatMoney(myBal.net_amount, currency);
      kpiMyNet.className = `kpi-value ${myBal.net_cents > 0 ? "net-pos" : myBal.net_cents < 0 ? "net-neg" : "net-zero"
        }`;
    } else {
      kpiMyNet.textContent = formatMoney(0, currency);
      kpiMyNet.className = "kpi-value";
    }

    // Bottom Total Spend Till Now footer
    if ($("footerTotalSpendTillNow")) {
      $("footerTotalSpendTillNow").textContent = formatMoney(summary.total_expense, currency);
    }
    if ($("footerTotalEntries")) {
      $("footerTotalEntries").textContent = String(summary.transaction_count);
    }
    if ($("footerFilteredWrap") && $("footerFilteredSpend")) {
      const filteredActive = hasActiveFilters();
      $("footerFilteredWrap").classList.toggle("hidden", !filteredActive);
      $("footerFilteredSpend").textContent = formatMoney(summary.filtered_expense, currency);
    }

    // Daily Report & Recent 5 Entries
    renderDailyReport(daily_report, currency);
    renderRecentEntries(state.allTransactions, currency);

    // Spend by Category & Monthly Budget
    renderCategoryBreakdown(snap.category_breakdown || [], summary.total_expense, currency);
    renderMonthlyBudget(room, summary, currency);
  }

  function renderCategoryBreakdown(breakdown, totalExpense, currency) {
    const listEl = $("categoryBreakdownList");
    const totalEl = $("catTotalSpendLabel");
    if (totalEl) {
      totalEl.textContent = `${formatMoney(totalExpense, currency)} total`;
    }
    if (!listEl) return;
    if (!breakdown.length) {
      listEl.innerHTML = `<p class="muted-text">No expenses recorded yet. Log an expense to see category breakdown.</p>`;
      return;
    }

    listEl.innerHTML = breakdown
      .map((item) => {
        const catSlug = String(item.category || "general").toLowerCase().replace(/[^a-z0-9]/g, "");
        const pct = Math.min(100, Math.max(0, Number(item.percent) || 0));
        return `
          <button type="button" class="cat-bar-item" data-category="${escapeHtml(item.category)}">
            <div class="cat-bar-head">
              <div class="cat-bar-left">
                <span class="cat-badge cat-${escapeHtml(catSlug)}">${escapeHtml(item.category)}</span>
                <span class="cat-bar-count">${item.tx_count} ${item.tx_count === 1 ? "entry" : "entries"} • ${pct.toFixed(1)}%</span>
              </div>
              <span class="cat-bar-right">${formatMoney(item.amount, currency)}</span>
            </div>
            <div class="cat-bar-track">
              <div class="cat-bar-fill" style="width:${pct}%"></div>
            </div>
          </button>`;
      })
      .join("");

    listEl.querySelectorAll(".cat-bar-item").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const cat = btn.dataset.category || "";
        state.filters = { month: "", date_from: "", date_to: "", member_id: "", category: cat };
        if ($("filterMonth")) $("filterMonth").value = "";
        if ($("filterFrom")) $("filterFrom").value = "";
        if ($("filterTo")) $("filterTo").value = "";
        if ($("filterMember")) $("filterMember").value = "";
        if ($("filterCategory")) $("filterCategory").value = cat;
        if (!applyLocalFiltersNow()) {
          await refreshRoomSnapshot().catch(() => {});
        }
        setRoomTab("report");
      });
    });
  }

  function renderMonthlyBudget(room, summary, currency) {
    const budgetCents = Number(room?.monthly_budget_cents || 0);
    const spentCents = Number(summary?.current_month_spend_cents || 0);
    const monthLabel = $("budgetMonthLabel");
    const targetEl = $("budgetTargetVal");
    const spentEl = $("budgetSpentVal");
    const remainingEl = $("budgetRemainingVal");
    const progressWrap = $("budgetProgressWrap");
    const progressBar = $("budgetProgressBar");
    const progressText = $("budgetProgressText");
    const inputEl = $("budgetAmountInput");
    const clearBtn = $("clearBudgetBtn");

    if (monthLabel && summary?.current_month) {
      monthLabel.textContent = summary.current_month;
    }
    if (spentEl) {
      spentEl.textContent = formatMoney(spentCents / 100, currency);
    }
    if (clearBtn) {
      clearBtn.classList.toggle("hidden", budgetCents <= 0);
    }
    if (inputEl && document.activeElement !== inputEl) {
      inputEl.value = budgetCents > 0 ? (budgetCents / 100).toFixed(2) : "";
    }

    if (budgetCents <= 0) {
      if (targetEl) targetEl.textContent = "Not Set";
      if (remainingEl) {
        remainingEl.textContent = "—";
        remainingEl.className = "kpi-value";
      }
      if (progressWrap) progressWrap.classList.add("hidden");
      return;
    }

    if (targetEl) {
      targetEl.textContent = formatMoney(budgetCents / 100, currency);
    }
    const diffCents = budgetCents - spentCents;
    const pct = (spentCents / budgetCents) * 100;
    if (remainingEl) {
      remainingEl.textContent =
        diffCents >= 0
          ? formatMoney(diffCents / 100, currency)
          : `-${formatMoney(Math.abs(diffCents) / 100, currency)}`;
      remainingEl.className = `kpi-value ${diffCents >= 0 ? "net-pos" : "net-neg"}`;
    }
    if (progressWrap && progressBar && progressText) {
      progressWrap.classList.remove("hidden");
      progressBar.style.width = `${Math.min(100, Math.max(0, pct))}%`;
      progressBar.classList.toggle("is-over", pct >= 100);
      progressBar.classList.toggle("is-warn", pct >= 80 && pct < 100);
      progressText.textContent =
        diffCents >= 0
          ? `${pct.toFixed(1)}% of monthly budget used`
          : `${pct.toFixed(1)}% used — over budget by ${formatMoney(Math.abs(diffCents) / 100, currency)}`;
    }
  }

  function getSelectedSplitMemberIds(members, selectedSetOverride = state.splitMemberIds) {
    const activeIds = (members || []).map((m) => Number(m.id));
    if (!selectedSetOverride) return activeIds;
    const filtered = activeIds.filter((id) => selectedSetOverride.has(id));
    return filtered.length ? filtered : activeIds;
  }

  function updateSplitPreview() {
    const members = state.snapshot?.members || [];
    const currency = state.snapshot?.room?.currency || "₹";
    const summaryEl = $("splitSummaryText");
    const totalAmt = parseFloat($("txAmount")?.value || "0") || 0;
    const totalCents = totalAmt > 0 ? toCents(totalAmt) : 0;
    const selectedIds = getSelectedSplitMemberIds(members);
    if (summaryEl) {
      if (!members.length) {
        summaryEl.textContent = "No members";
      } else if (totalCents > 0) {
        const perPerson = (totalCents / selectedIds.length) / 100;
        summaryEl.textContent = `${selectedIds.length} of ${members.length} • ${formatMoney(perPerson, currency)} each`;
      } else if (selectedIds.length === members.length) {
        summaryEl.textContent = `All ${members.length} equal`;
      } else {
        summaryEl.textContent = `${selectedIds.length} of ${members.length} selected`;
      }
    }
  }

  function renderSplitControls(members, currency) {
    const chipsEl = $("splitMemberChips");
    if (!chipsEl) return;

    const validSet = new Set((members || []).map((m) => Number(m.id)));
    if (state.splitMemberIds) {
      const next = new Set([...state.splitMemberIds].filter((id) => validSet.has(id)));
      state.splitMemberIds = next.size ? next : null;
    }

    const selectedSet = new Set(getSelectedSplitMemberIds(members));
    chipsEl.innerHTML = (members || [])
      .map((m) => {
        const isSel = selectedSet.has(Number(m.id));
        return `<button type="button" class="split-member-chip ${isSel ? "selected" : ""}" data-member-id="${m.id}">
          <span class="chip-dot" style="background:${escapeHtml(m.color)}"></span>
          <span>${escapeHtml(m.name)}</span>
        </button>`;
      })
      .join("");

    chipsEl.querySelectorAll(".split-member-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        const mid = Number(chip.dataset.memberId);
        const cur = new Set(getSelectedSplitMemberIds(state.snapshot?.members || []));
        if (cur.has(mid)) {
          if (cur.size <= 1) {
            showToast("At least 1 person must be in the split.", "error");
            return;
          }
          cur.delete(mid);
        } else {
          cur.add(mid);
        }
        const allIds = (state.snapshot?.members || []).map((m) => Number(m.id));
        state.splitMemberIds = cur.size === allIds.length ? null : cur;
        renderSplitControls(state.snapshot?.members || [], currency);
      });
    });

    updateSplitPreview();
  }

  function renderEditSplitControls() {
    const members = state.snapshot?.members || [];
    const currency = state.snapshot?.room?.currency || "₹";
    const chipsEl = $("editSplitMemberChips");
    const summaryEl = $("editSplitSummary");
    if (!chipsEl) return;

    const selectedIds = getSelectedSplitMemberIds(members, state.editSplitMemberIds);
    const selectedSet = new Set(selectedIds);

    if (summaryEl) {
      const totalAmt = parseFloat($("editTxAmount")?.value || "0") || 0;
      if (totalAmt > 0 && selectedIds.length) {
        const perPerson = (toCents(totalAmt) / selectedIds.length) / 100;
        summaryEl.textContent = `${selectedIds.length} of ${members.length} • ${formatMoney(perPerson, currency)} each`;
      } else if (selectedIds.length === members.length) {
        summaryEl.textContent = `All ${members.length} equal`;
      } else {
        summaryEl.textContent = `${selectedIds.length} of ${members.length} selected`;
      }
    }

    chipsEl.innerHTML = members
      .map((m) => {
        const isSel = selectedSet.has(Number(m.id));
        return `<button type="button" class="split-member-chip ${isSel ? "selected" : ""}" data-member-id="${m.id}">
          <span class="chip-dot" style="background:${escapeHtml(m.color)}"></span>
          <span>${escapeHtml(m.name)}</span>
        </button>`;
      })
      .join("");

    chipsEl.querySelectorAll(".split-member-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        const mid = Number(chip.dataset.memberId);
        const cur = new Set(getSelectedSplitMemberIds(members, state.editSplitMemberIds));
        if (cur.has(mid)) {
          if (cur.size <= 1) {
            showToast("At least 1 person must be in the split.", "error");
            return;
          }
          cur.delete(mid);
        } else {
          cur.add(mid);
        }
        state.editSplitMemberIds = cur.size === members.length ? null : cur;
        renderEditSplitControls();
      });
    });
  }

  function openEditTxModal(txId) {
    const modal = $("editTxModal");
    if (!modal || !state.snapshot) return;
    const tx = state.allTransactions.find((t) => Number(t.id) === Number(txId));
    if (!tx || tx.tx_type === "settlement") return;

    const members = state.snapshot.members || [];
    state.editingTxId = Number(tx.id);

    const paidByEl = $("editTxPaidBy");
    if (paidByEl) {
      paidByEl.innerHTML = members
        .map((m) => `<option value="${m.id}">${escapeHtml(m.name)}</option>`)
        .join("");
      paidByEl.value = String(tx.paid_by_member_id);
    }
    if ($("editTxAmount")) $("editTxAmount").value = Number(tx.amount).toFixed(2);
    if ($("editTxDate")) $("editTxDate").value = tx.tx_date || todayIso();
    if ($("editTxTitle")) $("editTxTitle").value = tx.title || "";
    if ($("editTxCategory")) $("editTxCategory").value = tx.category || "General";

    const txSplitIds = (tx.splits || [])
      .map((sp) => Number(sp.member_id))
      .filter((id) => members.some((m) => Number(m.id) === id));
    state.editSplitMemberIds =
      txSplitIds.length && txSplitIds.length < members.length ? new Set(txSplitIds) : null;

    renderEditSplitControls();
    modal.classList.remove("hidden");
    requestAnimationFrame(() => {
      try {
        $("editTxAmount")?.focus();
      } catch {
        // Ignore focus errors
      }
    });
  }

  function closeEditTxModal() {
    state.editingTxId = null;
    state.editSplitMemberIds = null;
    const modal = $("editTxModal");
    if (modal) modal.classList.add("hidden");
  }

  function updateNotepadMeta(room, value) {
    const metaEl = $("notepadMeta");
    const statusEl = $("notepadStatus");
    const len = String(value || "").length;
    if (metaEl) {
      const by = room?.notepad_updated_by ? ` • Edited by ${room.notepad_updated_by}` : "";
      metaEl.textContent = `${len} / 2000${by}`;
    }
    if (statusEl && !state.notepadSaving) {
      statusEl.textContent = state.notepadDirty ? "Unsaved" : "Saved";
      statusEl.classList.toggle("is-dirty", state.notepadDirty);
    }
  }

  function renderRoomNotepad(room) {
    const input = $("roomNotepadInput");
    if (!input) return;
    const serverText = room?.notepad || "";
    if (!state.notepadDirty) {
      input.value = serverText;
    }
    updateNotepadMeta(room, input.value);
  }

  function renderSquadRoster(balances, onlineMembers, currency) {
    const onlineSet = new Set((onlineMembers || []).map((n) => n.toLowerCase()));
    $("squadCountText").textContent = `${balances.length} ${balances.length === 1 ? "person" : "people"} • ${onlineSet.size} online`;

    const grid = $("squadRosterGrid");
    grid.innerHTML = balances
      .map((b) => {
        const isOnline = onlineSet.has(b.name.toLowerCase());
        const isMe = b.name === state.activePlayer;
        const netCls = b.net_cents > 0 ? "net-pos" : b.net_cents < 0 ? "net-neg" : "net-zero";
        const netLabel =
          b.net_cents > 0
            ? `+${formatMoney(b.net_amount, currency)}`
            : formatMoney(b.net_amount, currency);

        return `
          <div class="player-card ${isMe ? "is-me" : ""}" style="border-left-color:${escapeHtml(b.color)}">
            <div class="player-top">
              <div class="player-id">
                <span class="avatar" style="background:${escapeHtml(b.color)}">${escapeHtml(initials(b.name))}</span>
                <span class="player-name" title="${escapeHtml(b.name)}">
                  ${escapeHtml(b.name)} ${isMe ? "(You)" : ""}
                </span>
              </div>
              <div style="display:flex;align-items:center;gap:4px;">
                ${isOnline ? `<span class="online-badge">ONLINE</span>` : `<span class="offline-badge">IDLE</span>`}
                ${state.isOwner && Number(b.net_cents) === 0 ? `<button type="button" class="remove-member-btn" data-member-id="${b.member_id}" title="Remove member">&times;</button>` : ""}
              </div>
            </div>
            <div class="player-stats">
              <div class="stat-cell">
                <span>Paid</span>
                <strong>${formatMoney(b.expense_paid, currency)}</strong>
              </div>
              <div class="stat-cell">
                <span>Share</span>
                <strong>${formatMoney(b.expense_share, currency)}</strong>
              </div>
              <div class="stat-cell">
                <span>Net</span>
                <strong class="${netCls}">${netLabel}</strong>
              </div>
            </div>
          </div>`;
      })
      .join("");

    grid.querySelectorAll(".remove-member-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const memberId = Number(btn.dataset.memberId);
        const member = (state.snapshot?.members || []).find((m) => Number(m.id) === memberId);
        const bal = (state.snapshot?.balances || []).find((x) => Number(x.member_id) === memberId);
        if (bal && Number(bal.net_cents) !== 0) {
          showToast(
            `Cannot remove '${member?.name || "this member"}' until their split balance is 0.`,
            "error"
          );
          return;
        }
        const hasExistingTxs = state.allTransactions.some(
          (tx) =>
            Number(tx.paid_by_member_id) === memberId ||
            (tx.splits || []).some((sp) => Number(sp.member_id) === memberId)
        );
        if (hasExistingTxs) {
          const ok = window.confirm(
            `Remove '${member?.name || "this member"}' from the squad? Their settled (0.00) history will remain in the ledger.`
          );
          if (!ok) return;
        }
        try {
          await runOptimisticMutation(
            (prevSnap, prevAllTxs) => {
              const nextMembers = (prevSnap.members || []).filter((m) => Number(m.id) !== memberId);
              return {
                nextAllTxs: prevAllTxs,
                nextSnap: rebuildLocalSnapshot(prevSnap, nextMembers, prevAllTxs, state.filters),
              };
            },
            () =>
              apiRequest(
                `/api/rooms/${encodeURIComponent(state.roomCode)}/members/${memberId}`,
                { method: "DELETE", headers: { "X-Lite-Response": "1" } }
              ),
            "Roommate removed."
          );
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });
  }

  function renderJoinRequests(requests) {
    const card = $("adminRequestsCard");
    const listEl = $("joinRequestsList");
    const menuBtn = $("menuApprovalsBtn");
    const badgeOuter = $("menuApprovalsBadge");
    const badgeInner = $("menuApprovalsInnerBadge");
    const showApprovals = Boolean(state.isOwner && requests && requests.length);
    const pendingCount = state.isOwner
      ? (requests || []).filter((r) => r.status === "pending").length
      : 0;

    if (menuBtn) menuBtn.classList.toggle("hidden", !showApprovals);
    [badgeOuter, badgeInner].forEach((b) => {
      if (!b) return;
      b.textContent = String(pendingCount);
      b.classList.toggle("hidden", pendingCount === 0);
    });

    if (!card || !listEl) return;

    if (!showApprovals) {
      card.classList.add("hidden");
      listEl.innerHTML = "";
      return;
    }

    card.classList.remove("hidden");
    listEl.innerHTML = requests
      .map((r) => {
        const isPending = r.status === "pending";
        return `
          <div class="request-row">
            <div class="request-info">
              <div class="request-name">${escapeHtml(r.requester_name)}</div>
              <div class="request-sub">${isPending ? "Waiting for 1st-time approval" : "Approved device"}</div>
            </div>
            <div class="request-actions">
              ${isPending
            ? `<button type="button" class="btn btn-emerald btn-sm approve-req-btn" data-req-id="${r.id}">Approve</button>
                     <button type="button" class="btn btn-danger-ghost btn-sm reject-req-btn" data-req-id="${r.id}">Reject</button>`
            : `<button type="button" class="btn btn-danger-ghost btn-sm reject-req-btn" data-req-id="${r.id}">Revoke</button>`
          }
            </div>
          </div>`;
      })
      .join("");

    listEl.querySelectorAll(".approve-req-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const reqId = Number(btn.dataset.reqId);
        const reqObj = (state.snapshot?.join_requests || []).find((r) => Number(r.id) === reqId);
        try {
          await runOptimisticMutation(
            (prevSnap, prevAllTxs) => {
              const nextReqs = (prevSnap.join_requests || []).map((r) =>
                Number(r.id) === reqId ? { ...r, status: "approved" } : r
              );
              const nextMembers = [...(prevSnap.members || [])];
              if (
                reqObj?.requester_name &&
                !nextMembers.some((m) => m.name.toLowerCase() === reqObj.requester_name.toLowerCase())
              ) {
                nextMembers.push({
                  id: -Date.now(),
                  room_code: state.roomCode,
                  name: reqObj.requester_name,
                  color: COLORS[nextMembers.length % COLORS.length],
                });
              }
              return {
                nextAllTxs: prevAllTxs,
                nextSnap: rebuildLocalSnapshot(prevSnap, nextMembers, prevAllTxs, state.filters, nextReqs),
              };
            },
            () =>
              apiRequest(
                `/api/rooms/${encodeURIComponent(state.roomCode)}/join-requests/${reqId}/approve`,
                { method: "POST" }
              ),
            `Approved ${reqObj?.requester_name || "roommate"}!`
          );
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });

    listEl.querySelectorAll(".reject-req-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const reqId = Number(btn.dataset.reqId);
        try {
          await runOptimisticMutation(
            (prevSnap, prevAllTxs) => {
              const nextReqs = (prevSnap.join_requests || []).filter((r) => Number(r.id) !== reqId);
              return {
                nextAllTxs: prevAllTxs,
                nextSnap: rebuildLocalSnapshot(prevSnap, prevSnap.members || [], prevAllTxs, state.filters, nextReqs),
              };
            },
            () =>
              apiRequest(
                `/api/rooms/${encodeURIComponent(state.roomCode)}/join-requests/${reqId}/reject`,
                { method: "POST" }
              )
          );
          showToast("Access updated.", "info");
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });
  }

  function openSettleConfirmModal(pending) {
    state.pendingSettle = pending;
    const modal = $("settleConfirmModal");
    const details = $("settleConfirmDetails");
    const input = $("settleConfirmInput");
    const confirmBtn = $("confirmSettleBtn");
    if (!modal || !details || !input || !confirmBtn) return;

    const currency = state.snapshot?.room?.currency || "₹";
    details.textContent =
      pending.kind === "personal"
        ? `Personal Settle: ${pending.label} • ${formatMoney(pending.amount, currency)}`
        : `${pending.fromName} → ${pending.toName} • ${formatMoney(pending.amount, currency)}`;
    input.value = "";
    confirmBtn.disabled = true;
    modal.classList.remove("hidden");
    requestAnimationFrame(() => {
      try {
        input.focus();
      } catch {
        // Ignore
      }
    });
  }

  function closeSettleConfirmModal() {
    state.pendingSettle = null;
    const modal = $("settleConfirmModal");
    const input = $("settleConfirmInput");
    const confirmBtn = $("confirmSettleBtn");
    if (modal) modal.classList.add("hidden");
    if (input) input.value = "";
    if (confirmBtn) confirmBtn.disabled = true;
  }

  async function executeFlatSettlement(pending) {
    const { fromId, toId, fromName, toName, amount } = pending;
    const title = `Settlement: ${fromName} → ${toName}`;
    const txDate = todayIso();
    const amtCents = toCents(amount);
    const members = state.snapshot?.members || [];
    const payer = members.find((m) => Number(m.id) === fromId);
    const receiver = members.find((m) => Number(m.id) === toId);
    const tempTxId = -Date.now();
    const optimisticTx = {
      id: tempTxId,
      room_code: state.roomCode,
      paid_by_member_id: fromId,
      paid_by_name: payer?.name || fromName,
      paid_by_color: payer?.color || "#10b981",
      title,
      category: "Settlement",
      amount_cents: amtCents,
      amount: amtCents / 100,
      tx_date: txDate,
      tx_type: "settlement",
      notes: "",
      created_by_name: state.activePlayer,
      splits: [
        {
          member_id: toId,
          member_name: receiver?.name || toName,
          member_color: receiver?.color || "#f5a623",
          share_cents: amtCents,
          share_amount: amtCents / 100,
        },
      ],
    };
    markLocalEvent(`tx_added:${title}:${amtCents}:${txDate}`);
    try {
      await runOptimisticMutation(
        (prevSnap, prevAllTxs) => {
          const nextTxs = [optimisticTx, ...prevAllTxs];
          return {
            nextAllTxs: nextTxs,
            nextSnap: rebuildLocalSnapshot(prevSnap, prevSnap.members || [], nextTxs, state.filters),
          };
        },
        () =>
          apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/transactions`, {
            method: "POST",
            headers: { "X-Lite-Response": "1" },
            body: JSON.stringify({
              paid_by_member_id: fromId,
              title,
              amount,
              tx_date: txDate,
              category: "Settlement",
              tx_type: "settlement",
              created_by_name: state.activePlayer,
              split_member_ids: [toId],
            }),
          }),
        `${title} recorded!`,
        (res, curSnap, curAllTxs) => {
          if (!res.transaction) return null;
          const nextTxs = curAllTxs.map((t) => (t.id === tempTxId ? res.transaction : t));
          return {
            nextAllTxs: nextTxs,
            nextSnap: rebuildLocalSnapshot(curSnap, curSnap.members || [], nextTxs, state.filters),
          };
        }
      );
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function loadPersonalEntries() {
    if (!state.roomCode) return;
    const data = await apiRequest(
      `/api/rooms/${encodeURIComponent(state.roomCode)}/personal-entries`
    );
    state.personalData = data;
    renderPersonalEntries(data);
  }

  function renderPersonalEntries(data) {
    const currency = data?.currency || state.snapshot?.room?.currency || "₹";
    const summary = data?.summary || { receivable: 0, payable: 0, net: 0, net_cents: 0 };
    const balances = data?.friend_balances || [];
    const entries = data?.entries || [];

    if ($("personalReceivableVal")) {
      $("personalReceivableVal").textContent = formatMoney(summary.receivable || 0, currency);
    }
    if ($("personalPayableVal")) {
      $("personalPayableVal").textContent = formatMoney(summary.payable || 0, currency);
    }
    if ($("personalNetVal")) {
      const netEl = $("personalNetVal");
      const nc = Number(summary.net_cents || 0);
      netEl.textContent = nc > 0 ? `+${formatMoney(summary.net, currency)}` : formatMoney(summary.net || 0, currency);
      netEl.className = `kpi-value ${nc > 0 ? "net-pos" : nc < 0 ? "net-neg" : "net-zero"}`;
    }

    const dl = $("personalFriendSuggestions");
    if (dl) {
      dl.innerHTML = balances
        .map((b) => `<option value="${escapeHtml(b.friend_name)}"></option>`)
        .join("");
    }

    const balEl = $("personalBalancesList");
    if (balEl) {
      if (!balances.length) {
        balEl.innerHTML = `<p class="muted-text">No personal out-of-room entries yet.</p>`;
      } else {
        balEl.innerHTML = balances
          .map((b) => {
            const nc = Number(b.net_cents || 0);
            const statusText =
              nc > 0
                ? `${escapeHtml(b.friend_name)} owes you ${formatMoney(b.net_amount, currency)}`
                : nc < 0
                  ? `You owe ${escapeHtml(b.friend_name)} ${formatMoney(Math.abs(b.net_amount), currency)}`
                  : `${escapeHtml(b.friend_name)} • Settled`;
            const cls = nc > 0 ? "net-pos" : nc < 0 ? "net-neg" : "net-zero";
            return `
              <div class="settlement-row">
                <div class="settlement-flow">
                  <strong class="${cls}">${statusText}</strong>
                </div>
                ${nc !== 0
                  ? `<button
                        type="button"
                        class="btn btn-emerald btn-sm personal-settle-btn"
                        data-friend="${escapeHtml(b.friend_name)}"
                        data-net-cents="${nc}"
                      >Settle Up</button>`
                  : ""
                }
              </div>`;
          })
          .join("");

        balEl.querySelectorAll(".personal-settle-btn").forEach((btn) => {
          btn.addEventListener("click", () => {
            const friendName = btn.dataset.friend || "";
            const nc = Number(btn.dataset.netCents || 0);
            const amt = Math.abs(nc) / 100;
            const direction = nc > 0 ? "received" : "gave";
            const label =
              nc > 0 ? `${friendName} → You` : `You → ${friendName}`;
            openSettleConfirmModal({
              kind: "personal",
              friendName,
              direction,
              amount: amt,
              label,
            });
          });
        });
      }
    }

    const listEl = $("personalEntriesList");
    if (listEl) {
      if (!entries.length) {
        listEl.innerHTML = `<p class="muted-text">Add an out-of-room payment on the left to track it separately from the flat.</p>`;
      } else {
        listEl.innerHTML = entries
          .map((e) => {
            const isGave = e.direction === "gave";
            const sign = isGave ? "+" : "-";
            const amtCls = isGave ? "net-pos" : "net-neg";
            const dirLabel = isGave ? "You paid / gave" : "You borrowed / received";
            return `
              <div class="personal-entry-row">
                <div class="personal-entry-info">
                  <div class="personal-entry-title">${escapeHtml(e.friend_name)} • ${escapeHtml(e.title)}</div>
                  <div class="personal-entry-sub">${escapeHtml(e.entry_date)} • ${dirLabel}</div>
                </div>
                <div class="personal-entry-right">
                  <span class="personal-entry-amt ${amtCls}">${sign}${formatMoney(e.amount, currency)}</span>
                  <button type="button" class="remove-member-btn del-personal-btn" data-entry-id="${e.id}" title="Delete personal entry">&times;</button>
                </div>
              </div>`;
          })
          .join("");

        listEl.querySelectorAll(".del-personal-btn").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const entryId = Number(btn.dataset.entryId);
            btn.disabled = true;
            try {
              const res = await apiRequest(
                `/api/rooms/${encodeURIComponent(state.roomCode)}/personal-entries/${entryId}`,
                { method: "DELETE" }
              );
              if (res.personal) {
                state.personalData = res.personal;
                renderPersonalEntries(res.personal);
              }
              showToast("Personal entry removed.", "info");
            } catch (err) {
              if (!handleRoomAccessRevoked(err)) showToast(err.message, "error");
            } finally {
              btn.disabled = false;
            }
          });
        });
      }
    }
  }

  function renderSettlements(settlements, currency) {
    const container = $("settlementList");
    if (!settlements.length) {
      container.innerHTML = `<p class="muted-text">All squad balances are completely settled!</p>`;
      return;
    }

    container.innerHTML = settlements
      .map(
        (s) => `
        <div class="settlement-row">
          <div class="settlement-flow">
            <strong style="color:${escapeHtml(s.from_color)}">${escapeHtml(s.from_name)}</strong>
            <span class="settlement-arrow">→</span>
            <strong style="color:${escapeHtml(s.to_color)}">${escapeHtml(s.to_name)}</strong>
            <div class="settlement-amt">${formatMoney(s.amount, currency)}</div>
          </div>
          ${state.isOwner
            ? `<button
                  type="button"
                  class="btn btn-emerald btn-sm settle-btn"
                  data-from="${s.from_member_id}"
                  data-to="${s.to_member_id}"
                  data-from-name="${escapeHtml(s.from_name)}"
                  data-to-name="${escapeHtml(s.to_name)}"
                  data-amount="${s.amount}"
                >
                  Settle Up
                </button>`
            : ""
          }
        </div>`
      )
      .join("");

    container.querySelectorAll(".settle-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        openSettleConfirmModal({
          kind: "flat",
          fromId: Number(btn.dataset.from),
          toId: Number(btn.dataset.to),
          fromName: btn.dataset.fromName || "",
          toName: btn.dataset.toName || "",
          amount: Number(btn.dataset.amount),
        });
      });
    });
  }

  function renderTransactionRowHtml(tx, currency, { showDate = false } = {}) {
    const isSettle = tx.tx_type === "settlement";
    const catClass = isSettle
      ? "settle-badge"
      : `cat-${String(tx.category || "general").toLowerCase().replace(/[^a-z0-9]/g, "")}`;
    const splitText = (tx.splits || [])
      .map((sp) => `${sp.member_name}: ${formatMoney(sp.share_amount, currency)}`)
      .join(" • ");
    const datePrefix = showDate && tx.tx_date ? `${formatDateHeading(tx.tx_date).label} • ` : "";
    const loggedBy = tx.created_by_name ? ` • Added by ${tx.created_by_name}` : "";
    const notesHtml = tx.notes ? ` • <em>${escapeHtml(tx.notes)}</em>` : "";

    return `
      <div class="tx-row ${isSettle ? "tx-settlement" : ""}">
        <span class="avatar" style="background:${escapeHtml(tx.paid_by_color)}">
          ${escapeHtml(initials(tx.paid_by_name))}
        </span>
        <div class="tx-main">
          <div class="tx-title-line">
            <span class="tx-title">${escapeHtml(tx.title)}</span>
            <span class="cat-badge ${catClass}">
              ${isSettle ? "SETTLEMENT" : escapeHtml(tx.category)}
            </span>
          </div>
          <div class="tx-meta">
            ${escapeHtml(datePrefix)}Paid by <strong>${escapeHtml(tx.paid_by_name)}</strong>${escapeHtml(loggedBy)}${notesHtml}
          </div>
          <div class="tx-splits-line">Split: ${escapeHtml(splitText)}</div>
        </div>
        <div class="tx-amount">${formatMoney(tx.amount, currency)}</div>
        <div class="tx-actions">
          ${!isSettle && Number(tx.id) > 0
            ? `<button
                type="button"
                class="tx-edit-btn"
                data-tx-id="${tx.id}"
                title="Edit entry"
                aria-label="Edit entry"
              >
                <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20h9"></path><path d="M16.5 3.5a2.121 2.121 0 1 1 3 3L7 19l-4 1 1-4Z"></path></svg>
              </button>`
            : ""
          }
          ${state.isOwner
            ? `<button
                type="button"
                class="tx-delete-btn"
                data-tx-id="${tx.id}"
                title="Delete entry"
                aria-label="Delete entry"
              >
                <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path><path d="M10 11v6"></path><path d="M14 11v6"></path></svg>
              </button>`
            : ""
          }
        </div>
      </div>`;
  }

  function bindTransactionRowActions(container) {
    if (!container) return;
    container.querySelectorAll(".tx-edit-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        openEditTxModal(Number(btn.dataset.txId));
      });
    });

    container.querySelectorAll(".tx-delete-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const txId = Number(btn.dataset.txId);
        try {
          await runOptimisticMutation(
            (prevSnap, prevAllTxs) => {
              const nextTxs = prevAllTxs.filter((tx) => Number(tx.id) !== txId);
              return {
                nextAllTxs: nextTxs,
                nextSnap: rebuildLocalSnapshot(prevSnap, prevSnap.members || [], nextTxs, state.filters),
              };
            },
            () =>
              apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/transactions/${txId}`, {
                method: "DELETE",
                headers: { "X-Lite-Response": "1" },
              })
          );
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });
  }

  function renderRecentEntries(transactions, currency) {
    const container = $("recentEntriesList");
    if (!container) return;
    const sorted = (Array.isArray(transactions) ? transactions : [])
      .slice()
      .sort(
        (a, b) =>
          String(b.tx_date || "").localeCompare(String(a.tx_date || "")) ||
          (Number(b.id) || 0) - (Number(a.id) || 0)
      )
      .slice(0, 5);

    if (!sorted.length) {
      container.innerHTML = `<p class="muted-text">No entries logged yet. Broadcast an expense on the left to see it here.</p>`;
      return;
    }

    container.innerHTML = sorted
      .map((tx) => renderTransactionRowHtml(tx, currency, { showDate: true }))
      .join("");
    bindTransactionRowActions(container);
  }

  function renderDailyReport(dailyReport, currency) {
    const container = $("dailyReportContainer");
    if (!dailyReport.length) {
      container.innerHTML = `
        <div class="empty-state">
          <h3>No transactions recorded yet</h3>
          <p>Use <strong>Log Daily Spend</strong> on the left to drop your first flat expense. Everyone connected to this flat will see it live!</p>
        </div>`;
      return;
    }

    container.innerHTML = dailyReport
      .map((day) => {
        const heading = formatDateHeading(day.date);
        const memberPills = day.member_breakdown
          .map(
            (mb) => `
            <span class="day-member-pill" style="border-color:${escapeHtml(mb.color)}55">
              ${escapeHtml(mb.name)}: <strong>${formatMoney(mb.paid_amount, currency)}</strong>
            </span>`
          )
          .join("");

        const txRows = day.transactions
          .map((tx) => renderTransactionRowHtml(tx, currency))
          .join("");

        return `
          <article class="day-card">
            <header class="day-header">
              <div>
                <span class="day-date-title">${escapeHtml(heading.label)}</span>
                <span class="day-sub">${escapeHtml(heading.sub)} • ${day.tx_count} ${day.tx_count === 1 ? "entry" : "entries"}</span>
              </div>
              <div class="day-totals">
                ${memberPills}
                <span class="day-grand-total">Day Total: ${formatMoney(day.expense_total, currency)}</span>
              </div>
            </header>
            <div class="tx-list">${txRows}</div>
          </article>`;
      })
      .join("");

    bindTransactionRowActions(container);
  }

  // Event Listeners
  function bindEvents() {
    $("addLobbyMemberBtn").addEventListener("click", addLobbyMember);
    $("newLobbyMemberInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        addLobbyMember();
      }
    });

    $("roomNameInput").addEventListener("input", syncHeroFlatPreview);

    $("createRoomForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const submitBtn = e.target.querySelector("button[type='submit']");
      const origLabel = submitBtn ? submitBtn.textContent : "";
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "CREATING FLAT...";
      }
      const name = formatFlatTitle($("roomNameInput").value);
      const currency = $("currencySelect").value;
      const code = $("customCodeInput").value.trim().toUpperCase() || null;

      try {
        const snap = await apiRequest("/api/rooms", {
          method: "POST",
          body: JSON.stringify({
            name,
            currency,
            members: state.lobbyMembers,
            code,
            owner_name: state.lobbyMembers[0] || "",
            claim_owner: true,
            require_approval: true,
          }),
        });
        if (snap.owner_token) {
          localStorage.setItem(`squadroom_owner_${snap.room.code}`, snap.owner_token);
        }
        showToast(`${formatFlatTitle(snap.room.name)} (#${snap.room.code}) created!`, "success");
        await enterRoom(snap.room.code, snap);
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = origLabel;
        }
      }
    });

    if ($("ownerActionBtn")) {
      $("ownerActionBtn").addEventListener("click", async () => {
        if (!state.roomCode) return;
        if (state.isOwner) {
          if (!state.ownerToken) return;
          try {
            await navigator.clipboard.writeText(state.ownerToken);
            showToast("Owner Key copied! Keep it private.", "success");
          } catch {
            showToast(`Owner Key: ${state.ownerToken}`);
          }
          return;
        }
        const entered = window.prompt("Enter the Owner Key for this flat to unlock admin controls:");
        if (!entered || !entered.trim()) return;
        try {
          const res = await apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/verify-owner`, {
            method: "POST",
            headers: { "X-Owner-Token": entered.trim() },
          });
          if (res.is_owner) {
            state.ownerToken = entered.trim();
            state.isOwner = true;
            localStorage.setItem(`squadroom_owner_${state.roomCode}`, state.ownerToken);
            showToast("Owner access unlocked!", "success");
            await refreshRoomSnapshot();
          } else {
            showToast("Invalid Owner Key.", "error");
          }
        } catch (err) {
          showToast(err.message || "Could not verify Owner Key.", "error");
        }
      });
    }

    $("joinRoomForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const submitBtn = e.target.querySelector("button[type='submit']");
      const origLabel = submitBtn ? submitBtn.textContent : "";
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "JOINING...";
      }
      try {
        await enterRoom($("joinCodeInput").value);
      } finally {
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = origLabel;
        }
      }
    });

    if ($("joinRequestForm")) {
      $("joinRequestForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!gateRoomCode) return;
        const name = $("gatePlayerName").value.trim();
        if (!name) return;
        try {
          const res = await apiRequest(
            `/api/rooms/${encodeURIComponent(gateRoomCode)}/join-requests`,
            {
              method: "POST",
              body: JSON.stringify({ device_id: getDeviceId(), name }),
            }
          );
          localStorage.setItem(`squadroom_player_${gateRoomCode}`, name);
          if (res.access_status === "approved") {
            await enterRoom(gateRoomCode);
          } else {
            showApprovalGate(gateRoomCode, $("gateRoomName").textContent, "pending");
            showToast("Approval request sent to the Flat Admin!", "success");
          }
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    }

    if ($("gateBackBtn")) {
      $("gateBackBtn").addEventListener("click", leaveRoom);
    }

    if ($("gateAdminUnlockBtn")) {
      $("gateAdminUnlockBtn").addEventListener("click", async () => {
        if (!gateRoomCode) return;
        const entered = window.prompt("Enter the Owner Key for this flat:");
        if (!entered || !entered.trim()) return;
        try {
          const res = await apiRequest(
            `/api/rooms/${encodeURIComponent(gateRoomCode)}/verify-owner`,
            {
              method: "POST",
              headers: { "X-Owner-Token": entered.trim() },
            }
          );
          if (res.is_owner) {
            localStorage.setItem(`squadroom_owner_${gateRoomCode}`, entered.trim());
            await enterRoom(gateRoomCode);
          } else {
            showToast("Invalid Owner Key.", "error");
          }
        } catch (err) {
          showToast(err.message || "Could not verify Owner Key.", "error");
        }
      });
    }

    $("refreshRoomsBtn").addEventListener("click", () => {
      renderRecentRooms();
    });

    $("leaveRoomBtn").addEventListener("click", leaveRoom);

    $("copyCodeBtn").addEventListener("click", async () => {
      if (!state.roomCode) return;
      try {
        await navigator.clipboard.writeText(state.roomCode);
        showToast(`Copied Flat Code: ${state.roomCode}`, "success");
      } catch {
        showToast(`Flat Code: ${state.roomCode}`);
      }
    });

    $("copyLinkBtn").addEventListener("click", async () => {
      if (!state.roomCode) return;
      const link = `${window.location.origin}/?room=${state.roomCode}`;
      try {
        await navigator.clipboard.writeText(link);
        showToast("Shareable flat link copied!", "success");
      } catch {
        showToast(link);
      }
    });

    $("exportCsvBtn").addEventListener("click", async () => {
      closeRoomMenu();
      if (!state.roomCode) return;
      const code = state.roomCode;
      const url = `/api/rooms/${encodeURIComponent(code)}/export.csv${buildFilterQuery()}`;
      const headers = { "X-Device-Id": getDeviceId() };
      if (state.ownerToken) headers["X-Owner-Token"] = state.ownerToken;
      try {
        const res = await fetch(url, { headers });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          if (res.status === 403 && data.access_status) {
            handleRoomAccessRevoked({ status: res.status, data });
          }
          throw new Error(data.detail || `Export failed (${res.status})`);
        }
        const blob = await res.blob();
        const blobUrl = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = blobUrl;
        link.download = `room_${code}_daily_report.csv`;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
      } catch (err) {
        showToast(err.message || "Could not export CSV.", "error");
      }
    });

    if ($("roomMenuBtn") && $("roomMenuDropdown")) {
      $("roomMenuBtn").addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        const dropdown = $("roomMenuDropdown");
        const willOpen = dropdown.classList.contains("hidden");
        dropdown.classList.toggle("hidden", !willOpen);
        $("roomMenuBtn").setAttribute("aria-expanded", String(willOpen));
      });

      document.addEventListener("click", (e) => {
        const wrap = $("roomMenuWrap");
        if (wrap && !wrap.contains(e.target)) {
          closeRoomMenu();
        }
      });

      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") closeRoomMenu();
      });
    }

    document.querySelectorAll("#roomMenuDropdown [data-room-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        setRoomTab(btn.dataset.roomView || "entry");
      });
    });

    document.querySelectorAll(".back-to-entry-btn").forEach((btn) => {
      btn.addEventListener("click", () => setRoomTab("entry"));
    });

    if ($("viewAllReportBtn")) {
      $("viewAllReportBtn").addEventListener("click", () => setRoomTab("report"));
    }

    if ($("ownerActionBtn")) {
      $("ownerActionBtn").addEventListener("click", closeRoomMenu);
    }

    if ($("budgetForm")) {
      const saveBudgetAmount = async (monthlyBudget) => {
        if (!state.roomCode) return;
        const cents = Math.round(monthlyBudget * 100);
        markLocalEvent(`budget_updated:${cents}`);
        try {
          const res = await apiRequest(
            `/api/rooms/${encodeURIComponent(state.roomCode)}/budget`,
            {
              method: "PUT",
              body: JSON.stringify({ monthly_budget: monthlyBudget }),
            }
          );
          if (res.snapshot) {
            applyServerSnapshotWithFilters(res.snapshot);
          }
          showToast(
            monthlyBudget > 0 ? "Monthly budget updated!" : "Monthly budget cleared.",
            "success"
          );
        } catch (err) {
          if (!handleRoomAccessRevoked(err)) showToast(err.message, "error");
        }
      };

      $("budgetForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        const val = parseFloat($("budgetAmountInput")?.value || "0");
        if (Number.isNaN(val) || val < 0) {
          showToast("Enter a valid non-negative budget.", "error");
          return;
        }
        await saveBudgetAmount(val);
      });

      if ($("clearBudgetBtn")) {
        $("clearBudgetBtn").addEventListener("click", async () => {
          await saveBudgetAmount(0);
        });
      }
    }

    if ($("settleConfirmInput") && $("confirmSettleBtn")) {
      $("settleConfirmInput").addEventListener("input", () => {
        const ok = $("settleConfirmInput").value.trim().toLowerCase() === "settle up";
        $("confirmSettleBtn").disabled = !ok;
      });
    }
    if ($("closeSettleModalBtn")) {
      $("closeSettleModalBtn").addEventListener("click", closeSettleConfirmModal);
    }
    if ($("cancelSettleBtn")) {
      $("cancelSettleBtn").addEventListener("click", closeSettleConfirmModal);
    }
    if ($("settleConfirmForm")) {
      $("settleConfirmForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        const typed = ($("settleConfirmInput")?.value || "").trim().toLowerCase();
        if (typed !== "settle up") {
          showToast('Type "settle up" to confirm settlement.', "error");
          $("settleConfirmInput")?.focus();
          return;
        }
        const pending = state.pendingSettle;
        closeSettleConfirmModal();
        if (!pending) return;

        if (pending.kind === "personal") {
          try {
            const res = await apiRequest(
              `/api/rooms/${encodeURIComponent(state.roomCode)}/personal-entries`,
              {
                method: "POST",
                body: JSON.stringify({
                  friend_name: pending.friendName,
                  direction: pending.direction,
                  title: "Settle up",
                  amount: pending.amount,
                  entry_date: todayIso(),
                }),
              }
            );
            if (res.personal) {
              state.personalData = res.personal;
              renderPersonalEntries(res.personal);
            }
            showToast(`Personal balance settled with ${pending.friendName}!`, "success");
          } catch (err) {
            if (!handleRoomAccessRevoked(err)) showToast(err.message, "error");
          }
          return;
        }

        await executeFlatSettlement(pending);
      });
    }

    if ($("personalEntryForm")) {
      $("personalEntryForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!state.roomCode) return;
        const friend_name = ($("personalFriendInput")?.value || "").trim();
        const direction = $("personalDirectionSelect")?.value || "gave";
        const amount = parseFloat($("personalAmountInput")?.value || "0");
        const entry_date = $("personalDateInput")?.value || todayIso();
        const title = ($("personalTitleInput")?.value || "").trim() || "Personal payment";
        if (!friend_name || !amount || amount <= 0) {
          showToast("Enter friend name and valid amount.", "error");
          return;
        }
        try {
          const res = await apiRequest(
            `/api/rooms/${encodeURIComponent(state.roomCode)}/personal-entries`,
            {
              method: "POST",
              body: JSON.stringify({
                friend_name,
                direction,
                amount,
                entry_date,
                title,
              }),
            }
          );
          if ($("personalAmountInput")) $("personalAmountInput").value = "";
          if ($("personalTitleInput")) $("personalTitleInput").value = "";
          if (res.personal) {
            state.personalData = res.personal;
            renderPersonalEntries(res.personal);
          }
          showToast(`Saved personal entry with ${friend_name}!`, "success");
        } catch (err) {
          if (!handleRoomAccessRevoked(err)) showToast(err.message, "error");
        }
      });
    }

    $("addMemberForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("addMemberInput");
      const name = input.value.trim();
      if (!name) return;
      const tempMemberId = -Date.now();
      input.value = "";
      markLocalEvent(`member_added:${name.toLowerCase()}`);
      try {
        await runOptimisticMutation(
          (prevSnap, prevAllTxs) => {
            const members = prevSnap.members || [];
            if (members.some((m) => m.name.toLowerCase() === name.toLowerCase())) {
              throw new Error(`'${name}' is already in this room.`);
            }
            const nextMembers = [
              ...members,
              {
                id: tempMemberId,
                room_code: state.roomCode,
                name,
                color: COLORS[members.length % COLORS.length],
              },
            ];
            return {
              nextAllTxs: prevAllTxs,
              nextSnap: rebuildLocalSnapshot(prevSnap, nextMembers, prevAllTxs, state.filters),
            };
          },
          () =>
            apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/members`, {
              method: "POST",
              headers: { "X-Lite-Response": "1" },
              body: JSON.stringify({ name }),
            }),
          `${name} joined the squad!`,
          (res, curSnap, curAllTxs) => {
            if (!res.member) return null;
            const nextMembers = (curSnap.members || []).map((m) =>
              m.id === tempMemberId ? res.member : m
            );
            return {
              nextAllTxs: curAllTxs,
              nextSnap: rebuildLocalSnapshot(curSnap, nextMembers, curAllTxs, state.filters),
            };
          }
        );
      } catch (err) {
        input.value = name;
        showToast(err.message, "error");
      }
    });

    document.querySelectorAll(".preset-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        document.querySelectorAll(".preset-chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        if ($("txTitle")) $("txTitle").value = chip.dataset.title || "";
        state.selectedCategory = chip.dataset.cat || "General";
        $("txAmount").focus();
      });
    });

    if ($("roomNotepadInput") && $("roomNotepadForm")) {
      $("roomNotepadInput").addEventListener("input", () => {
        const val = $("roomNotepadInput").value;
        const serverVal = state.snapshot?.room?.notepad || "";
        state.notepadDirty = val !== serverVal;
        updateNotepadMeta(state.snapshot?.room, val);
      });

      $("roomNotepadInput").addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
          e.preventDefault();
          $("roomNotepadForm").requestSubmit();
        }
      });

      $("roomNotepadForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!state.roomCode || state.notepadSaving) return;
        const input = $("roomNotepadInput");
        const saveBtn = $("saveNotepadBtn");
        const statusEl = $("notepadStatus");
        const notepad = input.value;
        state.notepadSaving = true;
        if (saveBtn) saveBtn.disabled = true;
        if (statusEl) {
          statusEl.textContent = "Saving...";
          statusEl.classList.remove("is-dirty");
        }
        try {
          const res = await apiRequest(
            `/api/rooms/${encodeURIComponent(state.roomCode)}/notepad`,
            {
              method: "PUT",
              body: JSON.stringify({
                notepad,
                updated_by: state.activePlayer || "",
              }),
            }
          );
          if (res.notepad?.notepad_updated_at) {
            markLocalEvent(`notepad_updated:${res.notepad.notepad_updated_at}`);
          }
          state.notepadDirty = false;
          if (res.snapshot) {
            applyServerSnapshotWithFilters(res.snapshot);
          } else if (state.snapshot?.room && res.notepad) {
            state.snapshot.room.notepad = res.notepad.notepad;
            state.snapshot.room.notepad_updated_by = res.notepad.notepad_updated_by;
            state.snapshot.room.notepad_updated_at = res.notepad.notepad_updated_at;
            saveCachedSnapshot(state.roomCode, state.snapshot);
            updateNotepadMeta(state.snapshot.room, input.value);
          }
          showToast("Room notepad saved!", "success");
        } catch (err) {
          if (!handleRoomAccessRevoked(err)) {
            showToast(err.message || "Could not save room notepad.", "error");
          }
        } finally {
          state.notepadSaving = false;
          if (saveBtn) saveBtn.disabled = false;
          updateNotepadMeta(state.snapshot?.room, input.value);
        }
      });
    }

    if ($("txAmount")) {
      $("txAmount").addEventListener("input", updateSplitPreview);
    }

    if ($("splitSelectAllBtn")) {
      $("splitSelectAllBtn").addEventListener("click", () => {
        state.splitMemberIds = null;
        renderSplitControls(state.snapshot?.members || [], state.snapshot?.room?.currency || "₹");
      });
    }

    if ($("editSplitSelectAllBtn")) {
      $("editSplitSelectAllBtn").addEventListener("click", () => {
        state.editSplitMemberIds = null;
        renderEditSplitControls();
      });
    }

    if ($("editTxAmount")) {
      $("editTxAmount").addEventListener("input", renderEditSplitControls);
    }

    if ($("closeEditTxBtn")) $("closeEditTxBtn").addEventListener("click", closeEditTxModal);
    if ($("cancelEditTxBtn")) $("cancelEditTxBtn").addEventListener("click", closeEditTxModal);

    if ($("editTxForm")) {
      $("editTxForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!state.roomCode || !state.editingTxId) return;
        const txId = state.editingTxId;
        const amount = parseFloat($("editTxAmount")?.value || "0");
        const title = ($("editTxTitle")?.value || "").trim() || "Flat Expense";
        const tx_date = $("editTxDate")?.value || todayIso();
        const paid_by_member_id = Number($("editTxPaidBy")?.value);
        const category = $("editTxCategory")?.value || "General";

        if (!amount || amount <= 0) {
          showToast("Enter a valid amount greater than 0.", "error");
          return;
        }

        const members = state.snapshot?.members || [];
        const payer = members.find((m) => Number(m.id) === paid_by_member_id);
        const amountCents = toCents(amount);
        const selectedIds = getSelectedSplitMemberIds(members, state.editSplitMemberIds);
        const splitCents = splitAmountEquallyCents(amountCents, selectedIds);
        const memberLookup = new Map(members.map((m) => [Number(m.id), m]));

        const payload = {
          paid_by_member_id,
          title,
          amount,
          tx_date,
          category,
          notes: "",
          split_member_ids: selectedIds,
        };

        closeEditTxModal();
        markLocalEvent(`tx_updated:${txId}:${amountCents}:${title}`);
        try {
          await runOptimisticMutation(
            (prevSnap, prevAllTxs) => {
              const nextTxs = prevAllTxs.map((t) => {
                if (Number(t.id) !== txId) return t;
                return {
                  ...t,
                  paid_by_member_id,
                  paid_by_name: payer?.name || t.paid_by_name,
                  paid_by_color: payer?.color || t.paid_by_color,
                  title,
                  category,
                  amount_cents: amountCents,
                  amount: amountCents / 100,
                  tx_date,
                  splits: splitCents.map((sp) => {
                    const m = memberLookup.get(sp.member_id);
                    return {
                      member_id: sp.member_id,
                      member_name: m?.name || "",
                      member_color: m?.color || "#f5a623",
                      share_cents: sp.share_cents,
                      share_amount: sp.share_cents / 100,
                    };
                  }),
                };
              });
              return {
                nextAllTxs: nextTxs,
                nextSnap: rebuildLocalSnapshot(prevSnap, prevSnap.members || [], nextTxs, state.filters),
              };
            },
            () =>
              apiRequest(
                `/api/rooms/${encodeURIComponent(state.roomCode)}/transactions/${txId}`,
                {
                  method: "PUT",
                  headers: { "X-Lite-Response": "1" },
                  body: JSON.stringify(payload),
                }
              ),
            `Updated ${title}`,
            (res, curSnap, curAllTxs) => {
              if (!res.transaction) return null;
              const nextTxs = curAllTxs.map((t) => (Number(t.id) === txId ? res.transaction : t));
              return {
                nextAllTxs: nextTxs,
                nextSnap: rebuildLocalSnapshot(curSnap, curSnap.members || [], nextTxs, state.filters),
              };
            }
          );
        } catch (err) {
          if (!handleRoomAccessRevoked(err)) showToast(err.message, "error");
        }
      });
    }

    $("txForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const amount = parseFloat($("txAmount").value);
      const title = ($("txTitle")?.value || "").trim() || "Flat Expense";
      const tx_date = $("txDate").value || todayIso();
      const paid_by_member_id = Number($("txPaidBy").value);
      const category = state.selectedCategory || "General";

      if (!amount || amount <= 0) {
        showToast("Enter a valid amount greater than 0.", "error");
        return;
      }

      const members = state.snapshot?.members || [];
      const payer = members.find((m) => Number(m.id) === paid_by_member_id);
      const amountCents = toCents(amount);
      const selectedIds = getSelectedSplitMemberIds(members);
      const splitCents = splitAmountEquallyCents(amountCents, selectedIds);

      const payload = {
        paid_by_member_id,
        title,
        amount,
        tx_date,
        category,
        tx_type: "expense",
        notes: "",
        created_by_name: state.activePlayer,
        split_member_ids: selectedIds,
      };

      const memberLookup = new Map(members.map((m) => [Number(m.id), m]));
      const tempTxId = -Date.now();
      const optimisticTx = {
        id: tempTxId,
        room_code: state.roomCode,
        paid_by_member_id,
        paid_by_name: payer?.name || "Member",
        paid_by_color: payer?.color || "#f5a623",
        title,
        category,
        amount_cents: amountCents,
        amount: amountCents / 100,
        tx_date,
        tx_type: "expense",
        notes: "",
        created_by_name: state.activePlayer,
        splits: splitCents.map((sp) => {
          const m = memberLookup.get(sp.member_id);
          return {
            member_id: sp.member_id,
            member_name: m?.name || "",
            member_color: m?.color || "#f5a623",
            share_cents: sp.share_cents,
            share_amount: sp.share_cents / 100,
          };
        }),
      };

      $("txAmount").value = "";
      if ($("txTitle")) $("txTitle").value = "";
      state.selectedCategory = "General";
      state.splitMemberIds = null;
      renderSplitControls(members, state.snapshot?.room?.currency || "₹");
      document.querySelectorAll(".preset-chip").forEach((c) => c.classList.remove("active"));

      const currency = state.snapshot?.room?.currency || "₹";
      markLocalEvent(`tx_added:${title}:${amountCents}:${tx_date}`);
      try {
        await runOptimisticMutation(
          (prevSnap, prevAllTxs) => {
            const nextTxs = [optimisticTx, ...prevAllTxs];
            return {
              nextAllTxs: nextTxs,
              nextSnap: rebuildLocalSnapshot(prevSnap, prevSnap.members || [], nextTxs, state.filters),
            };
          },
          () =>
            apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/transactions`, {
              method: "POST",
              headers: { "X-Lite-Response": "1" },
              body: JSON.stringify(payload),
            }),
          `${optimisticTx.paid_by_name} added ${formatMoney(optimisticTx.amount, currency)} • ${title}`,
          (res, curSnap, curAllTxs) => {
            if (!res.transaction) return null;
            const nextTxs = curAllTxs.map((t) => (t.id === tempTxId ? res.transaction : t));
            return {
              nextAllTxs: nextTxs,
              nextSnap: rebuildLocalSnapshot(curSnap, curSnap.members || [], nextTxs, state.filters),
            };
          }
        );
      } catch (err) {
        $("txAmount").value = String(amount);
        if ($("txTitle")) $("txTitle").value = title;
        showToast(err.message, "error");
      }
    });

    if ($("filterMonth")) {
      $("filterMonth").addEventListener("change", async () => {
        state.filters.month = $("filterMonth").value;
        if (applyLocalFiltersNow()) return;
        try {
          await refreshRoomSnapshot();
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    }

    $("applyFiltersBtn").addEventListener("click", async () => {
      state.filters = {
        month: $("filterMonth")?.value || "",
        date_from: $("filterFrom").value,
        date_to: $("filterTo").value,
        member_id: $("filterMember").value,
        category: $("filterCategory").value,
      };
      if (applyLocalFiltersNow()) return;
      try {
        await refreshRoomSnapshot();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("resetFiltersBtn").addEventListener("click", async () => {
      state.filters = { month: "", date_from: "", date_to: "", member_id: "", category: "" };
      if ($("filterMonth")) $("filterMonth").value = "";
      $("filterFrom").value = "";
      $("filterTo").value = "";
      $("filterMember").value = "";
      $("filterCategory").value = "";
      if (applyLocalFiltersNow()) return;
      try {
        await refreshRoomSnapshot();
      } catch (err) {
        showToast(err.message, "error");
      }
    });
  }

  // Boot
  syncHeroFlatPreview();
  renderLobbyMembers();
  bindEvents();

  const urlParams = new URLSearchParams(window.location.search);
  const roomFromUrl = urlParams.get("room");
  const lastSavedRoom = localStorage.getItem("squadroom_last_room");
  if (roomFromUrl) {
    enterRoom(roomFromUrl);
  } else if (lastSavedRoom) {
    enterRoom(lastSavedRoom);
  } else {
    renderRecentRooms();
  }
})();
