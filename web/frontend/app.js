/* VitalSense5 Web Dashboard SPA Controller */

(function (global) {
  "use strict";

  const WEEKDAYS_ID = ["Min", "Sen", "Sel", "Rab", "Kam", "Jum", "Sab"];

  const state = {
    user: null,
    devices: [],
    selectedDeviceId: "",
    patients: [],
    activePatientId: "",
    latestVitals: {},
    latestStatus: null,
    recordingActive: false,
    recordingSessionId: null,
    recordingStartedAtMs: 0,
    recordingFrozenMs: null,
    historyRows: [],
    socket: null,
    clockTimer: null,
    recTimer: null,
    toastTimer: null,
    renderer: null,
  };

  function $(id) {
    return document.getElementById(id);
  }

  function formatIdClock(date) {
    const dd = String(date.getDate()).padStart(2, "0");
    const mm = String(date.getMonth() + 1).padStart(2, "0");
    const day = WEEKDAYS_ID[date.getDay()];
    const hh = String(date.getHours()).padStart(2, "0");
    const min = String(date.getMinutes()).padStart(2, "0");
    return `${dd}/${mm} ${day} ${hh}:${min}`;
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

  function openModal(modalId) {
    $("modal_scrim").classList.remove("hidden");
    ["save_measurement_modal", "patient_modal", "history_modal", "settings_modal"].forEach((id) => {
      $(id).classList.toggle("hidden", id !== modalId);
    });
  }

  function closeModals() {
    $("modal_scrim").classList.add("hidden");
    ["save_measurement_modal", "patient_modal", "history_modal", "settings_modal"].forEach((id) => {
      $(id).classList.add("hidden");
    });
  }

  // ---------------- Screen Switching & Boot ----------------

  function showLoginScreen() {
    if (state.socket) {
      state.socket.close();
      state.socket = null;
    }
    if (state.renderer) state.renderer.stop();
    closeModals();
    $("dashboard_screen").classList.add("hidden");
    $("login_screen").classList.remove("hidden");
    $("login_password").value = "";
    $("login_error").textContent = "";
  }

  async function enterDashboard(user) {
    state.user = user;
    $("login_screen").classList.add("hidden");
    $("dashboard_screen").classList.remove("hidden");

    if (!state.renderer) {
      state.renderer = new global.VS5PPGCanvasRenderer($("ppg_canvas"));
    }
    state.renderer.resize();
    state.renderer.start();

    updateClock();
    if (!state.clockTimer) {
      state.clockTimer = global.setInterval(updateClock, 1000);
    }

    await Promise.all([refreshDevices(), refreshPatients()]);
  }

  function updateClock() {
    $("lbl_datetime").textContent = formatIdClock(new Date());
  }

  // ---------------- Devices & Live WebSocket ----------------

  async function refreshDevices() {
    try {
      const devices = await global.VS5Api.listDevices();
      state.devices = Array.isArray(devices) ? devices : [];
      renderDeviceSelector();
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
      const stateTxt = d.is_online ? "ONLINE" : "OFFLINE";
      opt.textContent = `${d.device_id} (${d.device_type}) - ${stateTxt}`;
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

  function connectSelectedDeviceSocket() {
    if (state.socket) {
      state.socket.close();
      state.socket = null;
    }
    if (state.renderer) state.renderer.clear();
    resetVitalsDisplay();

    if (!state.selectedDeviceId) return;

    state.socket = new global.VS5DashboardSocket(state.selectedDeviceId, {
      onStateChange: (wsState) => {
        const badge = $("cloud_indicator");
        const txt = $("lbl_cloud_status");
        if (wsState === "open") {
          badge.classList.remove("offline");
          badge.classList.add("online");
          txt.textContent = "Online";
        } else {
          badge.classList.remove("online");
          badge.classList.add("offline");
          txt.textContent = wsState === "connecting" ? "Connecting..." : "Offline";
        }
      },
      onMessage: handleWebSocketMessage,
    });
    state.socket.connect();
  }

  function handleWebSocketMessage(msg) {
    if (!msg) return;
    if (msg.type === "device_offline") {
      updateDeviceOfflineUI(false, null);
      resetVitalsDisplay();
      return;
    }
    if (msg.type === "dashboard_update") {
      const st = msg.status || {};
      state.latestStatus = st;
      updateDeviceOfflineUI(Boolean(st.is_online !== false), st);
      if (msg.vitals) {
        updateVitalsDisplay(msg.vitals);
      }
      if (Array.isArray(msg.waveform) && msg.waveform.length > 0 && state.renderer) {
        state.renderer.appendSamples(msg.waveform);
      }
    }
  }

  function updateDeviceOfflineUI(isOnline, statusObj) {
    const pill = $("lbl_device_badge");
    const overlay = $("ppg_offline_overlay");
    const hwEl = $("lbl_hw_status");
    const battEl = $("lbl_battery_pct");

    if (isOnline) {
      pill.textContent = "ONLINE";
      pill.className = "device-status-pill online";
      overlay.classList.add("hidden");
    } else {
      pill.textContent = "OFFLINE";
      pill.className = "device-status-pill offline";
      overlay.classList.remove("hidden");
    }

    if (!statusObj || !isOnline) {
      hwEl.textContent = "Disconnected:  UART\nDisconnected: ESP32";
      hwEl.classList.add("disconnected");
      battEl.textContent = statusObj && Number.isFinite(statusObj.battery_pct)
        ? `${statusObj.battery_pct}%`
        : "--%";
      $("lbl_source_status").textContent = "Source: --";
      $("lbl_finger_status").textContent = "Finger: --";
      return;
    }

    const uartLine = statusObj.uart_connected ? "Connected:  UART" : "Disconnected:  UART";
    const espLine = statusObj.esp32_connected ? "Connected: ESP32" : "Disconnected: ESP32";
    hwEl.textContent = `${uartLine}\n${espLine}`;
    hwEl.classList.toggle("disconnected", !statusObj.esp32_connected);

    battEl.textContent = Number.isFinite(statusObj.battery_pct) ? `${statusObj.battery_pct}%` : "--%";

    const src = (statusObj.sensor_source || "").toLowerCase();
    const srcLabel = src === "clip" ? "Finger Clip" : src === "onboard" ? "On-Board" : (statusObj.sensor_source || "--");
    $("lbl_source_status").textContent = `Source: ${srcLabel}`;
    if (statusObj.finger_detected === false) {
      $("lbl_finger_status").textContent = "Finger: Off";
    } else if (statusObj.finger_detected === true) {
      $("lbl_finger_status").textContent = "Finger: On";
    } else {
      $("lbl_finger_status").textContent = "Finger: --";
    }
  }

  function resetVitalsDisplay() {
    state.latestVitals = {};
    ["val_prv", "val_rr", "val_pi", "val_spo2", "val_bp_sys", "val_bp_dia", "val_pr"].forEach(
      (id) => {
        $(id).textContent = "--";
      }
    );
  }

  function formatNum(val, decimals = 0) {
    if (val === null || val === undefined || !Number.isFinite(Number(val))) return "--";
    return decimals > 0 ? Number(val).toFixed(decimals) : String(Math.round(Number(val)));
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
      renderPatientModalList();
    } catch (_err) {
      // handled
    }
  }

  function renderPatientModalList() {
    const container = $("patient_list");
    container.innerHTML = "";
    if (state.patients.length === 0) {
      container.innerHTML = '<div class="patient-item__meta">No patients stored yet.</div>';
      return;
    }

    state.patients.forEach((p) => {
      const row = document.createElement("div");
      row.className = "patient-item" + (p.id === state.activePatientId ? " selected" : "");
      row.innerHTML = `
        <div>
          <div class="patient-item__name">${escapeHtml(p.name)}</div>
          <div class="patient-item__meta">${escapeHtml(p.gender)} · ${p.age} yr · ${p.height_cm} cm · ${p.weight_kg} kg</div>
        </div>
        <button type="button" class="action-btn action-btn--sm">EDIT</button>
      `;
      row.addEventListener("click", (evt) => {
        if (evt.target.tagName === "BUTTON") {
          populatePatientForm(p);
          return;
        }
        if (state.recordingActive) {
          showToast("Cannot change patient while recording", "warning");
          return;
        }
        state.activePatientId = p.id;
        syncActivePatientUI();
        renderPatientModalList();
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
      $("pat_edit_id").value = patient.id;
      $("pat_name").value = patient.name;
      $("pat_gender").value = patient.gender;
      $("pat_age").value = patient.age;
      $("pat_height").value = patient.height_cm;
      $("pat_weight").value = patient.weight_kg;
      $("btn_pat_delete").classList.remove("hidden");
      $("patient_form_title").textContent = "Edit Patient";
    }
    $("pat_form_error").textContent = "";
  }

  // ---------------- Recording & Save Notes Flow ----------------

  function setRecordingFooterUI(active) {
    state.recordingActive = active;
    const btnRecord = $("btn_record");
    const btnCancel = $("btn_cancel");
    const btnHistory = $("btn_history");
    const timerEl = $("lbl_recording_timer");

    if (active) {
      btnHistory.classList.add("hidden");
      btnCancel.classList.remove("hidden");
      timerEl.classList.remove("hidden");
      btnRecord.textContent = "RECORDING...";
      btnRecord.classList.remove("action-btn--danger");
      btnRecord.classList.add("action-btn--success");
    } else {
      btnCancel.classList.add("hidden");
      btnHistory.classList.remove("hidden");
      timerEl.classList.add("hidden");
      timerEl.textContent = "00:00:00.000";
      btnRecord.textContent = "RECORD";
      btnRecord.classList.remove("action-btn--success");
      btnRecord.classList.add("action-btn--danger");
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
        showToast("No active patient selected", "warning");
        return;
      }
      if (!state.selectedDeviceId) {
        showToast("No device selected", "warning");
        return;
      }
      try {
        const sess = await global.VS5Api.startSession(state.selectedDeviceId, activePatient.id);
        state.recordingSessionId = sess.id;
        setRecordingFooterUI(true);
        startRecordingTimer();
        showToast(`Recording started for ${activePatient.name}`, "info");
      } catch (err) {
        showToast(err.message || "Failed to start recording", "error");
      }
      return;
    }

    // Freeze timer immediately and open Notes dialog
    const frozenMs = Math.max(0, Date.now() - state.recordingStartedAtMs);
    state.recordingFrozenMs = frozenMs;
    $("lbl_recording_timer").textContent = formatMsTimer(frozenMs);

    const activePatient = getActivePatient();
    const pName = activePatient ? activePatient.name : "Active Patient";
    $("lbl_save_summary").textContent =
      `Patient: ${pName}  |  Device: ${state.selectedDeviceId}  |  Duration: ${formatDurationHMS(frozenMs)}`;
    $("input_measurement_notes").value = "";
    openModal("save_measurement_modal");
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
    setRecordingFooterUI(false);
    showToast("Recording cancelled", "info");
  }

  async function onDiscardMeasurement() {
    closeModals();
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
    setRecordingFooterUI(false);
    showToast("Recording discarded", "info");
  }

  async function onSaveMeasurement() {
    const notes = $("input_measurement_notes").value.trim();
    const sessId = state.recordingSessionId;
    if (!sessId) {
      closeModals();
      setRecordingFooterUI(false);
      return;
    }
    const v = state.latestVitals || {};
    const waveformSamples = state.renderer ? state.renderer.getRecentSamples(1000) : [];
    try {
      await global.VS5Api.saveSessionSnapshot(sessId, {
        prv_ms: v.prv_ms ?? null,
        rr_brpm: v.rr_brpm ?? null,
        pi_percent: v.pi_percent ?? null,
        spo2_percent: v.spo2_percent ?? null,
        sbp_mmhg: v.bp_sys_mmhg ?? null,
        dbp_mmhg: v.bp_dia_mmhg ?? null,
        bpm: v.bpm ?? null,
        waveform_samples: waveformSamples,
        notes,
      });
      await global.VS5Api.finishSession(sessId, notes);
      closeModals();
      stopRecordingTimer();
      state.recordingSessionId = null;
      state.recordingFrozenMs = null;
      setRecordingFooterUI(false);
      showToast("Measurement saved", "success");
    } catch (err) {
      showToast(err.message || "Failed to save measurement", "error");
    }
  }

  // ---------------- History & CSV Export ----------------

  async function openHistoryModal() {
    await Promise.all([refreshPatients(), refreshDevices()]);
    const patSel = $("hist_filter_patient");
    patSel.innerHTML = '<option value="">All Patients</option>';
    state.patients.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      patSel.appendChild(opt);
    });

    const devSel = $("hist_filter_device");
    devSel.innerHTML = '<option value="">All Devices</option>';
    state.devices.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.device_id;
      opt.textContent = `${d.device_id} (${d.device_type})`;
      devSel.appendChild(opt);
    });

    openModal("history_modal");
    await loadHistoryRows();
  }

  async function loadHistoryRows() {
    const tbody = $("history_table_body");
    tbody.innerHTML = '<tr><td colspan="10">Loading...</td></tr>';
    try {
      const sessions = await global.VS5Api.listSessions({
        patient_id: $("hist_filter_patient").value,
        device_id: $("hist_filter_device").value,
      });
      const patMap = new Map(state.patients.map((p) => [p.id, p.name]));
      const rows = [];

      const measLists = await Promise.all(
        sessions.slice(0, 60).map((s) =>
          global.VS5Api.listSessionMeasurements(s.id).catch(() => [])
        )
      );

      sessions.slice(0, 60).forEach((s, idx) => {
        const measList = measLists[idx] || [];
        const patName = patMap.get(s.patient_id) || s.patient_id;
        if (measList.length === 0) {
          rows.push({
            recorded_at: s.finished_at || s.started_at,
            patient_name: patName,
            device_id: s.device_id,
            prv_ms: null,
            rr_brpm: null,
            pi_percent: null,
            spo2_percent: null,
            sbp_mmhg: null,
            dbp_mmhg: null,
            bpm: null,
            notes: s.notes || `[${s.status}]`,
          });
        } else {
          measList.forEach((m) => {
            rows.push({
              recorded_at: m.recorded_at || s.started_at,
              patient_name: patName,
              device_id: m.device_id || s.device_id,
              prv_ms: m.prv_ms,
              rr_brpm: m.rr_brpm,
              pi_percent: m.pi_percent,
              spo2_percent: m.spo2_percent,
              sbp_mmhg: m.sbp_mmhg,
              dbp_mmhg: m.dbp_mmhg,
              bpm: m.bpm,
              notes: m.notes || s.notes || "",
            });
          });
        }
      });

      state.historyRows = rows;
      renderHistoryTable(rows);
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="10">${escapeHtml(err.message)}</td></tr>`;
    }
  }

  function renderHistoryTable(rows) {
    const tbody = $("history_table_body");
    tbody.innerHTML = "";
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="10">No measurement records found.</td></tr>';
      return;
    }
    rows.forEach((r) => {
      const tr = document.createElement("tr");
      const bpStr =
        r.sbp_mmhg !== null && r.dbp_mmhg !== null ? `${r.sbp_mmhg}/${r.dbp_mmhg}` : "--";
      tr.innerHTML = `
        <td>${escapeHtml(formatDisplayTimestamp(r.recorded_at))}</td>
        <td>${escapeHtml(r.patient_name)}</td>
        <td>${escapeHtml(r.device_id)}</td>
        <td>${formatNum(r.prv_ms, 1)}</td>
        <td>${formatNum(r.rr_brpm, 1)}</td>
        <td>${formatNum(r.pi_percent, 2)}</td>
        <td>${formatNum(r.spo2_percent, 1)}</td>
        <td>${escapeHtml(bpStr)}</td>
        <td>${formatNum(r.bpm, 0)}</td>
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
      "PRV (ms)",
      "RR (brpm)",
      "PI (%)",
      "SpO2 (%)",
      "BP SYS (mmHg)",
      "BP DIA (mmHg)",
      "PR (bpm)",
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
          r.rr_brpm ?? "",
          r.pi_percent ?? "",
          r.spo2_percent ?? "",
          r.sbp_mmhg ?? "",
          r.dbp_mmhg ?? "",
          r.bpm ?? "",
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

  // ---------------- Settings (Account, Admin Users, Web Lab) ----------------

  function selectSettingsTab(tabName) {
    ["account", "users", "weblab"].forEach((t) => {
      $("tab_btn_" + t).classList.toggle("active", t === tabName);
      $("tab_panel_" + t).classList.toggle("hidden", t !== tabName);
    });
    if (tabName === "users") loadAdminUsers();
    if (tabName === "weblab") loadWebLabPanel();
  }

  function openSettingsModal() {
    const u = state.user;
    $("acc_full_name").textContent = u ? u.full_name : "--";
    $("acc_meta").textContent = u ? `@${u.username}  ·  Role: ${u.role.toUpperCase()}` : "--";

    const isAdmin = Boolean(u && u.role === "admin");
    $("tab_btn_users").classList.toggle("hidden", !isAdmin);
    $("tab_btn_weblab").classList.toggle("hidden", !isAdmin);

    selectSettingsTab("account");
    openModal("settings_modal");
  }

  async function loadAdminUsers() {
    const listEl = $("admin_users_list");
    listEl.innerHTML = '<div class="patient-item__meta">Loading users...</div>';
    try {
      const users = await global.VS5Api.listUsers();
      listEl.innerHTML = "";
      users.forEach((u) => {
        const isSelf = state.user && u.id === state.user.id;
        const row = document.createElement("div");
        row.className = "patient-item";
        row.innerHTML = `
          <div>
            <div class="patient-item__name">${escapeHtml(u.full_name)}</div>
            <div class="patient-item__meta">@${escapeHtml(u.username)} · ${u.role.toUpperCase()} · ${u.is_active ? "Active" : "Inactive"}</div>
          </div>
          <button
            type="button"
            class="action-btn action-btn--sm ${u.is_active ? "action-btn--danger" : "action-btn--success"}"
            ${isSelf ? "disabled" : ""}
          >${u.is_active ? "Deactivate" : "Activate"}</button>
        `;
        const btn = row.querySelector("button");
        if (btn && !isSelf) {
          btn.addEventListener("click", async () => {
            await global.VS5Api.setUserActive(u.id, !u.is_active);
            await loadAdminUsers();
          });
        }
        listEl.appendChild(row);
      });
    } catch (err) {
      listEl.innerHTML = `<div class="error-msg">${escapeHtml(err.message)}</div>`;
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
      $("weblab_api_key").value = cfg.api_key || "";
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
      tbody.innerHTML = '<tr><td colspan="7">No forwarding logs yet.</td></tr>';
      return;
    }
    logs.forEach((log) => {
      const tr = document.createElement("tr");
      const ok = log.status === "sent";
      tr.innerHTML = `
        <td>${escapeHtml(formatDisplayTimestamp(log.created_at))}</td>
        <td>${escapeHtml((log.session_id || "").slice(0, 8))}</td>
        <td>${escapeHtml(log.target_url || "")}</td>
        <td><span class="badge ${ok ? "badge--ok" : "badge--fail"}">${escapeHtml(log.status)}</span></td>
        <td>${log.http_status ?? "--"}</td>
        <td>${log.attempt_count ?? 1}</td>
        <td>${!ok ? '<button type="button" class="action-btn action-btn--sm">RETRY</button>' : ""}</td>
      `;
      const retryBtn = tr.querySelector("button");
      if (retryBtn) {
        retryBtn.addEventListener("click", async () => {
          retryBtn.disabled = true;
          await global.VS5Api.retryWebLabLog(log.id);
          await loadWebLabPanel();
        });
      }
      tbody.appendChild(tr);
    });
  }

  // ---------------- Utilities & Event Binding ----------------

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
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

  function bindEvents() {
    global.VS5Api.setUnauthorizedHandler(() => {
      showLoginScreen();
    });

    $("btn_toggle_pw").addEventListener("click", () => {
      const pw = $("login_password");
      const btn = $("btn_toggle_pw");
      const show = pw.type === "password";
      pw.type = show ? "text" : "password";
      btn.textContent = show ? "HIDE" : "SHOW";
      btn.classList.toggle("active", show);
    });

    $("login_form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      $("login_error").textContent = "";
      const username = $("login_username").value.trim();
      const password = $("login_password").value;
      const remember = $("chk_remember_me").checked;
      try {
        const res = await global.VS5Api.login(username, password);
        global.VS5Api.setStoredToken(res.access_token, remember);
        await enterDashboard(res.user);
      } catch (err) {
        $("login_error").textContent = err.message || "Login failed";
      }
    });

    $("device_selector").addEventListener("change", () => {
      state.selectedDeviceId = $("device_selector").value;
      const chosen = state.devices.find((d) => d.device_id === state.selectedDeviceId) || null;
      updateDeviceOfflineUI(Boolean(chosen && chosen.is_online), chosen);
      connectSelectedDeviceSocket();
    });
    $("btn_refresh_devices").addEventListener("click", refreshDevices);

    $("btn_patient").addEventListener("click", async () => {
      await refreshPatients();
      populatePatientForm(null);
      openModal("patient_modal");
    });
    $("btn_close_patient_modal").addEventListener("click", closeModals);
    $("btn_pat_reset").addEventListener("click", () => populatePatientForm(null));
    $("btn_pat_delete").addEventListener("click", async () => {
      const id = $("pat_edit_id").value;
      if (!id) return;
      if (state.recordingActive) {
        showToast("Cannot delete patient while recording", "warning");
        return;
      }
      await global.VS5Api.deletePatient(id);
      populatePatientForm(null);
      await refreshPatients();
      showToast("Patient deleted", "info");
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

    $("btn_record").addEventListener("click", onRecordButtonClick);
    $("btn_cancel").addEventListener("click", onCancelRecording);
    $("btn_measurement_discard").addEventListener("click", onDiscardMeasurement);
    $("btn_measurement_save").addEventListener("click", onSaveMeasurement);

    $("btn_history").addEventListener("click", openHistoryModal);
    $("btn_close_history_modal").addEventListener("click", closeModals);
    $("hist_filter_patient").addEventListener("change", loadHistoryRows);
    $("hist_filter_device").addEventListener("change", loadHistoryRows);
    $("btn_export_csv").addEventListener("click", exportHistoryCsv);

    $("btn_settings").addEventListener("click", openSettingsModal);
    $("btn_close_settings_modal").addEventListener("click", closeModals);
    ["account", "users", "weblab"].forEach((t) => {
      $("tab_btn_" + t).addEventListener("click", () => selectSettingsTab(t));
    });

    $("btn_logout").addEventListener("click", async () => {
      if (state.recordingActive) {
        showToast("Stop recording before logging out", "warning");
        return;
      }
      await global.VS5Api.logout();
      global.VS5Api.clearStoredToken();
      showLoginScreen();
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
        await global.VS5Api.updateWebLabConfig({
          enabled: $("weblab_enabled").checked,
          target_url: $("weblab_target_url").value.trim(),
          api_key: $("weblab_api_key").value,
        });
        $("weblab_status_msg").textContent = "Configuration saved.";
        showToast("Web Lab config saved", "success");
      } catch (err) {
        $("weblab_status_msg").textContent = err.message;
      }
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
