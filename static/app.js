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
    activePlayer: "",
    splitMode: "equal", // "equal" | "custom"
    selectedSplitIds: new Set(),
    ws: null,
    wsReconnectTimer: null,
    wsFailures: 0,
    pollTimer: null,
    filters: {
      date_from: "",
      date_to: "",
      member_id: "",
      category: "",
    },
    activityLog: [],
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
    }, 3600);
  }

  function pushActivity(text) {
    const now = new Date();
    const timeStr = now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    state.activityLog.unshift({ text, timeStr });
    if (state.activityLog.length > 25) state.activityLog.length = 25;
    renderActivityFeed();
  }

  function renderActivityFeed() {
    const feed = $("activityFeed");
    if (!state.activityLog.length) {
      feed.innerHTML = `<li class="muted-text">Waiting for live events...</li>`;
      return;
    }
    feed.innerHTML = state.activityLog
      .map(
        (item) =>
          `<li class="activity-item"><span>${escapeHtml(item.text)}</span><span class="activity-time">${escapeHtml(item.timeStr)}</span></li>`
      )
      .join("");
  }

  // Recent rooms persistence
  function getRecentRooms() {
    try {
      return JSON.parse(localStorage.getItem("squadroom_recent") || "[]");
    } catch {
      return [];
    }
  }

  function saveRecentRoom(room) {
    const list = getRecentRooms().filter((r) => r.code !== room.code);
    list.unshift({ code: room.code, name: room.name, currency: room.currency });
    localStorage.setItem("squadroom_recent", JSON.stringify(list.slice(0, 6)));
    renderRecentRooms();
  }

  async function renderRecentRooms() {
    const container = $("recentRoomsList");
    try {
      const data = await apiRequest("/api/rooms");
      const list = data.rooms || [];
      if (!list.length) {
        container.innerHTML = `<p class="muted-text">No flats stored in database yet.</p>`;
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

  // API helper
  async function apiRequest(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `Request failed (${res.status})`);
    }
    return data;
  }

  function hasActiveFilters() {
    return Boolean(
      state.filters.date_from ||
      state.filters.date_to ||
      state.filters.member_id ||
      state.filters.category
    );
  }

  function buildFilterQuery() {
    const params = new URLSearchParams();
    if (state.filters.date_from) params.set("date_from", state.filters.date_from);
    if (state.filters.date_to) params.set("date_to", state.filters.date_to);
    if (state.filters.member_id) params.set("member_id", state.filters.member_id);
    if (state.filters.category) params.set("category", state.filters.category);
    const qs = params.toString();
    return qs ? `?${qs}` : "";
  }

  async function refreshRoomSnapshot() {
    if (!state.roomCode) return;
    const snap = await apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}${buildFilterQuery()}`);
    applySnapshot(snap);
  }

  // Enter / Leave Room
  async function enterRoom(rawCode) {
    const code = String(rawCode || "").trim().toUpperCase();
    if (!code) return;

    try {
      const snap = await apiRequest(`/api/rooms/${encodeURIComponent(code)}`);
      state.roomCode = snap.room.code;
      state.activityLog = [];
      state.filters = { date_from: "", date_to: "", member_id: "", category: "" };
      $("filterFrom").value = "";
      $("filterTo").value = "";
      $("filterMember").value = "";
      $("filterCategory").value = "";

      // Restore saved player identity for this room if present
      const savedIdentity = localStorage.getItem(`squadroom_player_${state.roomCode}`) || "";
      const memberNames = snap.members.map((m) => m.name);
      if (savedIdentity && memberNames.includes(savedIdentity)) {
        state.activePlayer = savedIdentity;
      } else {
        state.activePlayer = memberNames[0] || "";
      }

      // Default all members selected for equal split
      state.selectedSplitIds = new Set(snap.members.map((m) => m.id));

      saveRecentRoom(snap.room);
      const url = new URL(window.location.href);
      url.searchParams.set("room", state.roomCode);
      window.history.replaceState({}, "", url.toString());

      $("lobbyView").classList.add("hidden");
      $("roomView").classList.remove("hidden");
      $("txDate").value = todayIso();
      $("todayLabel").textContent = `Today: ${todayIso()}`;

      applySnapshot(snap);
      connectWebSocket();
      pushActivity(`Entered ${formatFlatTitle(snap.room.name)} (#${state.roomCode})`);
    } catch (err) {
      showToast(err.message || "Could not join flat.", "error");
    }
  }

  function leaveRoom() {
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
    const url = new URL(window.location.href);
    url.searchParams.delete("room");
    window.history.replaceState({}, "", url.toString());

    $("roomView").classList.add("hidden");
    $("lobbyView").classList.remove("hidden");
    document.title = "SQUADFLAT // Live Daily Flat Expense Tracker";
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
      if (!state.roomCode) return;
      try {
        await refreshRoomSnapshot();
      } catch {
        // Ignore transient poll error
      }
    }, 3000);
  }

  async function syncAfterMutation(res, event, payload) {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      return;
    }
    if (res && res.snapshot) {
      if (hasActiveFilters()) {
        await refreshRoomSnapshot();
      } else {
        applySnapshot(res.snapshot);
      }
    }
    handleLiveEvent(event, payload);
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
    const wsUrl = `${proto}//${window.location.host}/ws/rooms/${encodeURIComponent(state.roomCode)}?player=${playerParam}`;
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
        // Ensure newly added members auto-join equal split defaults
        const prevIds = new Set((state.snapshot?.members || []).map((m) => m.id));
        for (const m of msg.snapshot.members) {
          if (!prevIds.has(m.id)) {
            state.selectedSplitIds.add(m.id);
          }
        }

        if (hasActiveFilters()) {
          await refreshRoomSnapshot();
        } else {
          applySnapshot(msg.snapshot);
        }
      }

      handleLiveEvent(msg.event, msg.payload || {});
    };

    ws.onclose = () => {
      state.wsFailures += 1;
      if (!state.roomCode) return;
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

  function handleLiveEvent(event, payload) {
    const currency = state.snapshot?.room?.currency || "₹";
    if (event === "tx_added" && payload.transaction) {
      const tx = payload.transaction;
      const msg = `${tx.paid_by_name} added ${formatMoney(tx.amount, currency)} • ${tx.title}`;
      pushActivity(msg);
      showToast(msg, "success");
    } else if (event === "tx_deleted" && payload.transaction) {
      const tx = payload.transaction;
      const msg = `Removed "${tx.title}" (${formatMoney(tx.amount, currency)})`;
      pushActivity(msg);
    } else if (event === "member_added" && payload.member) {
      const msg = `${payload.member.name} joined the squad!`;
      pushActivity(msg);
      showToast(msg, "info");
    } else if (event === "member_removed" && payload.member) {
      pushActivity(`${payload.member.name} left the squad.`);
    } else if (event === "presence_changed" && payload.player) {
      if (payload.status === "joined") {
        pushActivity(`${payload.player} is now online in the room.`);
      } else if (payload.status === "left") {
        pushActivity(`${payload.player} went offline.`);
      }
    }
  }

  // Render full snapshot
  function applySnapshot(snap) {
    state.snapshot = snap;
    const { room, members, online_members, summary, balances, settlements, daily_report } = snap;
    const currency = room.currency || "₹";

    const displayTitle = formatFlatTitle(room.name);
    $("hudRoomName").textContent = displayTitle;
    $("hudRoomCode").textContent = room.code;
    document.title = `${displayTitle} // Live Daily Flat Expense Tracker`;
    document.querySelectorAll(".curr-sym").forEach((el) => {
      el.textContent = currency;
    });

    // Active identity dropdown
    const idSelect = $("activePlayerSelect");
    const prevPlayer = state.activePlayer;
    if (!members.some((m) => m.name === prevPlayer)) {
      state.activePlayer = members[0]?.name || "";
    }
    idSelect.innerHTML = members
      .map((m) => `<option value="${escapeHtml(m.name)}">${escapeHtml(m.name)}</option>`)
      .join("");
    idSelect.value = state.activePlayer;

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

    // Split Controls
    renderSplitControls(members, currency);

    // Settlements
    renderSettlements(settlements, currency);

    // KPIs
    $("kpiTotalSpend").textContent = formatMoney(summary.total_expense, currency);
    $("kpiActiveDays").textContent = String(daily_report.length);
    $("kpiEntryCount").textContent = String(summary.filtered_count);

    const myBal = balances.find((b) => b.name === state.activePlayer);
    const kpiMyNet = $("kpiMyNet");
    if (myBal) {
      kpiMyNet.textContent = formatMoney(myBal.net_amount, currency);
      kpiMyNet.className = `kpi-value ${
        myBal.net_cents > 0 ? "net-pos" : myBal.net_cents < 0 ? "net-neg" : "net-zero"
      }`;
    } else {
      kpiMyNet.textContent = formatMoney(0, currency);
      kpiMyNet.className = "kpi-value";
    }

    // Daily Report
    renderDailyReport(daily_report, currency);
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
                <button type="button" class="remove-member-btn" data-member-id="${b.member_id}" title="Remove member">&times;</button>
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
        const memberId = btn.dataset.memberId;
        try {
          const res = await apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/members/${memberId}`, {
            method: "DELETE",
          });
          await syncAfterMutation(res, "member_removed", { member: res.removed });
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });
  }

  function renderSplitControls(members, currency) {
    // Prune deleted member IDs
    const validIds = new Set(members.map((m) => m.id));
    for (const id of Array.from(state.selectedSplitIds)) {
      if (!validIds.has(id)) state.selectedSplitIds.delete(id);
    }
    if (state.selectedSplitIds.size === 0 && members.length) {
      members.forEach((m) => state.selectedSplitIds.add(m.id));
    }

    const eqContainer = $("equalSplitCheckboxes");
    eqContainer.innerHTML = members
      .map((m) => {
        const checked = state.selectedSplitIds.has(m.id);
        return `
          <label class="split-toggle ${checked ? "selected" : ""}">
            <input type="checkbox" data-split-id="${m.id}" ${checked ? "checked" : ""} />
            <span>${escapeHtml(m.name)}</span>
          </label>`;
      })
      .join("");

    eqContainer.querySelectorAll("input[type='checkbox']").forEach((cb) => {
      cb.addEventListener("change", () => {
        const mid = Number(cb.dataset.splitId);
        if (cb.checked) state.selectedSplitIds.add(mid);
        else state.selectedSplitIds.delete(mid);
        cb.closest(".split-toggle").classList.toggle("selected", cb.checked);
        updateSplitPreviews();
      });
    });

    // Custom split inputs
    const customContainer = $("customSplitInputs");
    const prevValues = {};
    customContainer.querySelectorAll("input[data-custom-id]").forEach((inp) => {
      prevValues[inp.dataset.customId] = inp.value;
    });

    customContainer.innerHTML = members
      .map(
        (m) => `
        <div class="custom-split-row">
          <span>${escapeHtml(m.name)}</span>
          <input
            type="number"
            step="0.01"
            min="0"
            placeholder="0.00"
            data-custom-id="${m.id}"
            value="${escapeHtml(prevValues[String(m.id)] || "")}"
          />
        </div>`
      )
      .join("");

    customContainer.querySelectorAll("input[data-custom-id]").forEach((inp) => {
      inp.addEventListener("input", updateSplitPreviews);
    });

    updateSplitPreviews();
  }

  function updateSplitPreviews() {
    const currency = state.snapshot?.room?.currency || "₹";
    const total = parseFloat($("txAmount").value) || 0;

    // Equal preview
    const count = state.selectedSplitIds.size;
    const perPerson = count > 0 ? total / count : 0;
    $("perPersonPreview").textContent = `${formatMoney(perPerson, currency)} / person (${count})`;

    // Custom remaining
    let customSum = 0;
    $("customSplitInputs")
      .querySelectorAll("input[data-custom-id]")
      .forEach((inp) => {
        customSum += parseFloat(inp.value) || 0;
      });
    const remaining = Math.round((total - customSum) * 100) / 100;
    const remEl = $("customSplitRemaining");
    remEl.textContent = `Remaining: ${formatMoney(remaining, currency)}`;
    remEl.className = `split-remaining ${Math.abs(remaining) < 0.01 ? "net-pos" : "net-neg"}`;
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
          <button
            type="button"
            class="btn btn-emerald btn-sm settle-btn"
            data-from="${s.from_member_id}"
            data-to="${s.to_member_id}"
            data-from-name="${escapeHtml(s.from_name)}"
            data-to-name="${escapeHtml(s.to_name)}"
            data-amount="${s.amount}"
          >
            Settle Up
          </button>
        </div>`
      )
      .join("");

    container.querySelectorAll(".settle-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const fromId = Number(btn.dataset.from);
        const toId = Number(btn.dataset.to);
        const amt = Number(btn.dataset.amount);
        const title = `Settlement: ${btn.dataset.fromName} → ${btn.dataset.toName}`;
        try {
          const res = await apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/transactions`, {
            method: "POST",
            body: JSON.stringify({
              paid_by_member_id: fromId,
              title,
              amount: amt,
              tx_date: todayIso(),
              category: "Settlement",
              tx_type: "settlement",
              created_by_name: state.activePlayer,
              split_member_ids: [toId],
            }),
          });
          await syncAfterMutation(res, "tx_added", { transaction: res.transaction });
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });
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
          .map((tx) => {
            const isSettle = tx.tx_type === "settlement";
            const catClass = isSettle
              ? "settle-badge"
              : `cat-${String(tx.category || "general").toLowerCase().replace(/[^a-z0-9]/g, "")}`;
            const splitText = (tx.splits || [])
              .map((sp) => `${sp.member_name}: ${formatMoney(sp.share_amount, currency)}`)
              .join(" • ");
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
                    Paid by <strong>${escapeHtml(tx.paid_by_name)}</strong>${escapeHtml(loggedBy)}${notesHtml}
                  </div>
                  <div class="tx-splits-line">Split: ${escapeHtml(splitText)}</div>
                </div>
                <div class="tx-amount">${formatMoney(tx.amount, currency)}</div>
                <button
                  type="button"
                  class="tx-delete-btn"
                  data-tx-id="${tx.id}"
                  title="Delete entry"
                  aria-label="Delete entry"
                >
                  <svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path><path d="M10 11v6"></path><path d="M14 11v6"></path></svg>
                </button>
              </div>`;
          })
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

    container.querySelectorAll(".tx-delete-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const txId = btn.dataset.txId;
        try {
          const res = await apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/transactions/${txId}`, {
            method: "DELETE",
          });
          await syncAfterMutation(res, "tx_deleted", { transaction: res.deleted });
        } catch (err) {
          showToast(err.message, "error");
        }
      });
    });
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
          }),
        });
        showToast(`${formatFlatTitle(snap.room.name)} (#${snap.room.code}) created!`, "success");
        await enterRoom(snap.room.code);
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("joinRoomForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      await enterRoom($("joinCodeInput").value);
    });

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

    $("exportCsvBtn").addEventListener("click", () => {
      if (!state.roomCode) return;
      window.location.href = `/api/rooms/${encodeURIComponent(state.roomCode)}/export.csv${buildFilterQuery()}`;
    });

    $("activePlayerSelect").addEventListener("change", (e) => {
      state.activePlayer = e.target.value;
      localStorage.setItem(`squadroom_player_${state.roomCode}`, state.activePlayer);
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: "set_player", player: state.activePlayer }));
      }
      if (state.snapshot) {
        applySnapshot(state.snapshot);
      }
    });

    $("addMemberForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("addMemberInput");
      const name = input.value.trim();
      if (!name) return;
      try {
        const res = await apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/members`, {
          method: "POST",
          body: JSON.stringify({ name }),
        });
        input.value = "";
        await syncAfterMutation(res, "member_added", { member: res.member });
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    document.querySelectorAll(".preset-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        document.querySelectorAll(".preset-chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        $("txTitle").value = chip.dataset.title || "";
        $("txCategory").value = chip.dataset.cat || "General";
        $("txAmount").focus();
      });
    });

    $("txAmount").addEventListener("input", updateSplitPreviews);

    $("splitEqualBtn").addEventListener("click", () => {
      state.splitMode = "equal";
      $("splitEqualBtn").classList.add("active");
      $("splitCustomBtn").classList.remove("active");
      $("equalSplitPanel").classList.remove("hidden");
      $("customSplitPanel").classList.add("hidden");
    });

    $("splitCustomBtn").addEventListener("click", () => {
      state.splitMode = "custom";
      $("splitCustomBtn").classList.add("active");
      $("splitEqualBtn").classList.remove("active");
      $("customSplitPanel").classList.remove("hidden");
      $("equalSplitPanel").classList.add("hidden");
      updateSplitPreviews();
    });

    $("selectAllSplitBtn").addEventListener("click", () => {
      const members = state.snapshot?.members || [];
      members.forEach((m) => state.selectedSplitIds.add(m.id));
      renderSplitControls(members, state.snapshot?.room?.currency || "₹");
    });

    $("txForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const amount = parseFloat($("txAmount").value);
      const title = $("txTitle").value.trim();
      const tx_date = $("txDate").value || todayIso();
      const paid_by_member_id = Number($("txPaidBy").value);
      const category = $("txCategory").value;
      const notes = $("txNotes").value.trim();

      if (!amount || amount <= 0) {
        showToast("Enter a valid amount greater than 0.", "error");
        return;
      }

      const payload = {
        paid_by_member_id,
        title,
        amount,
        tx_date,
        category,
        tx_type: "expense",
        notes,
        created_by_name: state.activePlayer,
      };

      if (state.splitMode === "equal") {
        const ids = Array.from(state.selectedSplitIds);
        if (!ids.length) {
          showToast("Select at least one person to share this expense.", "error");
          return;
        }
        payload.split_member_ids = ids;
      } else {
        const custom = {};
        let sum = 0;
        $("customSplitInputs")
          .querySelectorAll("input[data-custom-id]")
          .forEach((inp) => {
            const val = parseFloat(inp.value) || 0;
            if (val > 0) {
              custom[Number(inp.dataset.customId)] = val;
              sum += val;
            }
          });
        if (Math.abs(sum - amount) > 0.01) {
          showToast("Custom split amounts must add up to the total amount.", "error");
          return;
        }
        payload.custom_splits = custom;
      }

      try {
        const res = await apiRequest(`/api/rooms/${encodeURIComponent(state.roomCode)}/transactions`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        $("txAmount").value = "";
        $("txTitle").value = "";
        $("txNotes").value = "";
        document.querySelectorAll(".preset-chip").forEach((c) => c.classList.remove("active"));
        $("customSplitInputs")
          .querySelectorAll("input[data-custom-id]")
          .forEach((inp) => {
            inp.value = "";
          });
        updateSplitPreviews();
        await syncAfterMutation(res, "tx_added", { transaction: res.transaction });
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("applyFiltersBtn").addEventListener("click", async () => {
      state.filters = {
        date_from: $("filterFrom").value,
        date_to: $("filterTo").value,
        member_id: $("filterMember").value,
        category: $("filterCategory").value,
      };
      try {
        await refreshRoomSnapshot();
      } catch (err) {
        showToast(err.message, "error");
      }
    });

    $("resetFiltersBtn").addEventListener("click", async () => {
      state.filters = { date_from: "", date_to: "", member_id: "", category: "" };
      $("filterFrom").value = "";
      $("filterTo").value = "";
      $("filterMember").value = "";
      $("filterCategory").value = "";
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
  renderRecentRooms();
  bindEvents();

  const urlParams = new URLSearchParams(window.location.search);
  const roomFromUrl = urlParams.get("room");
  if (roomFromUrl) {
    enterRoom(roomFromUrl);
  }
})();
