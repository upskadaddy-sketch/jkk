/* ============================================================================
   SINISTER FAST PANEL — Frontend Controller
   Zero fake/simulated data. Real backend API + SSE live log stream.
   Strict per-account state isolation and numeric string Thread ID handling.
   ============================================================================ */

(() => {
  "use strict";

  const MODE_META = {
    "hub": { label: "◈ Fleet Overview", cls: "amber" },
    "accounts": { label: "◉ Managed Accounts Vault", cls: "" },
    "multi-gc": { label: "⫶ Multi GC Messaging", cls: "violet" },
    "single-gc": { label: "◎ Single GC Messaging", cls: "crimson" },
    "fast-msg": { label: "⚡ Fast Messaging Engine", cls: "emerald" },
    "rename": { label: "✎ Group Name Changer", cls: "violet" },
    "sessions": { label: "KEY · Session Auth Hub", cls: "emerald" },
    "manage": { label: "⚙ Account Configuration", cls: "" },
  };

  const state = {
    view: "hub",
    accounts: [],
    selectedAccountId: null,
    groupsByAccount: {},      // accountId -> group[]
    fastSelection: {},        // accountId -> Set(thread_id)
    renameSelection: {},      // accountId -> Set(thread_id)
    dashboard: null,
    logs: [],
    seenLogIds: new Set(),
    sseSource: null,
    ssePaused: false,
    lastLogId: 0,
    pollTimer: null,
    pendingRequests: 0,
  };

  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function setLoading(on) {
    state.pendingRequests = Math.max(0, state.pendingRequests + (on ? 1 : -1));
    $("loading-bar").classList.toggle("hidden", state.pendingRequests === 0);
  }

  function toast(msg, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("toast-container").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  function formatTime(iso) {
    if (!iso) return "--:--:--";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(11, 19) || String(iso);
    return d.toLocaleTimeString([], { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function extractThreadId(raw) {
    const s = String(raw || "").trim();
    const m = s.match(/instagram\.com\/direct\/t\/(\d{5,64})(?:[/?#]|$)/i);
    return m ? m[1] : s;
  }

  function pillClass(status) {
    return String(status || "idle").toLowerCase().replace(/[^a-z0-9_]/g, "");
  }

  function renderPill(text, status) {
    return `<span class="pill ${pillClass(status || text)}">${esc(text)}</span>`;
  }

  async function api(url, opts = {}) {
    setLoading(true);
    try {
      const res = await fetch(url, {
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
        ...opts,
      });
      const data = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
      if (res.status === 401 && data.error_type === "panel_auth_required") {
        $("auth-overlay").classList.remove("hidden");
      }
      if (!res.ok || data.ok === false) {
        throw new Error(data.error || `Request failed (${res.status})`);
      }
      return data;
    } finally {
      setLoading(false);
    }
  }

  function showModal({ title, message, okText = "Confirm", danger = false, inputValue = null }) {
    return new Promise((resolve) => {
      $("modal-title").textContent = title;
      $("modal-msg").textContent = message;
      const inp = $("modal-input");
      if (inputValue !== null) {
        inp.value = inputValue;
        inp.classList.remove("hidden");
        setTimeout(() => inp.focus(), 50);
      } else {
        inp.classList.add("hidden");
      }
      const okBtn = $("modal-ok");
      okBtn.textContent = okText;
      okBtn.className = danger ? "btn btn-danger" : "btn btn-grad-cyan";
      $("modal").classList.remove("hidden");

      const cleanup = (val) => {
        $("modal").classList.add("hidden");
        okBtn.onclick = null;
        $("modal-cancel").onclick = null;
        resolve(val);
      };
      okBtn.onclick = () => cleanup(inputValue !== null ? inp.value.trim() : true);
      $("modal-cancel").onclick = () => cleanup(inputValue !== null ? null : false);
    });
  }

  function getAccount(id = state.selectedAccountId) {
    return state.accounts.find((a) => a.id === Number(id)) || null;
  }

  function getGroups(accountId = state.selectedAccountId) {
    return state.groupsByAccount[Number(accountId)] || [];
  }

  // ── Navigation ─────────────────────────────────────────────────────────────

  function switchView(view) {
    if (!MODE_META[view]) view = "hub";
    state.view = view;
    document.querySelectorAll(".view").forEach((el) => el.classList.toggle("active", el.id === `view-${view}`));
    document.querySelectorAll(".mode-tab").forEach((el) => el.classList.toggle("active", el.dataset.nav === view));
    $("nav-manage-tab").classList.toggle("hidden", view !== "manage");

    const meta = MODE_META[view];
    const pill = $("ctx-mode-pill");
    pill.textContent = meta.label;
    pill.className = `ctx-mode-pill ${meta.cls}`;

    if (view === "rename") loadRenameHistory();
    if (view === "manage") populateManageView();
    if (["single-gc", "multi-gc", "fast-msg", "rename"].includes(view) && state.selectedAccountId) {
      loadGroups(state.selectedAccountId).then(() => renderActiveAccountForms());
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  // ── Data Loading & Sync ────────────────────────────────────────────────────

  async function refreshAll() {
    try {
      const dashData = await api("/api/dashboard");
      state.dashboard = dashData.dashboard;
      state.accounts = dashData.dashboard.accounts || [];

      if (state.accounts.length === 0) {
        state.selectedAccountId = null;
      } else if (!state.accounts.some((a) => a.id === state.selectedAccountId)) {
        const active = state.accounts.find((a) => a.is_active) || state.accounts[0];
        state.selectedAccountId = active.id;
      }

      syncAccountSelectors();
      renderHub();
      renderAccountsVault();
      renderTaskStatuses();
      if (state.selectedAccountId && ["single-gc", "multi-gc", "fast-msg", "rename"].includes(state.view)) {
        await loadGroups(state.selectedAccountId, { silent: true });
      }
      if (state.view === "manage") populateManageView();
    } catch (err) {
      console.error("Refresh failed:", err);
    }
  }

  function syncAccountSelectors() {
    const optsHtml = state.accounts.length
      ? state.accounts.map((a) => `<option value="${a.id}" ${a.id === state.selectedAccountId ? "selected" : ""}>${esc(a.label)}${a.username ? " (@" + esc(a.username) + ")" : ""} · ${esc(a.status)}</option>`).join("")
      : `<option value="">No Accounts Connected</option>`;

    $("global-account-select").innerHTML = optsHtml;
    document.querySelectorAll(".acct-mirror-select").forEach((sel) => {
      sel.innerHTML = optsHtml;
      if (state.selectedAccountId) sel.value = String(state.selectedAccountId);
    });

    const curHubFilter = $("hub-account-filter").value;
    $("hub-account-filter").innerHTML = `<option value="">All Accounts</option>` +
      state.accounts.map((a) => `<option value="${a.id}">${esc(a.label)}</option>`).join("");
    $("hub-account-filter").value = curHubFilter;

    const curConsoleFilter = $("console-acct-filter").value;
    $("console-acct-filter").innerHTML = `<option value="">All Accounts</option>` +
      state.accounts.map((a) => `<option value="${a.id}">${esc(a.label)}</option>`).join("");
    $("console-acct-filter").value = curConsoleFilter;

    // Context Fast Msg status chip
    const d = state.dashboard;
    const fPill = $("ctx-fast-pill");
    if (d) {
      fPill.textContent = `Fast Msg: ${d.fast_messaging_status}`;
      fPill.className = `pill ${d.active_fast_tasks > 0 ? "running" : (d.fast_messaging_enabled_count > 0 ? "ready" : "idle")}`;
      const ws = d.worker_status || { active_worker_count: 0 };
      const wp = $("console-worker-pill");
      if (wp) {
        const cd = d.cooldown_tasks || 0;
        const fl = d.failed_tasks || 0;
        wp.textContent = `Workers: ${ws.active_worker_count} active · ${cd} cooldown · ${fl} failed`;
        wp.className = `pill ${ws.active_worker_count > 0 ? (cd > 0 ? "cooldown" : "running") : (fl > 0 ? "warning" : "idle")}`;
      }
      const warnEl = $("session-persistence-warning");
      if (warnEl && d.persistence) {
        const msgs = [];
        if (d.persistence.ephemeral_secret) {
          msgs.push("SECRET_KEY is ephemeral — set SECRET_KEY and SESSION_ENCRYPTION_KEY in Render so encrypted sessions survive restarts.");
        }
        if (d.persistence.sqlite_on_render_warning) {
          msgs.push("Local SQLite on Render is non-persistent — attach PostgreSQL (DATABASE_URL) or a persistent disk.");
        }
        warnEl.textContent = msgs.join(" ");
        warnEl.classList.toggle("hidden", msgs.length === 0);
      }
    }
  }

  async function selectAccount(accountId) {
    const id = Number(accountId);
    if (!id || !state.accounts.some((a) => a.id === id)) return;
    state.selectedAccountId = id;
    syncAccountSelectors();
    await loadGroups(id, { silent: true });
    renderActiveAccountForms();
    renderTaskStatuses();
    if (state.view === "manage") populateManageView();
    if (state.view === "rename") loadRenameHistory();
  }

  // ── Render Hub (Overview) ──────────────────────────────────────────────────

  function renderHub() {
    const d = state.dashboard;
    if (!d) return;
    const filterId = $("hub-account-filter").value ? Number($("hub-account-filter").value) : null;
    const filtered = filterId ? state.accounts.filter((a) => a.id === filterId) : state.accounts;

    $("hub-total-accounts").textContent = filterId ? filtered.length : d.total_accounts;
    const activeCnt = filterId ? filtered.filter((a) => a.status === "connected").length : d.active_accounts;
    $("hub-active-accounts-sub").textContent = `${activeCnt} active / connected`;
    $("hub-active-msg-tasks").textContent = filterId
      ? filtered.reduce((s, a) => s + (["running", "paused"].includes(a.messaging_status) ? 1 : 0) + (["running", "paused"].includes(a.single_messaging_status) ? 1 : 0) + (["running", "paused"].includes(a.fast_messaging_status) ? 1 : 0), 0)
      : d.active_messaging_tasks;
    $("hub-fast-status-sub").textContent = `Fast Msg: ${d.fast_messaging_status}`;
    $("hub-total-groups").textContent = filterId ? filtered.reduce((s, a) => s + a.groups_count, 0) : d.total_loaded_groups;
    $("hub-msgs-sent-sub").textContent = `${filterId ? filtered.reduce((s, a) => s + a.stats.messages_sent, 0) : d.messages_sent} messages delivered`;
    $("hub-active-rename-tasks").textContent = filterId
      ? filtered.filter((a) => ["running", "paused"].includes(a.rename_status)).length
      : d.active_rename_tasks;
    $("hub-renamed-sub").textContent = `${filterId ? filtered.reduce((s, a) => s + a.stats.groups_renamed, 0) : d.groups_renamed} groups renamed`;
    $("hub-fleet-count").textContent = `${filtered.length} / ${state.accounts.length} Accounts`;

    const fleetEl = $("hub-fleet-list");
    if (!filtered.length) {
      fleetEl.innerHTML = `<div class="empty-box" style="grid-column:1/-1;">No accounts found for selected filter. Click <strong>+ Add</strong> to connect an account.</div>`;
    } else {
      fleetEl.innerHTML = filtered.map((a) => buildAccountCardHtml(a, false)).join("");
    }

    // Recent Activity
    const act = (d.recent_activity || []).filter((l) => !filterId || l.account_id === filterId).slice(0, 15);
    $("hub-activity-count").textContent = `${act.length} Events`;
    $("hub-recent-activity").innerHTML = act.length
      ? act.map((l) => `
        <div class="feed-row">
          <div>
            <div class="msg">${renderPill(l.level.toUpperCase(), l.level)} <strong>${esc(l.account_label || "System")}</strong> — ${esc(l.message)}</div>
          </div>
          <span class="meta">${formatTime(l.created_at)}</span>
        </div>`).join("")
      : `<div class="empty-box">No backend activity recorded yet.</div>`;

    // Latest Errors
    const errs = (d.recent_errors || []).filter((l) => !filterId || l.account_id === filterId).slice(0, 12);
    $("hub-errors-count").textContent = `${errs.length} Errors`;
    $("hub-recent-errors").innerHTML = errs.length
      ? errs.map((l) => `
        <div class="feed-row" style="border-color:rgba(244,63,94,0.28);">
          <div class="msg"><strong>${esc(l.account_label || "System")}</strong> · ${esc(l.category)} — ${esc(l.message)}</div>
          <span class="meta">${formatTime(l.created_at)}</span>
        </div>`).join("")
      : `<div class="empty-box">No errors recorded.</div>`;
  }

  function buildAccountCardHtml(a, fullActions = true) {
    const anyActive = a.active_tasks_count > 0;
    const alertHtml = ["challenge_required", "checkpoint_required", "disabled", "expired", "restricted", "rate_limited"].includes(a.status)
      ? `<div class="info-banner ${a.status === "rate_limited" ? "warn" : "error"}" style="padding:6px 9px;font-size:11px;">${esc(a.status_detail || "Session requires attention before resuming.")}</div>`
      : "";
    return `
      <div class="account-card">
        <div class="account-card-top">
          <div style="min-width:0;">
            <div class="account-name truncate">${esc(a.label)}</div>
            <div class="account-handle truncate">${a.username ? "@" + esc(a.username) : "No username"} · #${a.id}</div>
          </div>
          <div style="display:flex;gap:4px;flex-wrap:wrap;justify-content:flex-end;">
            ${renderPill(a.status, a.status)}
            ${anyActive ? renderPill(`${a.active_tasks_count} running`, "running") : ""}
          </div>
        </div>
        ${alertHtml}
        <div class="account-metrics">
          <div class="mini-stat"><span>Groups</span><strong>${a.groups_count}</strong></div>
          <div class="mini-stat"><span>Selected</span><strong>${a.selected_groups_count}</strong></div>
          <div class="mini-stat"><span>Sent</span><strong>${a.stats.messages_sent}</strong></div>
          <div class="mini-stat"><span>Renamed</span><strong>${a.stats.groups_renamed}</strong></div>
        </div>
        <div class="account-chips">
          ${renderPill("Session: " + a.session_status, a.session_status)}
          ${renderPill("SGC: " + a.single_messaging_status, a.single_messaging_status)}
          ${renderPill("MGC: " + a.messaging_status, a.messaging_status)}
          ${renderPill("Fast: " + (a.settings.fast_messaging_enabled ? a.fast_messaging_status : "OFF"), a.settings.fast_messaging_enabled ? a.fast_messaging_status : "idle")}
          ${renderPill("Ren: " + a.rename_status, a.rename_status)}
        </div>
        <div class="btn-row" style="margin-top:2px;">
          <button type="button" class="btn btn-grad-cyan btn-xs" data-act="manage" data-id="${a.id}">Configure</button>
          <button type="button" class="btn btn-ghost btn-xs" data-act="edit" data-id="${a.id}">Edit</button>
          <button type="button" class="btn btn-success btn-xs" data-act="reconnect" data-id="${a.id}">Reconnect</button>
          ${fullActions ? `<button type="button" class="btn btn-ghost btn-xs" data-act="disconnect" data-id="${a.id}">Disconnect</button>` : ""}
          <button type="button" class="btn btn-danger btn-xs" data-act="delete" data-id="${a.id}">Delete</button>
        </div>
      </div>`;
  }

  function renderAccountsVault() {
    const d = state.dashboard;
    if (!d) return;
    $("acc-count-badge").textContent = `${state.accounts.length} Account(s)`;
    $("acc-fleet-summary").textContent = `${state.accounts.length} Account(s)`;
    $("acc-kpi-connected").textContent = d.connected_accounts;
    $("acc-kpi-running").textContent = d.active_tasks;
    $("acc-kpi-renames").textContent = d.groups_renamed;
    $("acc-kpi-msgs").textContent = d.messages_sent;

    const grid = $("accounts-fleet-grid");
    if (!state.accounts.length) {
      grid.innerHTML = `<div class="empty-box" style="grid-column:1/-1;">
        No connected accounts found. Click <strong>+ Add Account Now</strong> to configure an Instagram session.
        <div style="margin-top:10px;"><button type="button" class="btn btn-grad-cyan btn-sm" onclick="document.querySelector('[data-nav=sessions]').click()">+ Add Account Now</button></div>
      </div>`;
      return;
    }
    grid.innerHTML = state.accounts.map((a) => buildAccountCardHtml(a, true)).join("");
  }

  // ── Load & Render Groups (strictly per account) ────────────────────────────

  async function loadGroups(accountId, opts = {}) {
    if (!accountId) return [];
    try {
      const data = await api(`/api/accounts/${accountId}/groups`);
      state.groupsByAccount[Number(accountId)] = data.groups || [];
      if (!state.fastSelection[accountId]) {
        const acct = getAccount(accountId);
        state.fastSelection[accountId] = new Set((acct?.settings?.fast_thread_ids || []));
      }
      if (!state.renameSelection[accountId]) {
        state.renameSelection[accountId] = new Set();
      }
      renderGroupLists();
      return state.groupsByAccount[Number(accountId)];
    } catch (err) {
      if (!opts.silent) toast(err.message, "error");
      return [];
    }
  }

  async function fetchGroupsLive(accountId, bannerElId) {
    if (!accountId) { toast("Add or select an account first.", "warning"); return; }
    const banner = bannerElId ? $(bannerElId) : null;
    try {
      const res = await api(`/api/accounts/${accountId}/groups/fetch`, { method: "POST", body: JSON.stringify({}) });
      state.groupsByAccount[Number(accountId)] = res.groups || [];
      renderGroupLists();
      refreshAll();
      const msg = `Fetched ${res.fetched_count} group chat(s) across ${res.pages_fetched} page(s).` +
        (res.warnings?.length ? ` Warnings: ${res.warnings.join(" | ")}` : "");
      if (banner) {
        banner.className = "info-banner";
        banner.textContent = msg;
        banner.classList.remove("hidden");
      }
      toast(msg, "success");
    } catch (err) {
      if (banner) {
        banner.className = "info-banner error";
        banner.textContent = err.message;
        banner.classList.remove("hidden");
      }
      toast(err.message, "error");
    }
  }

  function renderGroupLists() {
    const aid = state.selectedAccountId;
    const all = getGroups(aid);

    // 1. Single GC Inbox picker
    const sgcQ = ($("sgc-search").value || "").trim().toLowerCase();
    const sgcFiltered = all.filter((g) => !sgcQ || g.title.toLowerCase().includes(sgcQ) || g.thread_id.includes(sgcQ));
    const curSgcTid = extractThreadId($("sgc-thread-id").value);
    $("sgc-kpi-groups").textContent = all.length;
    $("sgc-groups-list").innerHTML = sgcFiltered.length
      ? sgcFiltered.map((g) => `
        <div class="group-item ${g.thread_id === curSgcTid ? "selected" : ""}" data-sgc-pick="${esc(g.thread_id)}" data-title="${esc(g.title)}">
          <div class="group-item-left">
            <input type="radio" name="sgc_pick" ${g.thread_id === curSgcTid ? "checked" : ""} tabindex="-1" />
            <div style="min-width:0;flex:1;">
              <div class="group-title">${esc(g.title)}</div>
              <div class="group-tid">${esc(g.thread_id)}</div>
            </div>
          </div>
          <div class="btn-row" style="flex-shrink:0;">
            ${g.is_admin ? renderPill("Admin", "ready") : ""}
            ${renderPill(`${g.participant_count} mem`, "idle")}
          </div>
        </div>`).join("")
      : `<div class="empty-box">${all.length ? "No groups match your search." : "No group chats fetched yet. Click <strong>Fetch DM Groups</strong>."}</div>`;

    // 2. Multi GC table
    const mgcQ = ($("mgc-search").value || "").trim().toLowerCase();
    const mgcFiltered = all.filter((g) => !mgcQ || g.title.toLowerCase().includes(mgcQ) || g.thread_id.includes(mgcQ));
    const selCount = all.filter((g) => g.is_selected).length;
    $("mgc-selected-count").textContent = selCount;
    $("mgc-kpi-selected").textContent = selCount;
    $("mgc-kpi-total").textContent = all.length;
    $("mgc-groups-tbody").innerHTML = mgcFiltered.length
      ? mgcFiltered.map((g, i) => `
        <tr>
          <td><input type="checkbox" data-mgc-chk="${esc(g.thread_id)}" ${g.is_selected ? "checked" : ""} /></td>
          <td class="mono muted">${i + 1}</td>
          <td><strong>${esc(g.title)}</strong>${g.is_admin ? ' <span class="pill ready" style="margin-left:4px;">Admin</span>' : ""}</td>
          <td class="mono small" style="color:var(--cyan);">${esc(g.thread_id)}</td>
          <td class="mono">${g.participant_count}</td>
          <td>${renderPill(g.source, "idle")}</td>
          <td><button type="button" class="btn btn-danger btn-xs" data-del-group="${esc(g.thread_id)}">Remove</button></td>
        </tr>`).join("")
      : `<tr><td colspan="7" style="text-align:center;color:var(--muted);padding:16px;">${all.length ? "No groups match search." : "Click <strong>Fetch All GCs</strong> or add a manual Thread ID."}</td></tr>`;

    // 3. Fast Messaging picker
    const fSet = state.fastSelection[aid] || new Set();
    $("fast-selected-count").textContent = fSet.size;
    $("fast-groups-list").innerHTML = all.length
      ? all.map((g) => `
        <div class="group-item ${fSet.has(g.thread_id) ? "selected" : ""}" data-fast-toggle="${esc(g.thread_id)}">
          <div class="group-item-left">
            <input type="checkbox" ${fSet.has(g.thread_id) ? "checked" : ""} tabindex="-1" />
            <div style="min-width:0;flex:1;">
              <div class="group-title">${esc(g.title)}</div>
              <div class="group-tid">${esc(g.thread_id)}</div>
            </div>
          </div>
          ${renderPill(`${g.participant_count} mem`, "idle")}
        </div>`).join("")
      : `<div class="empty-box">Fetch groups for this account to select Fast Messaging targets.</div>`;

    // 4. Rename picker
    const rSet = state.renameSelection[aid] || new Set();
    $("ren-groups-list").innerHTML = all.length
      ? all.map((g) => `
        <div class="group-item ${rSet.has(g.thread_id) ? "selected" : ""}" data-ren-toggle="${esc(g.thread_id)}" data-title="${esc(g.title)}">
          <div class="group-item-left">
            <input type="checkbox" ${rSet.has(g.thread_id) ? "checked" : ""} tabindex="-1" />
            <div style="min-width:0;flex:1;">
              <div class="group-title">${esc(g.title)}</div>
              <div class="group-tid">${esc(g.thread_id)}</div>
            </div>
          </div>
          <div class="btn-row">
            ${g.is_admin ? renderPill("Admin", "ready") : renderPill("Member", "idle")}
          </div>
        </div>`).join("")
      : `<div class="empty-box">Fetch groups for this account to pick rename targets.</div>`;
  }

  function renderActiveAccountForms() {
    const a = getAccount();
    if (!a) return;
    const s = a.settings || {};

    // Single GC (strictly independent fields)
    $("sgc-thread-id").value = s.single_gc_thread_id || "";
    $("sgc-message").value = s.single_gc_message || s.message_template || "";
    $("sgc-prefix").value = s.single_gc_prefix || "";
    $("sgc-target-name").value = s.single_gc_target_name || "";
    $("sgc-delay").value = s.single_gc_delay_sec ?? s.message_delay_sec;
    $("sgc-cooldown").value = s.single_gc_cooldown_sec ?? s.pause_duration_sec;
    $("sgc-cooldown-after").value = s.single_gc_cooldown_after ?? s.pause_after_ops ?? 5;
    $("sgc-cycles").value = s.single_gc_cycles ?? 5;
    updateSingleTargetLabel(s.single_gc_thread_id || "");

    // Multi GC (strictly independent fields)
    $("mgc-message").value = s.multi_gc_message || s.message_template || "";
    $("mgc-prefix").value = s.multi_gc_prefix || "";
    $("mgc-target-name").value = s.multi_gc_target_name || "";
    $("mgc-rotation").value = s.rotation_mode || "sequential";
    $("mgc-delay").value = s.multi_gc_delay_sec ?? s.message_delay_sec;
    $("mgc-cooldown").value = s.multi_gc_cooldown_sec ?? s.pause_duration_sec;
    $("mgc-cooldown-after").value = s.multi_gc_cooldown_after ?? s.pause_after_ops ?? 5;
    $("mgc-cycles").value = s.multi_gc_cycles ?? 3;

    // Fast Messaging (strictly independent fields; auto-show/hide panel)
    const fastOn = Boolean(s.fast_messaging_enabled);
    $("fast-enabled-toggle").checked = fastOn;
    toggleFastPanelUI(fastOn);
    $("fast-message").value = s.fast_message_text || "";
    $("fast-delay").value = s.fast_message_delay_sec ?? 8;
    $("fast-cooldown").value = s.fast_message_cooldown_sec ?? s.pause_duration_sec;
    $("fast-cooldown-after").value = s.fast_cooldown_after_msgs ?? s.pause_after_ops ?? 5;
    $("fast-cycles").value = s.fast_message_cycles ?? 5;
    state.fastSelection[a.id] = new Set(s.fast_thread_ids || []);

    // Rename (strictly independent fields)
    $("ren-enabled-toggle").checked = s.rename_enabled !== false;
    $("ren-new-title").value = s.rename_template || "";
    $("ren-delay").value = s.rename_delay_sec ?? 30;
    $("ren-cooldown").value = s.rename_cooldown_sec ?? s.pause_duration_sec;
    $("ren-cooldown-after").value = s.rename_cooldown_after ?? s.pause_after_ops ?? 5;

    renderGroupLists();
  }

  function toggleFastPanelUI(enabled) {
    $("fast-config-panel").classList.toggle("hidden", !enabled);
    $("fast-disabled-note").classList.toggle("hidden", enabled);
  }

  function calcRemainingSec(isoTs) {
    if (!isoTs) return 0;
    const ms = new Date(isoTs).getTime() - Date.now();
    return Number.isNaN(ms) ? 0 : Math.max(0, Math.ceil(ms / 1000));
  }

  function updateSingleTargetLabel(rawTid) {
    const tid = extractThreadId(rawTid);
    const grp = getGroups().find((g) => g.thread_id === tid);
    $("sgc-selected-name").textContent = grp ? grp.title : (tid ? `Manual Thread` : "None selected");
    $("sgc-selected-tid-label").textContent = tid || "—";
  }

  function renderTaskStatuses() {
    const a = getAccount();
    if (!a) return;
    const applyTaskPill = (pillId, detailId, bannerId, st) => {
      const p = $(pillId);
      const d = $(detailId);
      const b = bannerId ? $(bannerId) : null;
      const rem = st.status === "cooldown" ? calcRemainingSec(st.cooldown_until) : 0;
      p.textContent = st.status === "cooldown" && rem > 0 ? `COOLDOWN · ${rem}s` : st.status.toUpperCase();
      p.className = `pill ${pillClass(st.status)}`;
      const cyc = st.total_cycles > 0 ? `cycle ${st.current_cycle}/${st.total_cycles}` : (st.current_cycle ? `cycle ${st.current_cycle}/∞` : "");
      const reason = st.status === "failed" && st.stop_reason ? ` · ${st.stop_reason}` : "";
      d.textContent = st.task_id ? `#${st.task_id} · ${st.success_count} ok / ${st.failure_count} fail ${cyc}${reason}` : "";
      if (b) {
        if (st.status === "cooldown" && rem > 0) {
          b.className = "info-banner warn";
          b.textContent = `Cooldown active — resuming automatically in ${rem}s (after ${st.success_count} sent).`;
          b.classList.remove("hidden");
        } else if (st.status === "failed" && st.stop_reason) {
          b.className = "info-banner error";
          b.textContent = `Task #${st.task_id} failed: ${st.stop_reason}`;
          b.classList.remove("hidden");
        } else {
          b.classList.add("hidden");
        }
      }
    };

    applyTaskPill("sgc-task-pill", "sgc-task-detail", "sgc-cooldown-banner", a.single_messaging_state);
    const sgcRem = a.single_messaging_status === "cooldown" ? calcRemainingSec(a.single_messaging_state.cooldown_until) : 0;
    $("sgc-kpi-status").textContent = a.single_messaging_status === "cooldown" && sgcRem > 0 ? `CD ${sgcRem}s` : a.single_messaging_status.toUpperCase();
    $("sgc-kpi-sent").textContent = a.stats.messages_sent;
    $("sgc-kpi-progress").textContent = `${a.single_messaging_state.success_count} / ${a.single_messaging_state.total_items || "∞"}`;

    applyTaskPill("mgc-task-pill", "mgc-task-detail", "mgc-cooldown-banner", a.messaging_state);
    const mgcRem = a.messaging_status === "cooldown" ? calcRemainingSec(a.messaging_state.cooldown_until) : 0;
    $("mgc-kpi-status").textContent = a.messaging_status === "cooldown" && mgcRem > 0 ? `CD ${mgcRem}s` : a.messaging_status.toUpperCase();
    $("mgc-kpi-sent").textContent = a.stats.messages_sent;

    applyTaskPill("fast-task-pill", "fast-task-detail", "fast-cooldown-banner", a.fast_messaging_state);
    applyTaskPill("ren-task-pill", "ren-task-detail", "ren-cooldown-banner", a.rename_state);
  }

  // ── Manage Account Config View ─────────────────────────────────────────────

  async function populateManageView() {
    const a = getAccount();
    if (!a) {
      $("manage-title").textContent = "No Account Selected";
      $("manage-meta").textContent = "Connect or select an account first.";
      return;
    }
    $("manage-title").textContent = `${a.label}`;
    $("manage-meta").textContent = `${a.username ? "@" + a.username : "unverified"} · ID #${a.id} · Session: ${a.session_status} · ${a.groups_count} group(s)`;
    const p = $("manage-status-pill");
    p.textContent = a.status.toUpperCase();
    p.className = `pill ${pillClass(a.status)}`;

    const s = a.settings || {};
    $("ms-label").value = a.label;
    $("ms-msg-delay").value = s.message_delay_sec;
    $("ms-fast-delay").value = s.fast_message_delay_sec;
    $("ms-fast-cooldown").value = s.fast_message_cooldown_sec ?? s.pause_duration_sec;
    $("ms-fast-after").value = s.fast_cooldown_after_msgs ?? s.pause_after_ops;
    $("ms-ren-delay").value = s.rename_delay_sec;
    $("ms-cooldown").value = s.pause_duration_sec;
    $("ms-pause-after").value = s.pause_after_ops;
    $("ms-tasks-enabled").checked = Boolean(s.tasks_enabled);
    const msFastOn = Boolean(s.fast_messaging_enabled);
    $("ms-fast-enabled").checked = msFastOn;
    $("ms-fast-section").classList.toggle("hidden", !msFastOn);
    $("ms-fast-status-pill").textContent = a.fast_messaging_status.toUpperCase();
    $("ms-fast-status-pill").className = `pill ${pillClass(a.fast_messaging_status)}`;
    $("ms-ren-enabled").checked = s.rename_enabled !== false;

    try {
      const data = await api(`/api/accounts/${a.id}/logs?limit=40`);
      const logs = data.logs || [];
      $("manage-logs-feed").innerHTML = logs.length
        ? logs.map((l) => `
          <div class="feed-row">
            <div class="msg">${renderPill(l.level.toUpperCase(), l.level)} <span class="mono small">[${esc(l.category)}]</span> ${esc(l.message)}</div>
            <span class="meta">${formatTime(l.created_at)}</span>
          </div>`).join("")
        : `<div class="empty-box">No logs recorded for this account yet.</div>`;
    } catch { /* silent */ }
  }

  async function loadRenameHistory() {
    try {
      const aid = state.selectedAccountId;
      const url = aid ? `/api/rename/history?account_id=${aid}&limit=40` : `/api/rename/history?limit=40`;
      const data = await api(url);
      const rows = data.history || [];
      $("ren-history-tbody").innerHTML = rows.length
        ? rows.map((r) => `
          <tr>
            <td><strong>${esc(r.account_label || "#" + r.account_id)}</strong></td>
            <td class="mono small" style="color:var(--cyan);">${esc(r.thread_id)}</td>
            <td><span class="muted">${esc(r.old_title || "(unknown)")}</span> → <strong>${esc(r.new_title)}</strong></td>
            <td>${renderPill(r.status, r.status)}${r.error_message ? `<div class="small muted">${esc(r.error_message)}</div>` : ""}</td>
            <td class="mono small muted">${formatTime(r.created_at)}</td>
          </tr>`).join("")
        : `<tr><td colspan="5" style="text-align:center;color:var(--muted);padding:16px;">No rename history recorded yet.</td></tr>`;
    } catch { /* silent */ }
  }

  // ── Global Live Activity Console (Real-Time SSE + Filters + Dedup) ─────────

  async function loadInitialLogs() {
    try {
      const data = await api("/api/logs?limit=120");
      state.logs = [];
      state.seenLogIds.clear();
      // API returns newest-first; reverse so oldest->newest inside terminal
      const rows = (data.logs || []).slice().reverse();
      for (const r of rows) {
        if (!state.seenLogIds.has(r.id)) {
          state.seenLogIds.add(r.id);
          state.logs.push(r);
          state.lastLogId = Math.max(state.lastLogId, Number(r.id));
        }
      }
      renderConsole();
    } catch (err) {
      console.error("Failed to load logs:", err);
    }
  }

  function appendLogEntry(entry) {
    if (!entry || state.seenLogIds.has(entry.id)) return;
    state.seenLogIds.add(entry.id);
    state.lastLogId = Math.max(state.lastLogId, Number(entry.id || 0));
    state.logs.push(entry);
    if (state.logs.length > 500) {
      const dropped = state.logs.shift();
      if (dropped) state.seenLogIds.delete(dropped.id);
    }
    if (!state.ssePaused) renderConsole();
  }

  function renderConsole() {
    const q = ($("console-search").value || "").trim().toLowerCase();
    const acctFilter = $("console-acct-filter").value;
    const catFilter = $("console-cat-filter").value;
    const lvlFilter = $("console-level-filter").value;

    const filtered = state.logs.filter((l) => {
      if (acctFilter && String(l.account_id || "") !== acctFilter) return false;
      if (catFilter && String(l.category || "").toLowerCase() !== catFilter) return false;
      if (lvlFilter && String(l.level || "").toLowerCase() !== lvlFilter) return false;
      if (q) {
        const hay = `${l.account_label} ${l.account_username} ${l.category} ${l.level} ${l.action} ${l.thread_id} ${l.thread_title} ${l.status} ${l.message}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    $("console-count-pill").textContent = `${filtered.length} logs`;
    const body = $("console-body");
    if (!filtered.length) {
      body.innerHTML = `<div class="console-empty">No matching live backend logs yet.</div>`;
      return;
    }

    body.innerHTML = filtered.map((l) => {
      const lv = String(l.level || "info").toLowerCase();
      const grpPart = l.thread_title ? `<span class="log-grp">[${esc(l.thread_title)}]</span>` : (l.thread_id ? `<span class="log-grp">[${esc(l.thread_id.slice(-8))}]</span>` : "");
      return `
        <div class="log-line lv-${lv}">
          <span class="log-ts">${formatTime(l.created_at)}</span>
          <span class="log-lvl ${lv}">${lv.toUpperCase()}</span>
          <span class="log-acct">${esc(l.account_label || "SYSTEM")}</span>
          <span class="log-cat">${esc(l.category || "sys")}</span>
          ${grpPart}
          <span class="log-msg">${esc(l.message)}</span>
        </div>`;
    }).join("");

    if ($("console-autoscroll").checked) {
      body.scrollTop = body.scrollHeight;
    }
  }

  function connectSSE() {
    if (state.sseSource) {
      state.sseSource.close();
      state.sseSource = null;
    }
    const pill = $("console-sse-pill");
    pill.textContent = "Connecting";
    pill.className = "pill paused";

    const url = `/api/logs/stream?after_id=${state.lastLogId || 0}`;
    const es = new EventSource(url);
    state.sseSource = es;

    es.onopen = () => {
      pill.textContent = state.ssePaused ? "Paused" : "● LIVE";
      pill.className = state.ssePaused ? "pill paused" : "pill connected";
    };
    es.onmessage = (ev) => {
      try {
        const entry = JSON.parse(ev.data);
        appendLogEntry(entry);
        // Refresh task counters lightly when a task or send event arrives
        if (["messages", "fast_messaging", "rename", "auth"].includes(entry.category)) {
          refreshAll();
        }
      } catch { /* ignore non-JSON comments */ }
    };
    es.onerror = () => {
      pill.textContent = "Reconnecting";
      pill.className = "pill warning";
    };
  }

  // ── Account Card Actions Delegation ────────────────────────────────────────

  async function handleAccountAction(act, id) {
    const acct = getAccount(id);
    if (!acct) return;
    if (act === "manage") {
      await selectAccount(id);
      switchView("manage");
    } else if (act === "edit") {
      const nextName = await showModal({
        title: "Edit Account Name",
        message: `Update display label for ${acct.label} without affecting settings or session.`,
        okText: "Save Name",
        inputValue: acct.label,
      });
      if (!nextName) return;
      try {
        await api(`/api/accounts/${id}`, { method: "PUT", body: JSON.stringify({ label: nextName }) });
        toast(`Renamed account to '${nextName}'.`, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    } else if (act === "reconnect") {
      try {
        await api(`/api/accounts/${id}/reconnect`, { method: "POST", body: JSON.stringify({}) });
        toast(`Reconnected ${acct.label}.`, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    } else if (act === "disconnect") {
      const ok = await showModal({
        title: "Disconnect Account",
        message: `Disconnect ${acct.label} from the panel? Running tasks will stop, saved session stays encrypted, and browser sessions remain untouched.`,
        okText: "Disconnect",
        danger: true,
      });
      if (!ok) return;
      try {
        await api(`/api/accounts/${id}/disconnect`, { method: "POST", body: JSON.stringify({}) });
        toast(`Disconnected ${acct.label}.`, "warning");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    } else if (act === "delete") {
      const ok = await showModal({
        title: "Delete Account",
        message: `Permanently remove '${acct.label}' and its independent configuration from SINISTER FAST PANEL?`,
        okText: "Delete Account",
        danger: true,
      });
      if (!ok) return;
      try {
        await api(`/api/accounts/${id}`, { method: "DELETE" });
        delete state.groupsByAccount[id];
        toast(`Deleted ${acct.label}.`, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    }
  }

  // ── Event Wiring ───────────────────────────────────────────────────────────

  function bindEvents() {
    // Panel auth unlock
    $("panel-login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      $("panel-login-error").classList.add("hidden");
      try {
        await api("/api/panel/login", { method: "POST", body: JSON.stringify({ password: $("panel-password-input").value }) });
        $("auth-overlay").classList.add("hidden");
        await loadInitialLogs();
        await refreshAll();
        connectSSE();
      } catch (err) {
        $("panel-login-error").textContent = err.message;
        $("panel-login-error").classList.remove("hidden");
      }
    });

    const logoutBtn = $("panel-logout-btn");
    if (logoutBtn) {
      logoutBtn.addEventListener("click", async () => {
        await api("/api/panel/logout", { method: "POST", body: JSON.stringify({}) });
        $("auth-overlay").classList.remove("hidden");
      });
    }

    // Header & nav
    document.querySelectorAll(".mode-tab").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.nav)));
    document.querySelectorAll("[data-goto]").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.goto)));
    $("ctx-back-hub").addEventListener("click", () => switchView("hub"));
    $("hdr-add-btn").addEventListener("click", () => switchView("sessions"));
    $("acc-add-btn").addEventListener("click", () => switchView("sessions"));
    $("hdr-refresh-btn").addEventListener("click", async () => { await refreshAll(); toast("Refreshed live status.", "info"); });
    $("hdr-console-btn").addEventListener("click", () => $("global-console").scrollIntoView({ behavior: "smooth" }));

    // Account selectors
    $("global-account-select").addEventListener("change", (e) => selectAccount(e.target.value));
    document.querySelectorAll(".acct-mirror-select").forEach((sel) => sel.addEventListener("change", (e) => selectAccount(e.target.value)));
    $("hub-account-filter").addEventListener("change", renderHub);

    // Delegated account card button clicks
    ["hub-fleet-list", "accounts-fleet-grid"].forEach((id) => {
      $(id).addEventListener("click", (e) => {
        const btn = e.target.closest("[data-act]");
        if (btn) handleAccountAction(btn.dataset.act, Number(btn.dataset.id));
      });
    });

    // Stop all tasks button
    $("acc-stop-all-btn").addEventListener("click", async () => {
      try {
        const res = await api("/api/accounts/stop_all", { method: "POST", body: JSON.stringify({}) });
        toast(res.message, "warning");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    // Quick connect on Hub
    $("hub-quick-add-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/accounts/login/session", {
          method: "POST",
          body: JSON.stringify({ label: $("qa-label").value.trim(), session_input: $("qa-session").value.trim() }),
        });
        $("qa-label").value = "";
        $("qa-session").value = "";
        toast(res.message, "success");
        await refreshAll();
        await selectAccount(res.account.id);
      } catch (err) { toast(err.message, "error"); }
    });

    // Sessions / Add Account Auth Hub
    document.querySelectorAll("[data-auth-tab]").forEach((t) => t.addEventListener("click", () => {
      const mode = t.dataset.authTab;
      document.querySelectorAll("[data-auth-tab]").forEach((x) => {
        x.classList.toggle("active", x === t);
        x.classList.toggle("emerald", x === t);
      });
      $("session-login-form").classList.toggle("hidden", mode !== "session");
      $("password-login-form").classList.toggle("hidden", mode !== "password");
    }));

    $("session-login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/accounts/login/session", {
          method: "POST",
          body: JSON.stringify({ label: $("session-label").value.trim(), session_input: $("session-input").value.trim() }),
        });
        $("session-label").value = "";
        $("session-input").value = "";
        toast(res.message, "success");
        await refreshAll();
        await selectAccount(res.account.id);
        switchView("accounts");
      } catch (err) { toast(err.message, "error"); }
    });

    $("password-login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/accounts/login/password", {
          method: "POST",
          body: JSON.stringify({
            label: $("pw-label").value.trim(),
            username: $("pw-username").value.trim(),
            password: $("pw-password").value,
            verification_code: $("pw-2fa").value.trim(),
            challenge_code: $("pw-challenge").value.trim(),
          }),
        });
        $("pw-password").value = "";
        $("pw-2fa").value = "";
        $("pw-challenge").value = "";
        toast(res.message, "success");
        await refreshAll();
        await selectAccount(res.account.id);
        switchView("accounts");
      } catch (err) { toast(err.message, "error"); }
    });

    // ── Single GC ────────────────────────────────────────────────────────────
    document.querySelectorAll("[data-sgc-src]").forEach((b) => b.addEventListener("click", () => {
      const m = b.dataset.sgcSrc;
      document.querySelectorAll("[data-sgc-src]").forEach((x) => {
        x.classList.toggle("active", x === b);
        x.classList.toggle("crimson", x === b);
      });
      $("sgc-pane-inbox").classList.toggle("hidden", m !== "inbox");
      $("sgc-pane-manual").classList.toggle("hidden", m !== "manual");
    }));

    $("sgc-fetch-btn").addEventListener("click", () => fetchGroupsLive(state.selectedAccountId, "sgc-banner"));
    $("sgc-search").addEventListener("input", renderGroupLists);
    $("sgc-thread-id").addEventListener("input", (e) => updateSingleTargetLabel(e.target.value));

    $("sgc-groups-list").addEventListener("click", (e) => {
      const item = e.target.closest("[data-sgc-pick]");
      if (!item) return;
      const tid = item.dataset.sgcPick;
      $("sgc-thread-id").value = tid;
      updateSingleTargetLabel(tid);
      renderGroupLists();
    });

    $("sgc-resolve-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      const raw = $("sgc-manual-input").value.trim();
      if (!raw) return toast("Paste a numeric Thread ID or GC URL.", "warning");
      try {
        const res = await api(`/api/accounts/${aid}/groups/manual`, { method: "POST", body: JSON.stringify({ thread_id: raw, resolve_live: true }) });
        $("sgc-thread-id").value = res.group.thread_id;
        $("sgc-manual-input").value = "";
        updateSingleTargetLabel(res.group.thread_id);
        await loadGroups(aid, { silent: true });
        toast(res.message, "success");
      } catch (err) { toast(err.message, "error"); }
    });

    $("sgc-save-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      try {
        await api(`/api/accounts/${aid}/settings`, {
          method: "PUT",
          body: JSON.stringify({
            single_gc_thread_id: extractThreadId($("sgc-thread-id").value),
            single_gc_message: $("sgc-message").value,
            single_gc_prefix: $("sgc-prefix").value,
            single_gc_target_name: $("sgc-target-name").value,
            single_gc_delay_sec: Number($("sgc-delay").value),
            single_gc_cooldown_sec: Number($("sgc-cooldown").value),
            single_gc_cooldown_after: Number($("sgc-cooldown-after").value),
            single_gc_cycles: Number($("sgc-cycles").value),
          }),
        });
        toast("Saved Single GC configuration.", "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("sgc-test-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      const tid = extractThreadId($("sgc-thread-id").value);
      if (!tid) return toast("Select or enter a target group Thread ID first.", "warning");
      try {
        const res = await api("/api/messages/test", {
          method: "POST",
          body: JSON.stringify({ account_id: aid, thread_id: tid, message: $("sgc-message").value.split("\n")[0] || "", confirmed: true, consent_confirmed: true }),
        });
        toast(res.message, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("sgc-start-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      const tid = extractThreadId($("sgc-thread-id").value);
      try {
        const res = await api(`/api/accounts/${aid}/single_messaging/start`, {
          method: "POST",
          body: JSON.stringify({
            thread_id: tid,
            message: $("sgc-message").value,
            prefix: $("sgc-prefix").value,
            target_name: $("sgc-target-name").value,
            delay_sec: Number($("sgc-delay").value),
            cooldown_sec: Number($("sgc-cooldown").value),
            cooldown_after: Number($("sgc-cooldown-after").value),
            cycles: Number($("sgc-cycles").value),
            confirmed: true,
          }),
        });
        toast(res.message, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("sgc-stop-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return;
      try {
        const res = await api(`/api/accounts/${aid}/single_messaging/stop`, { method: "POST", body: JSON.stringify({}) });
        toast(res.message, "warning");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    // ── Multi GC ─────────────────────────────────────────────────────────────
    $("mgc-fetch-btn").addEventListener("click", () => fetchGroupsLive(state.selectedAccountId, "mgc-banner"));
    $("mgc-search").addEventListener("input", renderGroupLists);

    $("mgc-add-manual-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      const raw = $("mgc-manual-input").value.trim();
      if (!raw) return toast("Enter a Thread ID or Direct GC link.", "warning");
      try {
        const res = await api(`/api/accounts/${aid}/groups/manual`, { method: "POST", body: JSON.stringify({ thread_id: raw, resolve_live: true }) });
        $("mgc-manual-input").value = "";
        await loadGroups(aid, { silent: true });
        toast(res.message, "success");
      } catch (err) { toast(err.message, "error"); }
    });

    $("mgc-select-all-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return;
      await api(`/api/accounts/${aid}/groups/selection`, { method: "POST", body: JSON.stringify({ action: "select_all" }) });
      await loadGroups(aid, { silent: true });
    });

    $("mgc-deselect-all-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return;
      await api(`/api/accounts/${aid}/groups/selection`, { method: "POST", body: JSON.stringify({ action: "deselect_all" }) });
      await loadGroups(aid, { silent: true });
    });

    $("mgc-groups-tbody").addEventListener("change", async (e) => {
      const chk = e.target.closest("[data-mgc-chk]");
      if (!chk || !state.selectedAccountId) return;
      await api(`/api/accounts/${state.selectedAccountId}/groups/selection`, {
        method: "POST",
        body: JSON.stringify({ thread_ids: [chk.dataset.mgcChk], selected: chk.checked }),
      });
      await loadGroups(state.selectedAccountId, { silent: true });
    });

    $("mgc-groups-tbody").addEventListener("click", async (e) => {
      const del = e.target.closest("[data-del-group]");
      if (!del || !state.selectedAccountId) return;
      await api(`/api/accounts/${state.selectedAccountId}/groups/${encodeURIComponent(del.dataset.delGroup)}`, { method: "DELETE" });
      await loadGroups(state.selectedAccountId, { silent: true });
      refreshAll();
    });

    $("mgc-save-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      try {
        await api(`/api/accounts/${aid}/settings`, {
          method: "PUT",
          body: JSON.stringify({
            multi_gc_message: $("mgc-message").value,
            multi_gc_prefix: $("mgc-prefix").value,
            multi_gc_target_name: $("mgc-target-name").value,
            rotation_mode: $("mgc-rotation").value,
            multi_gc_delay_sec: Number($("mgc-delay").value),
            multi_gc_cooldown_sec: Number($("mgc-cooldown").value),
            multi_gc_cooldown_after: Number($("mgc-cooldown-after").value),
            multi_gc_cycles: Number($("mgc-cycles").value),
          }),
        });
        toast("Saved Multi GC settings.", "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("mgc-start-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      const threadIds = getGroups(aid).filter((g) => g.is_selected).map((g) => g.thread_id);
      try {
        const res = await api(`/api/accounts/${aid}/messaging/start`, {
          method: "POST",
          body: JSON.stringify({
            thread_ids: threadIds,
            message: $("mgc-message").value,
            prefix: $("mgc-prefix").value,
            target_name: $("mgc-target-name").value,
            rotation_mode: $("mgc-rotation").value,
            delay_sec: Number($("mgc-delay").value),
            cooldown_sec: Number($("mgc-cooldown").value),
            cooldown_after: Number($("mgc-cooldown-after").value),
            cycles: Number($("mgc-cycles").value),
            confirmed: true,
          }),
        });
        toast(res.message, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("mgc-stop-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return;
      try {
        const res = await api(`/api/accounts/${aid}/messaging/stop`, { method: "POST", body: JSON.stringify({}) });
        toast(res.message, "warning");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    // ── Fast Messaging ───────────────────────────────────────────────────────
    $("fast-fetch-btn").addEventListener("click", () => fetchGroupsLive(state.selectedAccountId, null));
    $("fast-enabled-toggle").addEventListener("change", async (e) => {
      const enabled = e.target.checked;
      toggleFastPanelUI(enabled);
      const aid = state.selectedAccountId;
      if (!aid) return;
      try {
        await api(`/api/accounts/${aid}/settings`, { method: "PUT", body: JSON.stringify({ fast_messaging_enabled: enabled }) });
        toast(`Fast Messaging ${enabled ? "enabled" : "disabled"} for this account.`, enabled ? "success" : "warning");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });
    $("fast-groups-list").addEventListener("click", (e) => {
      const item = e.target.closest("[data-fast-toggle]");
      const aid = state.selectedAccountId;
      if (!item || !aid) return;
      const tid = item.dataset.fastToggle;
      if (!state.fastSelection[aid]) state.fastSelection[aid] = new Set();
      if (state.fastSelection[aid].has(tid)) state.fastSelection[aid].delete(tid);
      else state.fastSelection[aid].add(tid);
      renderGroupLists();
    });
    $("fast-select-all-btn").addEventListener("click", () => {
      const aid = state.selectedAccountId;
      if (!aid) return;
      state.fastSelection[aid] = new Set(getGroups(aid).map((g) => g.thread_id));
      renderGroupLists();
    });
    $("fast-deselect-all-btn").addEventListener("click", () => {
      const aid = state.selectedAccountId;
      if (!aid) return;
      state.fastSelection[aid] = new Set();
      renderGroupLists();
    });

    $("fast-save-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      try {
        await api(`/api/accounts/${aid}/settings`, {
          method: "PUT",
          body: JSON.stringify({
            fast_messaging_enabled: $("fast-enabled-toggle").checked,
            fast_message_text: $("fast-message").value,
            fast_message_delay_sec: Number($("fast-delay").value),
            fast_message_cooldown_sec: Number($("fast-cooldown").value),
            fast_cooldown_after_msgs: Number($("fast-cooldown-after").value),
            fast_message_cycles: Number($("fast-cycles").value),
            fast_thread_ids: Array.from(state.fastSelection[aid] || []),
          }),
        });
        toast("Saved independent Fast Messaging settings.", "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("fast-start-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      const tids = Array.from(state.fastSelection[aid] || []);
      try {
        await api(`/api/accounts/${aid}/settings`, {
          method: "PUT",
          body: JSON.stringify({
            fast_messaging_enabled: $("fast-enabled-toggle").checked,
            fast_message_text: $("fast-message").value,
            fast_message_delay_sec: Number($("fast-delay").value),
            fast_message_cooldown_sec: Number($("fast-cooldown").value),
            fast_cooldown_after_msgs: Number($("fast-cooldown-after").value),
            fast_message_cycles: Number($("fast-cycles").value),
            fast_thread_ids: tids,
          }),
        });
        const res = await api(`/api/accounts/${aid}/fast_messaging/start`, {
          method: "POST",
          body: JSON.stringify({
            thread_ids: tids,
            message: $("fast-message").value,
            delay_sec: Number($("fast-delay").value),
            cooldown_sec: Number($("fast-cooldown").value),
            cooldown_after: Number($("fast-cooldown-after").value),
            cycles: Number($("fast-cycles").value),
            confirmed: true,
          }),
        });
        toast(res.message, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("fast-stop-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return;
      try {
        const res = await api(`/api/accounts/${aid}/fast_messaging/stop`, { method: "POST", body: JSON.stringify({}) });
        toast(res.message, "warning");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    // ── Group Name Changer ───────────────────────────────────────────────────
    $("ren-fetch-btn").addEventListener("click", () => fetchGroupsLive(state.selectedAccountId, null));
    $("ren-history-refresh-btn").addEventListener("click", loadRenameHistory);
    $("ren-groups-list").addEventListener("click", (e) => {
      const item = e.target.closest("[data-ren-toggle]");
      const aid = state.selectedAccountId;
      if (!item || !aid) return;
      const tid = item.dataset.renToggle;
      if (!state.renameSelection[aid]) state.renameSelection[aid] = new Set();
      if (state.renameSelection[aid].has(tid)) state.renameSelection[aid].delete(tid);
      else {
        state.renameSelection[aid].add(tid);
        $("ren-current-name").value = item.dataset.title || "";
        $("ren-thread-id").value = tid;
      }
      renderGroupLists();
    });

    $("ren-save-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      try {
        await api(`/api/accounts/${aid}/settings`, {
          method: "PUT",
          body: JSON.stringify({
            rename_enabled: $("ren-enabled-toggle").checked,
            rename_template: $("ren-new-title").value.split("\n")[0] || "",
            rename_delay_sec: Number($("ren-delay").value),
            rename_cooldown_sec: Number($("ren-cooldown").value),
            rename_cooldown_after: Number($("ren-cooldown-after").value),
          }),
        });
        toast("Saved Group Name Changer config.", "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("ren-apply-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      const manualTid = extractThreadId($("ren-thread-id").value);
      const selected = Array.from(state.renameSelection[aid] || []);
      const tid = manualTid || selected[0];
      const newTitle = ($("ren-new-title").value.split("\n")[0] || "").trim();
      if (!tid || !newTitle) return toast("Select a group (or enter Thread ID) and a new name.", "warning");
      try {
        const res = await api("/api/rename/apply", {
          method: "POST",
          body: JSON.stringify({ account_id: aid, thread_id: tid, new_title: newTitle, confirmed: true }),
        });
        toast(res.message, "success");
        $("ren-current-name").value = res.result.new_title;
        await loadGroups(aid, { silent: true });
        await loadRenameHistory();
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("ren-start-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return toast("Select an account first.", "warning");
      const manualTid = extractThreadId($("ren-thread-id").value);
      const tids = Array.from(new Set([...(state.renameSelection[aid] || []), ...(manualTid ? [manualTid] : [])]));
      try {
        const res = await api(`/api/accounts/${aid}/rename/start`, {
          method: "POST",
          body: JSON.stringify({
            thread_ids: tids,
            new_title: $("ren-new-title").value,
            delay_sec: Number($("ren-delay").value),
            cooldown_sec: Number($("ren-cooldown").value),
            cooldown_after: Number($("ren-cooldown-after").value),
            cycles: Number($("ren-cycles").value),
            confirmed: true,
          }),
        });
        toast(res.message, "success");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    $("ren-stop-btn").addEventListener("click", async () => {
      const aid = state.selectedAccountId;
      if (!aid) return;
      try {
        const res = await api(`/api/accounts/${aid}/rename/stop`, { method: "POST", body: JSON.stringify({}) });
        toast(res.message, "warning");
        await refreshAll();
      } catch (err) { toast(err.message, "error"); }
    });

    // ── Manage Account Config Form ───────────────────────────────────────────
    $("manage-edit-name-btn").addEventListener("click", () => state.selectedAccountId && handleAccountAction("edit", state.selectedAccountId));
    $("manage-reconnect-btn").addEventListener("click", () => state.selectedAccountId && handleAccountAction("reconnect", state.selectedAccountId));
    $("manage-disconnect-btn").addEventListener("click", () => state.selectedAccountId && handleAccountAction("disconnect", state.selectedAccountId));
    $("manage-reload-logs-btn").addEventListener("click", populateManageView);

    $("ms-fast-enabled").addEventListener("change", (e) => {
      $("ms-fast-section").classList.toggle("hidden", !e.target.checked);
    });

    $("manage-settings-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const aid = state.selectedAccountId;
      if (!aid) return;
      try {
        await api(`/api/accounts/${aid}/settings`, {
          method: "PUT",
          body: JSON.stringify({
            label: $("ms-label").value.trim(),
            message_delay_sec: Number($("ms-msg-delay").value),
            fast_message_delay_sec: Number($("ms-fast-delay").value),
            fast_message_cooldown_sec: Number($("ms-fast-cooldown").value),
            fast_cooldown_after_msgs: Number($("ms-fast-after").value),
            rename_delay_sec: Number($("ms-ren-delay").value),
            pause_duration_sec: Number($("ms-cooldown").value),
            pause_after_ops: Number($("ms-pause-after").value),
            tasks_enabled: $("ms-tasks-enabled").checked,
            fast_messaging_enabled: $("ms-fast-enabled").checked,
            rename_enabled: $("ms-ren-enabled").checked,
          }),
        });
        toast("Saved independent account settings.", "success");
        await refreshAll();
        await populateManageView();
      } catch (err) { toast(err.message, "error"); }
    });

    // ── Global Live Activity Console Controls ────────────────────────────────
    ["console-search", "console-acct-filter", "console-cat-filter", "console-level-filter"].forEach((id) => {
      $(id).addEventListener("input", renderConsole);
      $(id).addEventListener("change", renderConsole);
    });
    $("console-pause-btn").addEventListener("click", () => {
      state.ssePaused = !state.ssePaused;
      $("console-pause-btn").textContent = state.ssePaused ? "Resume" : "Pause";
      const p = $("console-sse-pill");
      p.textContent = state.ssePaused ? "Paused" : "● LIVE";
      p.className = state.ssePaused ? "pill paused" : "pill connected";
      if (!state.ssePaused) renderConsole();
    });
    $("console-clear-btn").addEventListener("click", () => {
      state.logs = [];
      state.seenLogIds.clear();
      renderConsole();
    });
    $("console-reload-btn").addEventListener("click", async () => {
      await loadInitialLogs();
      toast("Reloaded console logs from database.", "info");
    });
  }

  // ── Boot ───────────────────────────────────────────────────────────────────

  async function init() {
    bindEvents();
    const isAuth = document.body.dataset.authenticated === "true";
    if (!isAuth) return;
    await loadInitialLogs();
    await refreshAll();
    if (state.selectedAccountId) {
      await loadGroups(state.selectedAccountId, { silent: true });
      renderActiveAccountForms();
    }
    connectSSE();
    setInterval(() => {
      if (!document.hidden && document.body.dataset.authenticated === "true") {
        renderTaskStatuses();
      }
    }, 1000);
    state.pollTimer = setInterval(() => {
      if (!document.hidden && document.body.dataset.authenticated === "true") {
        refreshAll();
      }
    }, 5000);
  }

  document.addEventListener("DOMContentLoaded", init);
})();
