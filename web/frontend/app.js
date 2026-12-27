/* VitalSense 5 Clinical Web Dashboard SPA Controller */

(function (global) {
  "use strict";

  const SIDEBAR_PREF_KEY = "vs5_sidebar_collapsed_v2";
  const VIEW_TITLES = {
    monitor: "Live Monitor",
    patients: "Patients",
    history: "History",
    devices: "Devices",
    settings: "Settings",
  };

  const state = {
    user: null,
    activeView: "monitor",
    devices: [],
    selectedDeviceId: "",
    patients: [],
    patientSearch: "",
    activePatientId: "",
    latestVitals: {},
    latestStatus: null,
    _lastStatusKey: "",
    _lastVitalsKey: "",
    recordingActive: false,
    recordingSessionId: null,
    recordingStartedAtMs: 0,
    recordingFrozenMs: null,
    historyRows: [],
    historyTotal: 0,
    historyOffset: 0,
    historyLimit: 50,
    confirmCallback: null,
    socket: null,
    recTimer: null,
    toastTimer: null,
    renderer: null,
  };

  function $(id) {
    return document.getElementById(id);
  }

  function isMobileViewport() {
    return global.innerWidth < 1024;
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatMsTimer(totalMs) {
    const clamped = Math.max(0, Math.floor(totalMs));
    const ms = String(clamped % 1000).padStart(3, "0");
    const totalSec = Math.floor(clamped / 1000);
    const sec = String(totalSec % 60).padStart(2, "0");
    const totalMin = Math.floor(totalSec / 60);
    const min = String(totalMin % 60).padStart(2, "0");
    const hrs = String(Math.floor(totalMin / 60)).padStart(2, "0");
    return `${hrs}:${min}:${sec}.${ms}`;
  }

  function formatDurationHMS(totalMs) {
    const totalSec = Math.max(0, Math.floor(totalMs / 1000));
    const sec = String(totalSec % 60).padStart(2, "0");
    const totalMin = Math.floor(totalSec / 60);
    const min = String(totalMin % 60).padStart(2, "0");
    const hrs = String(Math.floor(totalMin / 60)).padStart(2, "0");
    return `${hrs}:${min}:${sec}`;
  }

  function formatDisplayTimestamp(isoStr) {
    if (!isoStr) return "--";
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return String(isoStr);
    return d.toLocaleString("id-ID", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }

  function formatNum(val, decimals = 0) {
    if (val === null || val === undefined || !Number.isFinite(Number(val))) return "--";
    return decimals > 0 ? Number(val).toFixed(decimals) : String(Math.round(Number(val)));
  }

  function showToast(msg, level = "info", durationMs = 2800) {
    const el = $("toast_banner");
    el.textContent = msg;
    el.className = "toast-banner " + level;
    el.classList.remove("hidden");
    if (state.toastTimer) global.clearTimeout(state.toastTimer);
    state.toastTimer = global.setTimeout(() => {
      el.classList.add("hidden");
    }, durationMs);
  }

  // ---------------- Sidebar & Profile Menu ----------------

  function getUserInitials(user) {
    const src = (user && (user.full_name || user.username)) || "OP";
    const parts = String(src).trim().split(/\s+/).filter(Boolean);
    if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase();
    return String(parts[0]).slice(0, 2).toUpperCase();
  }

  function applyStoredSidebarPref() {
    if (isMobileViewport()) {
      $("dashboard_screen").classList.remove("is-collapsed");
      return;
    }
    try {
      const collapsed = sessionStorage.getItem(SIDEBAR_PREF_KEY) === "1";
      $("dashboard_screen").classList.toggle("is-collapsed", collapsed);
    } catch (_e) {
      $("dashboard_screen").classList.remove("is-collapsed");
    }
  }

  function closeMobileDrawer() {
    $("dashboard_screen").classList.remove("is-drawer-open");
    $("sidebar_scrim").classList.add("hidden");
  }

  function toggleSidebar() {
    const shell = $("dashboard_screen");
    if (isMobileViewport()) {
      const willOpen = !shell.classList.contains("is-drawer-open");
      shell.classList.toggle("is-drawer-open", willOpen);
      $("sidebar_scrim").classList.toggle("hidden", !willOpen);
      return;
    }

    const willCollapse = !shell.classList.contains("is-collapsed");
    shell.classList.toggle("is-collapsed", willCollapse);
    try {
      sessionStorage.setItem(SIDEBAR_PREF_KEY, willCollapse ? "1" : "0");
    } catch (_e) {
      // ignore
    }
    if (state.activeView === "monitor" && state.renderer) {
      global.requestAnimationFrame(() => state.renderer.resize());
    }
  }

  function toggleProfileDropdown(forceOpen) {
    const menu = $("profile_dropdown");
    const btn = $("btn_profile_menu");
    const open = typeof forceOpen === "boolean" ? forceOpen : menu.classList.contains("hidden");
    menu.classList.toggle("hidden", !open);
    btn.setAttribute("aria-expanded", open ? "true" : "false");
  }

  // ---------------- Navigation ----------------

  function switchView(viewName) {
    const target = VIEW_TITLES[viewName] ? viewName : "monitor";
    state.activeView = target;
    $("lbl_page_title").textContent = VIEW_TITLES[target];

    Object.keys(VIEW_TITLES).forEach((name) => {
      const sec = $("view_" + name);
      if (sec) sec.classList.toggle("hidden", name !== target);
    });

    document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === target);
    });

    const contentEl = document.querySelector(".workspace-content");
    if (contentEl) {
      contentEl.classList.toggle("is-monitor-view", target === "monitor");
    }

    closeMobileDrawer();
    toggleProfileDropdown(false);

    if (target === "monitor" && state.renderer) {
      global.requestAnimationFrame(() => state.renderer.resize());
    } else if (target === "patients") {
      refreshPatients();
    } else if (target === "history") {
      loadHistoryView();
    } else if (target === "devices") {
      refreshDevices();
    } else if (target === "settings") {
      openSettingsView();
    }
  }

  // ---------------- Modal Controls ----------------

  function hideAllModals() {
    ["save_measurement_modal", "device_key_modal", "confirm_modal", "reset_pw_modal"].forEach((id) => {
      const el = $(id);
      if (el) el.classList.add("hidden");
    });
  }

  function openSaveModal() {
    hideAllModals();
    $("modal_scrim").classList.remove("hidden");
    $("save_measurement_modal").classList.remove("hidden");
    $("input_measurement_notes").focus();
  }

  function closeSaveModal(resumeTimer = false) {
    $("modal_scrim").classList.add("hidden");
    $("save_measurement_modal").classList.add("hidden");
    if (resumeTimer && state.recordingActive && state.recordingFrozenMs !== null) {
      state.recordingFrozenMs = null;
    }
  }

  function openDeviceKeyModal(deviceId, plaintextKey) {
    hideAllModals();
    $("device_key_target_id").textContent = deviceId || "";
    $("device_key_value").value = plaintextKey || "";
    $("modal_scrim").classList.remove("hidden");
    $("device_key_modal").classList.remove("hidden");
    $("device_key_value").focus();
    $("device_key_value").select();
  }

  function closeDeviceKeyModal() {
    $("device_key_value").value = "";
    $("modal_scrim").classList.add("hidden");
    $("device_key_modal").classList.add("hidden");
  }

  function openConfirmModal({ title, message, confirmLabel = "Confirm", danger = true, onConfirm }) {
    hideAllModals();
    $("confirm_modal_title").textContent = title || "Confirm Action";
    $("confirm_modal_message").textContent = message || "";
    const okBtn = $("btn_confirm_ok");
    okBtn.textContent = confirmLabel;
    okBtn.className = "btn " + (danger ? "btn--destructive" : "btn--primary");
    state.confirmCallback = typeof onConfirm === "function" ? onConfirm : null;
    $("modal_scrim").classList.remove("hidden");
    $("confirm_modal").classList.remove("hidden");
  }

  function closeConfirmModal() {
    state.confirmCallback = null;
    $("modal_scrim").classList.add("hidden");
    $("confirm_modal").classList.add("hidden");
  }

  function openResetPasswordModal(userId, username) {
    hideAllModals();
    $("reset_pw_user_id").value = userId;
    $("reset_pw_username").textContent = "@" + username;
    $("reset_pw_input").value = "";
    $("reset_pw_error").textContent = "";
    $("modal_scrim").classList.remove("hidden");
    $("reset_pw_modal").classList.remove("hidden");
    $("reset_pw_input").focus();
  }

  function closeResetPasswordModal() {
    $("reset_pw_input").value = "";
    $("reset_pw_error").textContent = "";
    $("modal_scrim").classList.add("hidden");
    $("reset_pw_modal").classList.add("hidden");
  }

  // ---------------- Screen Switching & Boot ----------------

  function showLoginScreen() {
    if (state.socket) {
      state.socket.close();
      state.socket = null;
    }
    if (state.renderer) state.renderer.stop();
    stopRecordingTimer();
    state.recordingActive = false;
    state.recordingSessionId = null;
    state.recordingFrozenMs = null;
    closeSaveModal();
    closeMobileDrawer();
    toggleProfileDropdown(false);
    $("dashboard_screen").classList.add("hidden");
    $("login_screen").classList.remove("hidden");
    $("login_password").value = "";
    $("login_error").textContent = "";
  }

  async function enterDashboard(user) {
    state.user = user;
    const roleLabel = user && user.role ? user.role.toUpperCase() : "OPERATOR";
    $("lbl_user_role").textContent = roleLabel;
    $("lbl_user_initials").textContent = getUserInitials(user);
    $("menu_user_name").textContent = user ? user.full_name : "--";
    $("menu_user_meta").textContent = user ? `@${user.username} · ${roleLabel}` : "--";

    const isAdmin = Boolean(user && user.role === "admin");
    $("tab_btn_users").classList.toggle("hidden", !isAdmin);
    $("tab_btn_weblab").classList.toggle("hidden", !isAdmin);
    $("device_register_panel").classList.toggle("hidden", !isAdmin);

    applyStoredSidebarPref();
    $("login_screen").classList.add("hidden");
    $("dashboard_screen").classList.remove("hidden");

    if (!state.renderer) {
      state.renderer = new global.VS5PPGCanvasRenderer($("ppg_canvas"));
    }
    state.renderer.resize();
    state.renderer.start();

    switchView("monitor");
    await Promise.all([refreshDevices(), refreshPatients()]);
  }

  // ---------------- Devices & Live WebSocket ----------------

  async function refreshDevices() {
    try {
      const devices = await global.VS5Api.listDevices();
      state.devices = Array.isArray(devices) ? devices : [];
      renderDeviceSelector();
      renderDevicesTable();
    } catch (_err) {
      // handled gracefully
    }
  }

  function renderDeviceSelector() {
    const sel = $("device_selector");
    const prev = state.selectedDeviceId;
    sel.innerHTML = "";

    if (state.devices.length === 0) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No devices registered";
      sel.appendChild(opt);
      state.selectedDeviceId = "";
      updateDeviceOfflineUI(false, null);
      connectSelectedDeviceSocket();
      return;
    }

    state.devices.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.device_id;
      opt.textContent = d.device_id;
      sel.appendChild(opt);
    });

    if (prev && state.devices.some((d) => d.device_id === prev)) {
      state.selectedDeviceId = prev;
    } else {
      const onlineDev = state.devices.find((d) => d.is_online);
      state.selectedDeviceId = (onlineDev || state.devices[0]).device_id;
    }
    sel.value = state.selectedDeviceId;

    const chosen = state.devices.find((d) => d.device_id === state.selectedDeviceId) || null;
    updateDeviceOfflineUI(Boolean(chosen && chosen.is_online), chosen);
    connectSelectedDeviceSocket();
  }

  function renderDevicesTable() {
    const countEl = $("lbl_devices_count");
    const tbody = $("devices_table_body");
    const isAdmin = Boolean(state.user && state.user.role === "admin");
    countEl.textContent = `${state.devices.length} ${state.devices.length === 1 ? "device" : "devices"}`;
    tbody.innerHTML = "";

    if (state.devices.length === 0) {
      tbody.innerHTML = '<tr><td colspan="8" class="cell-empty">No devices registered yet.</td></tr>';
      return;
    }

    state.devices.forEach((d) => {
      const isSelected = d.device_id === state.selectedDeviceId;
      const live = isSelected && state.latestStatus ? state.latestStatus : null;
      const isOnline = live ? Boolean(live.is_online !== false) : Boolean(d.is_online);
      const uartOk = live ? Boolean(live.uart_connected) : Boolean(d.uart_connected);
      const espOk = live ? Boolean(live.esp32_connected) : Boolean(d.esp32_connected);
      const batt = live && Number.isFinite(live.battery_pct)
        ? live.battery_pct
        : (Number.isFinite(d.battery_pct) ? d.battery_pct : null);
      const lastSeen = d.last_seen_at || d.updated_at || "";
      const keyBadge = d.has_api_key
        ? `<span class="badge badge--success tabular-nums">${escapeHtml(d.api_key_prefix || "Key set")}…</span>`
        : '<span class="badge badge--neutral">No Key</span>';

      const adminBtns = isAdmin
        ? `
          <button type="button" class="btn btn--secondary btn--sm" data-act="rotate">Rotate Key</button>
          <button type="button" class="btn btn--secondary btn--sm" data-act="rename">Rename</button>
          <button type="button" class="btn btn--destructive btn--sm" data-act="delete">Delete</button>
        `
        : "";

      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td class="num">${escapeHtml(d.device_id)}${d.label ? ` <span class="field-hint">(${escapeHtml(d.label)})</span>` : ""}</td>
        <td class="num">${escapeHtml(d.device_type)}</td>
        <td>
          <span class="badge ${isOnline ? "badge--success" : "badge--neutral"}">
            <span class="badge-dot" aria-hidden="true"></span>
            ${isOnline ? "Online" : "Offline"}
          </span>
        </td>
        <td>${keyBadge}</td>
        <td class="num">UART: ${uartOk ? "OK" : "Off"} · ESP32: ${espOk ? "OK" : "Off"}</td>
        <td class="num">${batt !== null ? `${batt}%` : "--%"}</td>
        <td class="num">${escapeHtml(formatDisplayTimestamp(lastSeen))}</td>
        <td>
          <div class="table-actions">
            <button type="button" class="btn btn--secondary btn--sm" data-act="monitor">
              ${isSelected ? "Active" : "Monitor"}
            </button>
            ${adminBtns}
          </div>
        </td>
      `;
      tr.querySelector('button[data-act="monitor"]').addEventListener("click", () => {
        state.selectedDeviceId = d.device_id;
        $("device_selector").value = d.device_id;
        updateDeviceOfflineUI(Boolean(d.is_online), d);
        connectSelectedDeviceSocket();
        switchView("monitor");
      });
      if (isAdmin) {
        tr.querySelector('button[data-act="rotate"]').addEventListener("click", () => {
          openConfirmModal({
            title: "Rotate Device API Key",
            message: `Rotating the API key for "${d.device_id}" immediately invalidates its previous key. Continue?`,
            confirmLabel: "Rotate Key",
            danger: true,
            onConfirm: async () => {
              const res = await global.VS5Api.rotateDeviceKey(d.device_id);
              await refreshDevices();
              if (res && res.api_key) {
                openDeviceKeyModal(d.device_id, res.api_key);
              }
            },
          });
        });
        tr.querySelector('button[data-act="rename"]').addEventListener("click", async () => {
          const nextLabel = global.prompt(`Display label for ${d.device_id}:`, d.label || d.device_id);
          if (nextLabel === null || !nextLabel.trim()) return;
          try {
            await global.VS5Api.renameDevice(d.device_id, nextLabel.trim());
            await refreshDevices();
            showToast("Device renamed", "success");
          } catch (err) {
            showToast(err.message || "Failed to rename device", "error");
          }
        });
        tr.querySelector('button[data-act="delete"]').addEventListener("click", () => {
          openConfirmModal({
            title: "Delete Device",
            message: `Remove device "${d.device_id}" and revoke its API key?`,
            confirmLabel: "Delete Device",
            danger: true,
            onConfirm: async () => {
              await global.VS5Api.deleteDevice(d.device_id);
              if (state.selectedDeviceId === d.device_id) {
                state.selectedDeviceId = "";
              }
              await refreshDevices();
              showToast(`Deleted ${d.device_id}`, "info");
            },
          });
        });
      }
      tbody.appendChild(tr);
    });
  }

  function connectSelectedDeviceSocket() {
    if (state.socket) {
      state.socket.close();
      state.socket = null;
    }
    if (state.renderer) state.renderer.clear();
    state.latestStatus = null;
    state._lastStatusKey = "";
    state._lastVitalsKey = "";
    resetVitalsDisplay();

    if (!state.selectedDeviceId) return;

    state.socket = new global.VS5DashboardSocket(state.selectedDeviceId, {
      onStateChange: (wsState) => {
        const cloudEl = $("cloud_indicator");
        const cloudTxt = $("lbl_cloud_status");
        const sysDot = $("sidebar_sys_dot");
        const sysTxt = $("lbl_sidebar_sys_status");
        if (wsState === "open") {
          cloudEl.className = "cloud-icon-btn online";
          cloudEl.title = "Server WebSocket: Connected";
          cloudTxt.textContent = "Online";
          sysDot.className = "sidebar-sys-dot online";
          sysTxt.textContent = "Systems operational";
        } else if (wsState === "connecting") {
          cloudEl.className = "cloud-icon-btn connecting";
          cloudEl.title = "Server WebSocket: Connecting";
          cloudTxt.textContent = "Connecting";
          sysDot.className = "sidebar-sys-dot connecting";
          sysTxt.textContent = "Connecting...";
        } else {
          cloudEl.className = "cloud-icon-btn offline";
          cloudEl.title = "Server WebSocket: Offline";
          cloudTxt.textContent = "Offline";
          sysDot.className = "sidebar-sys-dot neutral";
          sysTxt.textContent = "Disconnected";
        }
      },
      onMessage: handleWebSocketMessage,
    });
    state.socket.connect();
  }

  function handleWebSocketMessage(msg) {
    if (!msg) return;
    if (msg.type === "device_offline") {
      state.latestStatus = { is_online: false };
      state._lastStatusKey = "";
      state._lastVitalsKey = "";
      updateDeviceOfflineUI(false, null);
      resetVitalsDisplay();
      if (state.activeView === "devices") renderDevicesTable();
      return;
    }
    if (msg.type === "dashboard_update") {
      const st = msg.status || {};
      state.latestStatus = st;
      const statusKey = JSON.stringify([
        st.is_online !== false,
        Boolean(st.uart_connected),
        Boolean(st.esp32_connected),
        st.battery_pct,
        st.sensor_source,
        st.finger_detected,
      ]);
      if (statusKey !== state._lastStatusKey) {
        state._lastStatusKey = statusKey;
        updateDeviceOfflineUI(Boolean(st.is_online !== false), st);
      }
      if (msg.vitals) {
        const vitalsKey = JSON.stringify(msg.vitals);
        if (vitalsKey !== state._lastVitalsKey) {
          state._lastVitalsKey = vitalsKey;
          updateVitalsDisplay(msg.vitals);
        }
      }
      if (Array.isArray(msg.waveform) && msg.waveform.length > 0 && state.renderer) {
        state.renderer.appendSamples(msg.waveform);
      }
      if (state.activeView === "devices") renderDevicesTable();
    }
  }

  function updateDeviceOfflineUI(isOnline, statusObj) {
    const devBadge = $("lbl_device_badge");
    const devBadgeText = $("lbl_device_badge_text");
    const acqBadge = $("lbl_acq_status");
    const acqText = $("lbl_acq_status_text");
    const overlay = $("ppg_offline_overlay");
    const uartBadge = $("lbl_uart_badge");
    const battEl = $("lbl_battery_pct");
    const srcEl = $("lbl_source_status");
    const fingerEl = $("lbl_finger_status");

    if (isOnline) {
      devBadge.className = "device-inline-status online";
      devBadgeText.textContent = "Online";
      acqBadge.className = "badge badge--success";
      acqText.textContent = "Acquiring live";
      overlay.classList.add("hidden");
    } else {
      devBadge.className = "device-inline-status offline";
      devBadgeText.textContent = "Offline";
      acqBadge.className = "badge badge--neutral";
      acqText.textContent = "Device offline";
      overlay.classList.remove("hidden");
    }

    if (!statusObj || !isOnline) {
      uartBadge.textContent = "UART: Off";
      uartBadge.className = "device-inline-uart";
      battEl.textContent = statusObj && Number.isFinite(statusObj.battery_pct)
        ? `${statusObj.battery_pct}%`
        : "--%";
      srcEl.textContent = "Source: --";
      srcEl.className = "badge badge--neutral";
      fingerEl.textContent = "Finger: --";
      fingerEl.className = "badge badge--neutral";
      return;
    }

    if (statusObj.uart_connected) {
      uartBadge.textContent = "UART: OK";
      uartBadge.className = "device-inline-uart ok";
    } else if (statusObj.esp32_connected) {
      uartBadge.textContent = "UART: Off";
      uartBadge.className = "device-inline-uart warn";
    } else {
      uartBadge.textContent = "UART: Off";
      uartBadge.className = "device-inline-uart err";
    }

    battEl.textContent = Number.isFinite(statusObj.battery_pct) ? `${statusObj.battery_pct}%` : "--%";

    const src = (statusObj.sensor_source || "").toLowerCase();
    const srcLabel = src === "clip"
      ? "Clip"
      : src === "onboard"
        ? "On-Board"
        : (statusObj.sensor_source || "--");
    srcEl.textContent = `Source: ${srcLabel}`;
    srcEl.className = srcLabel !== "--" ? "badge badge--brand" : "badge badge--neutral";

    if (statusObj.finger_detected === true) {
      fingerEl.textContent = "Finger: Detected";
      fingerEl.className = "badge badge--success";
    } else if (statusObj.finger_detected === false) {
      fingerEl.textContent = "Finger: Not Detected";
      fingerEl.className = "badge badge--neutral";
    } else {
      fingerEl.textContent = "Finger: --";
      fingerEl.className = "badge badge--neutral";
    }
  }

  function resetVitalsDisplay() {
    state.latestVitals = {};
    state._lastVitalsKey = "";
    ["val_prv", "val_rr", "val_pi", "val_spo2", "val_bp_sys", "val_bp_dia", "val_pr"].forEach(
      (id) => {
        $(id).textContent = "--";
      }
    );
  }

  function updateVitalsDisplay(vitals) {
    state.latestVitals = Object.assign({}, vitals);
    $("val_prv").textContent = formatNum(vitals.prv_ms, 0);
    $("val_rr").textContent = formatNum(vitals.rr_brpm, 0);
    $("val_pi").textContent = formatNum(vitals.pi_percent, 2);
    $("val_spo2").textContent = formatNum(vitals.spo2_percent, 0);
    $("val_bp_sys").textContent = formatNum(vitals.bp_sys_mmhg, 0);
    $("val_bp_dia").textContent = formatNum(vitals.bp_dia_mmhg, 0);
    $("val_pr").textContent = formatNum(vitals.bpm, 0);
  }

  // ---------------- Patients ----------------

  function getActivePatient() {
    return state.patients.find((p) => p.id === state.activePatientId) || null;
  }

  function syncActivePatientUI() {
    const p = getActivePatient();
    $("lbl_active_patient").textContent = p ? p.name : "No Active Patient";
  }

  async function refreshPatients() {
    try {
      const list = await global.VS5Api.listPatients();
      state.patients = Array.isArray(list) ? list : [];
      if (state.activePatientId && !state.patients.some((p) => p.id === state.activePatientId)) {
        state.activePatientId = "";
      }
      if (!state.activePatientId && state.patients.length > 0) {
        state.activePatientId = state.patients[0].id;
      }
      syncActivePatientUI();
      renderPatientList();
    } catch (_err) {
      // handled
    }
  }

  function renderPatientList() {
    const container = $("patient_list");
    const countEl = $("lbl_patients_count");
    const q = state.patientSearch.trim().toLowerCase();

    const filtered = state.patients.filter((p) => {
      if (!q) return true;
      return (
        String(p.name || "").toLowerCase().includes(q) ||
        String(p.gender || "").toLowerCase().includes(q) ||
        String(p.age || "").includes(q)
      );
    });

    countEl.textContent = `${filtered.length} ${filtered.length === 1 ? "patient" : "patients"}`;
    container.innerHTML = "";

    if (filtered.length === 0) {
      container.innerHTML = `<div class="empty-state">${q ? "No matching patients found." : "No patients stored yet. Add one using the form."}</div>`;
      return;
    }

    filtered.forEach((p) => {
      const isSelected = p.id === state.activePatientId;
      const row = document.createElement("div");
      row.className = "patient-row" + (isSelected ? " selected" : "");
      row.innerHTML = `
        <div class="patient-row__main">
          <div class="patient-row__name-wrap">
            <span class="patient-row__name">${escapeHtml(p.name)}</span>
            ${isSelected ? '<span class="badge badge--brand">Active</span>' : ""}
          </div>
          <div class="patient-row__meta">${escapeHtml(p.gender)} · ${p.age} yr · ${p.height_cm} cm · ${p.weight_kg} kg</div>
        </div>
        <div class="patient-row__actions">
          <button type="button" class="btn btn--secondary btn--sm" data-action="edit">Edit</button>
        </div>
      `;
      row.addEventListener("click", (evt) => {
        if (evt.target.closest('button[data-action="edit"]')) {
          populatePatientForm(p);
          return;
        }
        if (state.recordingActive) {
          showToast("Cannot change patient while recording", "warning");
          return;
        }
        state.activePatientId = p.id;
        syncActivePatientUI();
        renderPatientList();
        showToast(`Active patient: ${p.name}`, "info");
      });
      container.appendChild(row);
    });
  }

  function populatePatientForm(patient) {
    if (!patient) {
      $("pat_edit_id").value = "";
      $("pat_name").value = "";
      $("pat_gender").value = "Male";
      $("pat_age").value = "";
      $("pat_height").value = "";
      $("pat_weight").value = "";
      $("btn_pat_delete").classList.add("hidden");
      $("patient_form_title").textContent = "Add New Patient";
    } else {
      const isAdmin = Boolean(state.user && state.user.role === "admin");
      $("pat_edit_id").value = patient.id;
      $("pat_name").value = patient.name;
      $("pat_gender").value = patient.gender;
      $("pat_age").value = patient.age;
      $("pat_height").value = patient.height_cm;
      $("pat_weight").value = patient.weight_kg;
      $("btn_pat_delete").classList.toggle("hidden", !isAdmin);
      $("patient_form_title").textContent = "Edit Patient";
    }
    $("pat_form_error").textContent = "";
  }

  // ---------------- Recording & Complete Recording Modal ----------------

  function setRecordingUI(active) {
    state.recordingActive = active;
    const btnRecord = $("btn_record");
    const btnCancel = $("btn_cancel");
    const badge = $("lbl_rec_badge");
    const badgeText = $("lbl_rec_badge_text");
    const timerEl = $("lbl_recording_timer");

    if (active) {
      const p = getActivePatient();
      badge.className = "badge badge--danger";
      badgeText.textContent = p ? `Recording: ${p.name}` : "Recording";
      btnCancel.classList.remove("hidden");
      btnRecord.textContent = "STOP & SAVE";
      btnRecord.classList.remove("btn--destructive");
      btnRecord.classList.add("btn--primary");
    } else {
      badge.className = "badge badge--neutral";
      badgeText.textContent = "Idle";
      btnCancel.classList.add("hidden");
      timerEl.textContent = "00:00:00.000";
      btnRecord.textContent = "RECORD";
      btnRecord.classList.remove("btn--primary");
      btnRecord.classList.add("btn--destructive");
    }
  }

  function startRecordingTimer() {
    stopRecordingTimer();
    state.recordingFrozenMs = null;
    state.recordingStartedAtMs = Date.now();
    $("lbl_recording_timer").textContent = "00:00:00.000";
    state.recTimer = global.setInterval(() => {
      if (state.recordingFrozenMs !== null) return;
      $("lbl_recording_timer").textContent = formatMsTimer(Date.now() - state.recordingStartedAtMs);
    }, 50);
  }

  function stopRecordingTimer() {
    if (state.recTimer) {
      global.clearInterval(state.recTimer);
      state.recTimer = null;
    }
  }

  async function onRecordButtonClick() {
    if (!state.recordingActive) {
      const activePatient = getActivePatient();
      if (!activePatient) {
        showToast("Select an active patient before recording", "warning");
        return;
      }
      if (!state.selectedDeviceId) {
        showToast("Select a device before recording", "warning");
        return;
      }
      try {
        const sess = await global.VS5Api.startSession(state.selectedDeviceId, activePatient.id);
        state.recordingSessionId = sess.id;
        setRecordingUI(true);
        startRecordingTimer();
        showToast(`Recording started for ${activePatient.name}`, "info");
      } catch (err) {
        showToast(err.message || "Failed to start recording", "error");
      }
      return;
    }

    // Freeze timer and open Complete Recording modal
    const frozenMs = Math.max(0, Date.now() - state.recordingStartedAtMs);
    state.recordingFrozenMs = frozenMs;
    $("lbl_recording_timer").textContent = formatMsTimer(frozenMs);

    const activePatient = getActivePatient();
    const pName = activePatient ? activePatient.name : "Active Patient";
    $("lbl_save_summary").textContent =
      `Patient: ${pName}  |  Device: ${state.selectedDeviceId}  |  Duration: ${formatDurationHMS(frozenMs)}`;

    const v = state.latestVitals || {};
    $("modal_snap_prv").textContent = v.prv_ms != null ? `${formatNum(v.prv_ms, 0)} ms` : "--";
    $("modal_snap_rr").textContent = v.rr_brpm != null ? `${formatNum(v.rr_brpm, 0)} brpm` : "--";
    $("modal_snap_pi").textContent = v.pi_percent != null ? `${formatNum(v.pi_percent, 2)}%` : "--";
    $("modal_snap_spo2").textContent = v.spo2_percent != null ? `${formatNum(v.spo2_percent, 0)}%` : "--";
    $("modal_snap_bp").textContent =
      v.bp_sys_mmhg != null && v.bp_dia_mmhg != null
        ? `${formatNum(v.bp_sys_mmhg, 0)}/${formatNum(v.bp_dia_mmhg, 0)}`
        : "--";
    $("modal_snap_pr").textContent = v.bpm != null ? `${formatNum(v.bpm, 0)} bpm` : "--";

    $("input_measurement_notes").value = "";
    openSaveModal();
  }

  async function onCancelRecording() {
    if (!state.recordingActive) return;
    try {
      if (state.recordingSessionId) {
        await global.VS5Api.cancelSession(state.recordingSessionId);
      }
    } catch (_err) {
      // still reset local UI state
    }
    stopRecordingTimer();
    state.recordingSessionId = null;
    state.recordingFrozenMs = null;
    setRecordingUI(false);
    showToast("Recording cancelled", "info");
  }

  async function onDiscardMeasurement() {
    closeSaveModal();
    try {
      if (state.recordingSessionId) {
        await global.VS5Api.cancelSession(state.recordingSessionId);
      }
    } catch (_err) {
      // ignore
    }
    stopRecordingTimer();
    state.recordingSessionId = null;
    state.recordingFrozenMs = null;
    setRecordingUI(false);
    showToast("Recording discarded", "info");
  }

  async function onSaveMeasurement() {
    const notes = $("input_measurement_notes").value.trim();
    const sessId = state.recordingSessionId;
    if (!sessId) {
      closeSaveModal();
      setRecordingUI(false);
      return;
    }
    const v = state.latestVitals || {};
    const waveformSamples = state.renderer ? state.renderer.getRecentSamples(1000) : [];
    const btn = $("btn_measurement_save");
    btn.disabled = true;
    try {
      await global.VS5Api.saveSessionSnapshot(sessId, {
        prv_ms: v.prv_ms ?? null,
        prv_mean_ms: v.prv_mean_ms ?? null,
        prv_sdnn_ms: v.prv_sdnn_ms ?? null,
        prv_pnn50_pct: v.prv_pnn50_pct ?? null,
        prv_lf_ms2: v.prv_lf_ms2 ?? null,
        prv_hf_ms2: v.prv_hf_ms2 ?? null,
        prv_lf_hf_ratio: v.prv_lf_hf_ratio ?? null,
        rr_brpm: v.rr_brpm ?? null,
        pi_percent: v.pi_percent ?? null,
        spo2_percent: v.spo2_percent ?? null,
        sbp_mmhg: v.bp_sys_mmhg ?? null,
        dbp_mmhg: v.bp_dia_mmhg ?? null,
        bpm: v.bpm ?? null,
        sqi: v.sqi ?? null,
        waveform_samples: waveformSamples,
        notes,
      });
      await global.VS5Api.finishSession(sessId, notes);
      closeSaveModal();
      stopRecordingTimer();
      state.recordingSessionId = null;
      state.recordingFrozenMs = null;
      setRecordingUI(false);
      showToast("Measurement saved", "success");
    } catch (err) {
      showToast(err.message || "Failed to save measurement", "error");
    } finally {
      btn.disabled = false;
    }
  }

  // ---------------- History & CSV Export ----------------

  async function loadHistoryView() {
    await Promise.all([refreshPatients(), refreshDevices()]);
    const patSel = $("hist_filter_patient");
    const prevPat = patSel.value;
    patSel.innerHTML = '<option value="">All Patients</option>';
    state.patients.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      patSel.appendChild(opt);
    });
    if (prevPat && state.patients.some((p) => p.id === prevPat)) {
      patSel.value = prevPat;
    }

    const devSel = $("hist_filter_device");
    const prevDev = devSel.value;
    devSel.innerHTML = '<option value="">All Devices</option>';
    state.devices.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.device_id;
      opt.textContent = `${d.device_id} (${d.device_type})`;
      devSel.appendChild(opt);
    });
    if (prevDev && state.devices.some((d) => d.device_id === prevDev)) {
      devSel.value = prevDev;
    }

    state.historyOffset = 0;
    await loadHistoryRows();
  }

  async function loadHistoryRows() {
    const tbody = $("history_table_body");
    tbody.innerHTML = '<tr><td colspan="10" class="cell-empty">Loading records...</td></tr>';
    try {
      const res = await global.VS5Api.listHistory({
        patient_id: $("hist_filter_patient").value,
        device_id: $("hist_filter_device").value,
        date_from: $("hist_filter_from").value,
        date_to: $("hist_filter_to").value,
        limit: state.historyLimit,
        offset: state.historyOffset,
      });
      const rows = Array.isArray(res && res.items) ? res.items : [];
      state.historyTotal = Number((res && res.total) || 0);
      state.historyRows = rows;
      renderHistoryTable(rows);
      updateHistoryPagination();
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="10" class="cell-empty">${escapeHtml(err.message)}</td></tr>`;
    }
  }

  function updateHistoryPagination() {
    const infoEl = $("lbl_history_page_info");
    const prevBtn = $("btn_history_prev");
    const nextBtn = $("btn_history_next");
    if (state.historyTotal === 0) {
      infoEl.textContent = "0 records";
      prevBtn.disabled = true;
      nextBtn.disabled = true;
      return;
    }
    const start = state.historyOffset + 1;
    const end = Math.min(state.historyTotal, state.historyOffset + state.historyRows.length);
    infoEl.textContent = `Showing ${start}-${end} of ${state.historyTotal} records`;
    prevBtn.disabled = state.historyOffset <= 0;
    nextBtn.disabled = end >= state.historyTotal;
  }

  function renderHistoryTable(rows) {
    const tbody = $("history_table_body");
    tbody.innerHTML = "";
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="10" class="cell-empty">No measurement records found.</td></tr>';
      return;
    }
    rows.forEach((r) => {
      const tr = document.createElement("tr");
      const bpStr =
        r.sbp_mmhg !== null && r.dbp_mmhg !== null ? `${r.sbp_mmhg}/${r.dbp_mmhg}` : "--";
      tr.innerHTML = `
        <td class="num">${escapeHtml(formatDisplayTimestamp(r.recorded_at))}</td>
        <td>${escapeHtml(r.patient_name)}</td>
        <td class="num">${escapeHtml(r.device_id)}</td>
        <td class="num">${formatNum(r.prv_ms, 1)}</td>
        <td class="num">${formatNum(r.rr_brpm, 1)}</td>
        <td class="num">${formatNum(r.pi_percent, 2)}</td>
        <td class="num">${formatNum(r.spo2_percent, 1)}</td>
        <td class="num">${escapeHtml(bpStr)}</td>
        <td class="num">${formatNum(r.bpm, 0)}</td>
        <td class="notes-cell">${escapeHtml(r.notes || "")}</td>
      `;
      tbody.appendChild(tr);
    });
  }

  function csvCell(val) {
    const str = val === null || val === undefined ? "" : String(val);
    if (/[",\r\n]/.test(str)) {
      return '"' + str.replace(/"/g, '""') + '"';
    }
    return str;
  }

  function exportHistoryCsv() {
    const headers = [
      "Date/Time",
      "Patient",
      "Device ID",
      "PRV RMSSD (ms)",
      "PRV Mean (ms)",
      "PRV SDNN (ms)",
      "PRV pNN50 (%)",
      "PRV LF (ms2)",
      "PRV HF (ms2)",
      "PRV LF/HF",
      "RR (brpm)",
      "PI (%)",
      "SpO2 (%)",
      "BP SYS (mmHg)",
      "BP DIA (mmHg)",
      "PR (bpm)",
      "SQI",
      "Notes",
    ];
    const lines = [headers.map(csvCell).join(",")];
    state.historyRows.forEach((r) => {
      lines.push(
        [
          formatDisplayTimestamp(r.recorded_at),
          r.patient_name,
          r.device_id,
          r.prv_ms ?? "",
          r.prv_mean_ms ?? "",
          r.prv_sdnn_ms ?? "",
          r.prv_pnn50_pct ?? "",
          r.prv_lf_ms2 ?? "",
          r.prv_hf_ms2 ?? "",
          r.prv_lf_hf_ratio ?? "",
          r.rr_brpm ?? "",
          r.pi_percent ?? "",
          r.spo2_percent ?? "",
          r.sbp_mmhg ?? "",
          r.dbp_mmhg ?? "",
          r.bpm ?? "",
          r.sqi ?? "",
          r.notes || "",
        ]
          .map(csvCell)
          .join(",")
      );
    });
    const blob = new Blob(["\uFEFF" + lines.join("\r\n")], {
      type: "text/csv;charset=utf-8;",
    });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `vitalsense5_history_${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  }

  // ---------------- Settings (Account, Admin Users, Web Lab Sync) ----------------

  function selectSettingsTab(tabName) {
    ["account", "users", "weblab"].forEach((t) => {
      const btn = $("tab_btn_" + t);
      const panel = $("tab_panel_" + t);
      const active = t === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
      panel.classList.toggle("hidden", !active);
    });
    if (tabName === "users") loadAdminUsers();
    if (tabName === "weblab") loadWebLabPanel();
  }

  function openSettingsView(initialTab = "account") {
    const u = state.user;
    $("acc_full_name").textContent = u ? u.full_name : "--";
    $("acc_meta").textContent = u ? `@${u.username}  ·  Role: ${u.role.toUpperCase()}` : "--";

    const isAdmin = Boolean(u && u.role === "admin");
    $("tab_btn_users").classList.toggle("hidden", !isAdmin);
    $("tab_btn_weblab").classList.toggle("hidden", !isAdmin);

    const nextTab = !isAdmin && initialTab !== "account" ? "account" : initialTab;
    selectSettingsTab(nextTab);
  }

  async function loadAdminUsers() {
    const listEl = $("admin_users_list");
    listEl.innerHTML = '<div class="empty-state">Loading users...</div>';
    try {
      const users = await global.VS5Api.listUsers();
      listEl.innerHTML = "";
      if (!users || users.length === 0) {
        listEl.innerHTML = '<div class="empty-state">No users found.</div>';
        return;
      }
      users.forEach((u) => {
        const isSelf = state.user && u.id === state.user.id;
        const row = document.createElement("div");
        row.className = "user-row";
        row.innerHTML = `
          <div>
            <div class="patient-row__name-wrap">
              <span class="patient-row__name">${escapeHtml(u.full_name)}</span>
              <span class="badge ${u.is_active ? "badge--success" : "badge--neutral"}">${u.is_active ? "Active" : "Inactive"}</span>
            </div>
            <div class="patient-row__meta">@${escapeHtml(u.username)} · ${u.role.toUpperCase()}</div>
          </div>
          <div class="table-actions">
            <button type="button" class="btn btn--sm btn--secondary" data-act="reset-pw">Reset Password</button>
            <button
              type="button"
              class="btn btn--sm ${u.is_active ? "btn--destructive" : "btn--secondary"}"
              data-act="toggle-active"
              ${isSelf ? "disabled" : ""}
            >${u.is_active ? "Deactivate" : "Activate"}</button>
          </div>
        `;
        const resetBtn = row.querySelector('button[data-act="reset-pw"]');
        if (resetBtn) {
          resetBtn.addEventListener("click", () => openResetPasswordModal(u.id, u.username));
        }
        const btn = row.querySelector('button[data-act="toggle-active"]');
        if (btn && !isSelf) {
          btn.addEventListener("click", async () => {
            btn.disabled = true;
            try {
              await global.VS5Api.setUserActive(u.id, !u.is_active);
              await loadAdminUsers();
              showToast(`Updated ${u.username}`, "success");
            } catch (err) {
              showToast(err.message || "Failed to update user", "error");
              btn.disabled = false;
            }
          });
        }
        listEl.appendChild(row);
      });
    } catch (err) {
      listEl.innerHTML = `<div class="field-error">${escapeHtml(err.message)}</div>`;
    }
  }

  async function loadWebLabPanel() {
    try {
      const [cfg, logs] = await Promise.all([
        global.VS5Api.getWebLabConfig(),
        global.VS5Api.listWebLabLogs(),
      ]);
      $("weblab_enabled").checked = Boolean(cfg.enabled);
      $("weblab_target_url").value = cfg.target_url || "";
      $("weblab_api_key").value = "";
      $("weblab_key_hint").textContent = cfg.api_key_configured
        ? `Stored key: ${cfg.api_key_masked} (leave blank to keep unchanged)`
        : "No API key stored yet.";
      $("weblab_status_msg").textContent = "";
      renderWebLabLogs(logs);
    } catch (err) {
      $("weblab_status_msg").textContent = err.message;
    }
  }

  function renderWebLabLogs(logs) {
    const tbody = $("weblab_logs_body");
    tbody.innerHTML = "";
    if (!logs || logs.length === 0) {
      tbody.innerHTML = '<tr><td colspan="7" class="cell-empty">No forwarding logs yet.</td></tr>';
      return;
    }
    logs.forEach((log) => {
      const tr = document.createElement("tr");
      const ok = log.status === "sent";
      const label = ok ? "Sent" : (log.status === "failed" ? "Failed" : String(log.status || "--"));
      tr.innerHTML = `
        <td class="num">${escapeHtml(formatDisplayTimestamp(log.created_at))}</td>
        <td class="num">${escapeHtml((log.session_id || "").slice(0, 8))}</td>
        <td class="url-cell" title="${escapeHtml(log.target_url || "")}">${escapeHtml(log.target_url || "")}</td>
        <td>
          <span class="badge ${ok ? "badge--success" : "badge--danger"}">${escapeHtml(label)}</span>
        </td>
        <td class="num">${log.http_status ?? "--"}</td>
        <td class="num">${log.attempt_count ?? 1}</td>
        <td>${!ok ? '<button type="button" class="btn btn--secondary btn--sm">Retry</button>' : ""}</td>
      `;
      const retryBtn = tr.querySelector("button");
      if (retryBtn) {
        retryBtn.addEventListener("click", async () => {
          retryBtn.disabled = true;
          try {
            await global.VS5Api.retryWebLabLog(log.id);
            await loadWebLabPanel();
            showToast("Retry dispatched", "info");
          } catch (err) {
            showToast(err.message || "Retry failed", "error");
            retryBtn.disabled = false;
          }
        });
      }
      tbody.appendChild(tr);
    });
  }

  async function handleLogout() {
    if (state.recordingActive) {
      showToast("Stop recording before logging out", "warning");
      return;
    }
    await global.VS5Api.logout();
    global.VS5Api.clearStoredToken();
    showLoginScreen();
  }

  // ---------------- Event Binding ----------------

  function bindEvents() {
    global.VS5Api.setUnauthorizedHandler(() => {
      showLoginScreen();
    });

    // Login Password Visibility Toggle
    $("btn_toggle_pw").addEventListener("click", () => {
      const pw = $("login_password");
      const btn = $("btn_toggle_pw");
      const show = pw.type === "password";
      pw.type = show ? "text" : "password";
      $("icon_pw_show").classList.toggle("hidden", show);
      $("icon_pw_hide").classList.toggle("hidden", !show);
      btn.setAttribute("aria-label", show ? "Hide password" : "Show password");
      btn.setAttribute("title", show ? "Hide password" : "Show password");
    });

    // Login Submit
    $("login_form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      $("login_error").textContent = "";
      const username = $("login_username").value.trim();
      const password = $("login_password").value;
      const remember = $("chk_remember_me").checked;
      const btn = $("btn_login");
      btn.disabled = true;
      try {
        const res = await global.VS5Api.login(username, password);
        global.VS5Api.setStoredToken(res.access_token, remember);
        await enterDashboard(res.user);
      } catch (err) {
        $("login_error").textContent = err.message || "Login failed";
      } finally {
        btn.disabled = false;
      }
    });

    // Sidebar & Navigation
    $("btn_sidebar_toggle").addEventListener("click", toggleSidebar);
    $("sidebar_scrim").addEventListener("click", closeMobileDrawer);
    document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    // Topbar Quick Controls & Profile Dropdown
    $("btn_quick_patient").addEventListener("click", () => switchView("patients"));
    $("btn_profile_menu").addEventListener("click", (evt) => {
      evt.stopPropagation();
      toggleProfileDropdown();
    });
    $("btn_menu_account").addEventListener("click", () => {
      switchView("settings");
      selectSettingsTab("account");
    });
    $("btn_top_logout").addEventListener("click", handleLogout);

    document.addEventListener("click", (evt) => {
      if (!evt.target.closest(".profile-menu-wrap")) {
        toggleProfileDropdown(false);
      }
    });

    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape") {
        toggleProfileDropdown(false);
        closeMobileDrawer();
        if (!$("save_measurement_modal").classList.contains("hidden")) {
          closeSaveModal(true);
        } else if (!$("device_key_modal").classList.contains("hidden")) {
          closeDeviceKeyModal();
        } else if (!$("confirm_modal").classList.contains("hidden")) {
          closeConfirmModal();
        } else if (!$("reset_pw_modal").classList.contains("hidden")) {
          closeResetPasswordModal();
        }
      }
    });

    global.addEventListener("beforeunload", (evt) => {
      if (state.recordingActive) {
        evt.preventDefault();
        evt.returnValue = "";
      }
    });

    // Device Picker & Refresh
    $("device_selector").addEventListener("change", () => {
      state.selectedDeviceId = $("device_selector").value;
      const chosen = state.devices.find((d) => d.device_id === state.selectedDeviceId) || null;
      updateDeviceOfflineUI(Boolean(chosen && chosen.is_online), chosen);
      connectSelectedDeviceSocket();
      if (state.activeView === "devices") renderDevicesTable();
    });
    $("btn_refresh_devices").addEventListener("click", refreshDevices);
    $("btn_devices_view_refresh").addEventListener("click", refreshDevices);

    $("register_device_form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      $("reg_dev_error").textContent = "";
      const devId = $("reg_dev_id").value.trim();
      const devType = $("reg_dev_type").value;
      const label = $("reg_dev_label").value.trim();
      try {
        const res = await global.VS5Api.registerDevice({
          device_id: devId,
          device_type: devType,
          label: label || devId,
          generate_api_key: true,
        });
        $("register_device_form").reset();
        await refreshDevices();
        if (res && res.api_key) {
          openDeviceKeyModal(res.device_id, res.api_key);
        } else {
          showToast(`Updated device ${res.device_id}`, "success");
        }
      } catch (err) {
        $("reg_dev_error").textContent = err.message || "Failed to register device";
      }
    });

    // Patients View
    $("patient_search").addEventListener("input", () => {
      state.patientSearch = $("patient_search").value;
      renderPatientList();
    });
    $("btn_pat_reset").addEventListener("click", () => populatePatientForm(null));
    $("btn_pat_delete").addEventListener("click", () => {
      const id = $("pat_edit_id").value;
      if (!id) return;
      if (state.recordingActive) {
        showToast("Cannot delete patient while recording", "warning");
        return;
      }
      const patName = $("pat_name").value.trim() || "this patient";
      openConfirmModal({
        title: "Delete Patient",
        message: `Deleting "${patName}" will permanently delete all associated measurement sessions and history. Continue?`,
        confirmLabel: "Delete Patient",
        danger: true,
        onConfirm: async () => {
          await global.VS5Api.deletePatient(id);
          populatePatientForm(null);
          await refreshPatients();
          showToast("Patient deleted", "info");
        },
      });
    });
    $("patient_form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      $("pat_form_error").textContent = "";
      const editId = $("pat_edit_id").value;
      const payload = {
        name: $("pat_name").value.trim(),
        gender: $("pat_gender").value,
        age: Number($("pat_age").value),
        height_cm: Number($("pat_height").value),
        weight_kg: Number($("pat_weight").value),
      };
      try {
        const saved = editId
          ? await global.VS5Api.updatePatient(editId, payload)
          : await global.VS5Api.createPatient(payload);
        state.activePatientId = saved.id;
        populatePatientForm(null);
        await refreshPatients();
        showToast(`Saved ${saved.name}`, "success");
      } catch (err) {
        $("pat_form_error").textContent = err.message;
      }
    });

    // Recording & Complete Recording Modal
    $("btn_record").addEventListener("click", onRecordButtonClick);
    $("btn_cancel").addEventListener("click", onCancelRecording);
    $("btn_close_save_modal").addEventListener("click", () => closeSaveModal(true));
    $("btn_measurement_discard").addEventListener("click", onDiscardMeasurement);
    $("btn_measurement_save").addEventListener("click", onSaveMeasurement);

    // Device Key Modal
    $("btn_close_key_modal").addEventListener("click", closeDeviceKeyModal);
    $("btn_done_key_modal").addEventListener("click", closeDeviceKeyModal);
    $("btn_copy_device_key").addEventListener("click", async () => {
      const val = $("device_key_value").value;
      try {
        await navigator.clipboard.writeText(val);
        showToast("API key copied", "success");
      } catch (_e) {
        $("device_key_value").select();
        showToast("Press Ctrl+C to copy", "info");
      }
    });

    // Confirmation Modal
    $("btn_close_confirm_modal").addEventListener("click", closeConfirmModal);
    $("btn_confirm_cancel").addEventListener("click", closeConfirmModal);
    $("btn_confirm_ok").addEventListener("click", async () => {
      const cb = state.confirmCallback;
      closeConfirmModal();
      if (!cb) return;
      try {
        await cb();
      } catch (err) {
        showToast(err.message || "Action failed", "error");
      }
    });

    // Admin Reset Password Modal
    $("btn_close_reset_pw_modal").addEventListener("click", closeResetPasswordModal);
    $("btn_reset_pw_cancel").addEventListener("click", closeResetPasswordModal);
    $("reset_pw_form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      $("reset_pw_error").textContent = "";
      const uid = $("reset_pw_user_id").value;
      const newPw = $("reset_pw_input").value;
      try {
        await global.VS5Api.resetUserPassword(uid, newPw);
        closeResetPasswordModal();
        showToast("Password reset", "success");
      } catch (err) {
        $("reset_pw_error").textContent = err.message || "Failed to reset password";
      }
    });

    // History View
    ["hist_filter_patient", "hist_filter_device", "hist_filter_from", "hist_filter_to"].forEach((id) => {
      $(id).addEventListener("change", () => {
        state.historyOffset = 0;
        loadHistoryRows();
      });
    });
    $("btn_refresh_history").addEventListener("click", loadHistoryRows);
    $("btn_history_prev").addEventListener("click", () => {
      state.historyOffset = Math.max(0, state.historyOffset - state.historyLimit);
      loadHistoryRows();
    });
    $("btn_history_next").addEventListener("click", () => {
      if (state.historyOffset + state.historyLimit < state.historyTotal) {
        state.historyOffset += state.historyLimit;
        loadHistoryRows();
      }
    });
    $("btn_export_csv").addEventListener("click", exportHistoryCsv);

    // Settings View
    ["account", "users", "weblab"].forEach((t) => {
      $("tab_btn_" + t).addEventListener("click", () => selectSettingsTab(t));
    });
    $("btn_logout").addEventListener("click", handleLogout);

    $("change_password_form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      const msgEl = $("change_pw_msg");
      msgEl.textContent = "";
      const curPw = $("pw_current").value;
      const newPw = $("pw_new").value;
      const confPw = $("pw_confirm").value;
      if (newPw !== confPw) {
        msgEl.textContent = "New passwords do not match.";
        return;
      }
      try {
        await global.VS5Api.changePassword(curPw, newPw);
        $("change_password_form").reset();
        showToast("Password updated", "success");
      } catch (err) {
        msgEl.textContent = err.message || "Failed to update password";
      }
    });

    $("add_user_form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      $("add_user_error").textContent = "";
      try {
        await global.VS5Api.createUser({
          username: $("new_user_username").value.trim(),
          full_name: $("new_user_fullname").value.trim(),
          password: $("new_user_password").value,
          role: $("new_user_role").value,
        });
        $("add_user_form").reset();
        await loadAdminUsers();
        showToast("User created", "success");
      } catch (err) {
        $("add_user_error").textContent = err.message;
      }
    });

    $("weblab_form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      try {
        const saved = await global.VS5Api.updateWebLabConfig({
          enabled: $("weblab_enabled").checked,
          target_url: $("weblab_target_url").value.trim(),
          api_key: $("weblab_api_key").value,
        });
        $("weblab_api_key").value = "";
        $("weblab_key_hint").textContent = saved && saved.api_key_configured
          ? `Stored key: ${saved.api_key_masked} (leave blank to keep unchanged)`
          : "No API key stored yet.";
        $("weblab_status_msg").textContent = "Configuration saved.";
        showToast("Web Lab config saved", "success");
      } catch (err) {
        $("weblab_status_msg").textContent = err.message;
      }
    });

    global.addEventListener("resize", () => {
      if (!isMobileViewport()) closeMobileDrawer();
    });
  }

  async function init() {
    bindEvents();
    const token = global.VS5Api.getStoredToken();
    if (!token) {
      showLoginScreen();
      return;
    }
    try {
      const user = await global.VS5Api.me();
      await enterDashboard(user);
    } catch (_err) {
      global.VS5Api.clearStoredToken();
      showLoginScreen();
    }
  }

  global.addEventListener("DOMContentLoaded", init);
})(window);
