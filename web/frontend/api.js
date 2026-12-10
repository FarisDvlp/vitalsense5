/* VitalSense5 REST API & WebSocket client helper (zero external dependencies) */

(function (global) {
  "use strict";

  const TOKEN_KEY = "vs5_access_token";
  let onUnauthorizedHandler = null;

  function setUnauthorizedHandler(fn) {
    onUnauthorizedHandler = typeof fn === "function" ? fn : null;
  }

  function getStoredToken() {
    try {
      return localStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(TOKEN_KEY) || "";
    } catch (_e) {
      return "";
    }
  }

  function setStoredToken(token, remember) {
    clearStoredToken();
    if (!token) return;
    try {
      if (remember) {
        localStorage.setItem(TOKEN_KEY, token);
      } else {
        sessionStorage.setItem(TOKEN_KEY, token);
      }
    } catch (_e) {
      // ignore storage quota errors
    }
  }

  function clearStoredToken() {
    try {
      localStorage.removeItem(TOKEN_KEY);
      sessionStorage.removeItem(TOKEN_KEY);
    } catch (_e) {
      // ignore
    }
  }

  async function apiFetch(path, options = {}) {
    const token = getStoredToken();
    const headers = Object.assign(
      { "Content-Type": "application/json" },
      options.headers || {}
    );
    if (token) {
      headers["Authorization"] = "Bearer " + token;
    }

    const resp = await fetch(path, Object.assign({}, options, { headers }));
    let data = null;
    const text = await resp.text();
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (_e) {
        data = { detail: text };
      }
    }

    if (resp.status === 401 && path !== "/api/auth/login") {
      clearStoredToken();
      if (onUnauthorizedHandler) {
        onUnauthorizedHandler();
      }
      throw new Error((data && data.detail) || "Session expired");
    }

    if (!resp.ok) {
      throw new Error((data && data.detail) || "Request failed (" + resp.status + ")");
    }

    return data;
  }

  const api = {
    setUnauthorizedHandler,
    getStoredToken,
    setStoredToken,
    clearStoredToken,

    login(username, password) {
      return apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
    },
    logout() {
      return apiFetch("/api/auth/logout", { method: "POST" }).catch(() => null);
    },
    me() {
      return apiFetch("/api/auth/me");
    },

    listDevices() {
      return apiFetch("/api/devices");
    },

    listPatients() {
      return apiFetch("/api/patients");
    },
    createPatient(payload) {
      return apiFetch("/api/patients", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },
    updatePatient(patientId, payload) {
      return apiFetch("/api/patients/" + encodeURIComponent(patientId), {
        method: "PUT",
        body: JSON.stringify(payload),
      });
    },
    deletePatient(patientId) {
      return apiFetch("/api/patients/" + encodeURIComponent(patientId), {
        method: "DELETE",
      });
    },

    startSession(deviceId, patientId) {
      return apiFetch("/api/sessions/start", {
        method: "POST",
        body: JSON.stringify({ device_id: deviceId, patient_id: patientId }),
      });
    },
    saveSessionSnapshot(sessionId, payload) {
      return apiFetch("/api/sessions/" + encodeURIComponent(sessionId) + "/save", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },
    cancelSession(sessionId) {
      return apiFetch("/api/sessions/" + encodeURIComponent(sessionId) + "/cancel", {
        method: "POST",
      });
    },
    finishSession(sessionId, notes) {
      return apiFetch("/api/sessions/" + encodeURIComponent(sessionId) + "/finish", {
        method: "POST",
        body: JSON.stringify({ notes: notes || "" }),
      });
    },
    listSessions(filters = {}) {
      const qs = new URLSearchParams();
      if (filters.patient_id) qs.set("patient_id", filters.patient_id);
      if (filters.device_id) qs.set("device_id", filters.device_id);
      const qStr = qs.toString();
      return apiFetch("/api/sessions" + (qStr ? "?" + qStr : ""));
    },
    listSessionMeasurements(sessionId) {
      return apiFetch("/api/sessions/" + encodeURIComponent(sessionId) + "/measurements");
    },

    listUsers() {
      return apiFetch("/api/users");
    },
    createUser(payload) {
      return apiFetch("/api/users", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },
    setUserActive(userId, isActive) {
      return apiFetch("/api/users/" + encodeURIComponent(userId) + "/active", {
        method: "PATCH",
        body: JSON.stringify({ is_active: Boolean(isActive) }),
      });
    },

    getWebLabConfig() {
      return apiFetch("/api/weblab/config");
    },
    updateWebLabConfig(payload) {
      return apiFetch("/api/weblab/config", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
    },
    listWebLabLogs() {
      return apiFetch("/api/weblab/logs");
    },
    retryWebLabLog(logId) {
      return apiFetch("/api/weblab/retry/" + encodeURIComponent(logId), {
        method: "POST",
      });
    },
  };

  class DashboardSocket {
    constructor(deviceId, { onMessage, onStateChange } = {}) {
      this.deviceId = deviceId;
      this.onMessage = onMessage || (() => {});
      this.onStateChange = onStateChange || (() => {});
      this._closed = false;
      this._ws = null;
      this._reconnectTimer = null;
    }

    connect() {
      this._closed = false;
      this._openSocket();
    }

    _openSocket() {
      if (this._closed || !this.deviceId) return;
      const proto = global.location.protocol === "https:" ? "wss:" : "ws:";
      const url =
        proto + "//" + global.location.host + "/ws/dashboard/" + encodeURIComponent(this.deviceId);
      this.onStateChange("connecting");

      try {
        const ws = new WebSocket(url);
        this._ws = ws;
        ws.onopen = () => {
          if (!this._closed) {
            this.onStateChange("open");
          }
        };
        ws.onmessage = (evt) => {
          if (this._closed) return;
          try {
            const msg = JSON.parse(evt.data);
            this.onMessage(msg);
          } catch (_e) {
            // ignore non-JSON frames
          }
        };
        ws.onclose = () => {
          if (this._closed) return;
          this.onStateChange("closed");
          this._scheduleReconnect();
        };
        ws.onerror = () => {
          if (!this._closed) {
            this.onStateChange("error");
          }
        };
      } catch (_err) {
        this.onStateChange("error");
        this._scheduleReconnect();
      }
    }

    _scheduleReconnect() {
      if (this._closed || this._reconnectTimer) return;
      this._reconnectTimer = global.setTimeout(() => {
        this._reconnectTimer = null;
        this._openSocket();
      }, 2500);
    }

    close() {
      this._closed = true;
      if (this._reconnectTimer) {
        global.clearTimeout(this._reconnectTimer);
        this._reconnectTimer = null;
      }
      if (this._ws) {
        try {
          this._ws.close();
        } catch (_e) {
          // ignore
        }
        this._ws = null;
      }
    }
  }

  global.VS5Api = api;
  global.VS5DashboardSocket = DashboardSocket;
})(window);
