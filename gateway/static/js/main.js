/* Teamvine shared front-end helpers: auth, API access, UI utilities, section navigation, copilot. */
(function (global) {
  "use strict";

  const TOKEN_KEY = "tv_token";
  const USER_KEY = "tv_user";

  // ------------------------------------------------------------------ auth
  function getToken() { return localStorage.getItem(TOKEN_KEY); }
  function getUser() {
    try { return JSON.parse(localStorage.getItem(USER_KEY) || "null"); } catch (e) { return null; }
  }
  function setSession(token, user) {
    localStorage.setItem(TOKEN_KEY, token);
    localStorage.setItem(USER_KEY, JSON.stringify(user || {}));
  }
  function clearSession() {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
  }
  async function logout() {
    try { await apiFetch("/api/auth/logout", {method: "POST", noRedirect: true}); } catch (e) { /* ignore */ }
    clearSession();
    location.href = "/logout";
  }

  // ------------------------------------------------------------------ API
  class ApiError extends Error {
    constructor(message, status, data) { super(message); this.status = status; this.data = data || {}; }
  }

  async function apiFetch(path, opts = {}) {
    const {method = "GET", body, query, noRedirect = false} = opts;
    let url = path;
    if (query) {
      const qs = new URLSearchParams();
      Object.entries(query).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") qs.append(k, v); });
      const s = qs.toString();
      if (s) url += (url.includes("?") ? "&" : "?") + s;
    }
    const headers = {"Accept": "application/json"};
    const token = getToken();
    if (token) headers["Authorization"] = "Bearer " + token;
    if (body !== undefined) headers["Content-Type"] = "application/json";

    let res;
    try {
      res = await fetch(url, {method, headers, body: body !== undefined ? JSON.stringify(body) : undefined});
    } catch (e) {
      throw new ApiError("Network error — the gateway is unreachable", 0);
    }
    let data = null;
    const text = await res.text();
    if (text) { try { data = JSON.parse(text); } catch (e) { data = {raw: text}; } }

    if (res.status === 401 && !noRedirect) {
      clearSession();
      location.href = "/logout";
      throw new ApiError("Session expired", 401, data);
    }
    if (!res.ok) {
      const msg = (data && (data.error || data.message)) || res.statusText || "Request failed";
      throw new ApiError(msg, res.status, data);
    }
    return data;
  }

  // ------------------------------------------------------------------ formatting
  function esc(v) {
    if (v === null || v === undefined) return "";
    return String(v).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  }
  function fmtDate(v) {
    if (!v) return "–";
    const d = new Date(String(v).replace(" ", "T"));
    if (isNaN(d)) return esc(v);
    return d.toLocaleDateString(undefined, {year: "numeric", month: "short", day: "numeric"});
  }
  function fmtDateTime(v) {
    if (!v) return "–";
    const d = new Date(String(v).replace(" ", "T") + (String(v).includes("Z") ? "" : "Z"));
    if (isNaN(d)) return esc(v);
    return d.toLocaleString(undefined, {dateStyle: "medium", timeStyle: "short"});
  }
  function fmtMoney(v, currency = "TRY") {
    if (v === null || v === undefined || v === "") return "–";
    const n = Number(v);
    if (isNaN(n)) return esc(v);
    try { return n.toLocaleString(undefined, {style: "currency", currency, maximumFractionDigits: 0}); }
    catch (e) { return n.toLocaleString() + " " + currency; }
  }
  function fmtNum(v, digits = 1) {
    if (v === null || v === undefined || v === "") return "–";
    const n = Number(v);
    return isNaN(n) ? esc(v) : n.toLocaleString(undefined, {maximumFractionDigits: digits});
  }
  const BADGE_MAP = {
    success: ["approved", "active", "completed", "hired", "submitted", "open", "present", "up", "low", "acknowledged", "filled"],
    warning: ["pending", "in_progress", "draft", "running", "interview_scheduled", "screened", "late", "medium", "half_day", "on_leave", "offered", "degraded"],
    danger: ["rejected", "terminated", "failed", "cancelled", "absent", "high", "down", "rolled_back", "locked", "disabled"],
    info: ["remote", "interviewed", "applied", "enrolled", "closed"],
  };
  function badge(status) {
    if (status === null || status === undefined || status === "") return '<span class="tv-badge tv-badge-muted">–</span>';
    const s = String(status).toLowerCase();
    let kind = "muted";
    for (const [k, list] of Object.entries(BADGE_MAP)) { if (list.includes(s)) { kind = k; break; } }
    return `<span class="tv-badge tv-badge-${kind}">${esc(String(status).replace(/_/g, " "))}</span>`;
  }

  // ------------------------------------------------------------------ UI helpers
  function el(target) { return typeof target === "string" ? document.querySelector(target) : target; }

  function loading(target, text = "Loading…") {
    const node = el(target);
    if (node) node.innerHTML = `<div class="tv-empty"><span class="spinner-border spinner-border-sm text-primary me-2"></span>${esc(text)}</div>`;
  }

  function showError(target, err) {
    const node = el(target);
    if (!node) return;
    if (err && err.status === 503) {
      const d = err.data || {};
      node.innerHTML = `<div class="tv-module-down"><i class="bi bi-cone-striped"></i><div>
        <b>${esc(d.module || "This module")} is temporarily unavailable.</b><br>
        <span class="small">${esc(d.detail || err.message)}. Other modules keep working — try again shortly.</span></div></div>`;
    } else if (err && err.status === 403) {
      node.innerHTML = `<div class="tv-empty text-danger"><i class="bi bi-shield-lock"></i> ${esc(err.message)}</div>`;
    } else {
      node.innerHTML = `<div class="tv-empty text-danger"><i class="bi bi-exclamation-circle"></i> ${esc(err && err.message || "Failed to load")}</div>`;
    }
  }

  function toast(message, type = "success") {
    const container = document.getElementById("tvToasts");
    if (!container || !global.bootstrap) { console.log(message); return; }
    const colors = {success: "text-bg-success", danger: "text-bg-danger", warning: "text-bg-warning", info: "text-bg-primary"};
    const div = document.createElement("div");
    div.className = `toast align-items-center border-0 ${colors[type] || colors.info}`;
    div.setAttribute("role", "alert");
    div.innerHTML = `<div class="d-flex"><div class="toast-body">${esc(message)}</div>
      <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button></div>`;
    container.appendChild(div);
    const t = new bootstrap.Toast(div, {delay: 3500});
    div.addEventListener("hidden.bs.toast", () => div.remove());
    t.show();
  }

  function toastError(err) {
    if (err && err.status === 503) toast((err.data && err.data.error) || err.message, "warning");
    else toast(err && err.message ? err.message : "Something went wrong", "danger");
  }

  /** columns: [{key, label, render?(row), className?}] */
  function renderTable(target, rows, columns, opts = {}) {
    const node = el(target);
    if (!node) return;
    if (!rows || rows.length === 0) {
      node.innerHTML = `<div class="tv-empty">${esc(opts.empty || "No records found.")}</div>`;
      return;
    }
    const head = columns.map(c => `<th class="${c.className || ""}">${esc(c.label)}</th>`).join("");
    const body = rows.map(r => "<tr>" + columns.map(c => {
      const val = c.render ? c.render(r) : esc(r[c.key] ?? "–");
      return `<td class="${c.className || ""}">${val}</td>`;
    }).join("") + "</tr>").join("");
    node.innerHTML = `<div class="tv-table-wrap"><table class="table table-sm tv-table align-middle">
      <thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
  }

  /** Collect a form into an object: numbers for type=number/range/[data-int], booleans for checkboxes, drops blanks. */
  function formData(form) {
    const out = {};
    Array.from(form.elements).forEach(f => {
      if (!f.name || f.disabled) return;
      if (f.type === "checkbox") { out[f.name] = f.checked; return; }
      let v = f.value;
      if (v === "" || v === null) return;
      if (f.type === "number" || f.type === "range" || f.hasAttribute("data-int")) {
        const n = Number(v);
        if (!isNaN(n)) v = n;
      }
      out[f.name] = v;
    });
    return out;
  }

  function fillSelect(select, items, valueKey, labelFn, placeholder) {
    const node = el(select);
    if (!node) return;
    const current = node.value;
    const opts = placeholder !== undefined ? [`<option value="">${esc(placeholder)}</option>`] : [];
    (items || []).forEach(it => opts.push(`<option value="${esc(it[valueKey])}">${esc(labelFn(it))}</option>`));
    node.innerHTML = opts.join("");
    if (current) node.value = current;
  }

  async function withButton(btn, fn) {
    const b = el(btn);
    if (b) { b.disabled = true; b.dataset.label = b.innerHTML; b.innerHTML = '<span class="spinner-border spinner-border-sm"></span>'; }
    try { return await fn(); }
    finally { if (b) { b.disabled = false; b.innerHTML = b.dataset.label; } }
  }

  // ------------------------------------------------------------------ sections
  const loaders = {};
  const loaded = new Set();

  function register(name, fn) { loaders[name] = fn; }

  async function runLoader(name) {
    if (!loaders[name]) return;
    try { await loaders[name](); }
    catch (e) { console.error("Loader failed:", name, e); }
  }

  function showSection(name, {push = true} = {}) {
    const target = document.querySelector(`.tv-section[data-section="${name}"]`);
    if (!target) return false;
    document.querySelectorAll(".tv-section").forEach(s => s.classList.toggle("active", s === target));
    document.querySelectorAll(".tv-nav-link[data-section]").forEach(a => a.classList.toggle("active", a.dataset.section === name));
    if (push) history.replaceState(null, "", "#" + name);
    document.getElementById("tvSidebar")?.classList.remove("open");
    if (!loaded.has(name)) { loaded.add(name); runLoader(name); }
    window.scrollTo({top: 0});
    return true;
  }

  function reload(name) { loaded.add(name); return runLoader(name); }

  // ------------------------------------------------------------------ module status (bulkhead visibility)
  async function refreshModuleStatus() {
    const box = document.getElementById("tvModuleStatus");
    if (!box) return;
    try {
      const data = await apiFetch("/api/system/status");
      box.innerHTML = Object.values(data.modules).map(m =>
        `<span class="tv-module-badge" title="${esc(m.label)}: ${esc(m.status)} (circuit ${esc(m.circuit)})">
          <span class="tv-dot ${esc(m.status)}"></span>${esc(m.label)}</span>`).join("");
    } catch (e) { box.innerHTML = ""; }
  }

  // ------------------------------------------------------------------ copilot
  function initCopilot() {
    const panel = document.getElementById("tvCopilot");
    const form = document.getElementById("tvCopilotForm");
    const msgs = document.getElementById("tvCopilotMessages");
    if (!panel || !form) return;

    const open = () => { panel.classList.remove("d-none"); form.question.focus(); };
    const close = () => panel.classList.add("d-none");
    document.addEventListener("click", (ev) => {
      const a = ev.target.closest("[data-action]");
      if (!a) return;
      if (a.dataset.action === "open-copilot") { ev.preventDefault(); panel.classList.contains("d-none") ? open() : close(); }
      if (a.dataset.action === "close-copilot") { ev.preventDefault(); close(); }
    });

    function add(text, who, meta) {
      const div = document.createElement("div");
      div.className = `tv-msg tv-msg-${who}`;
      div.textContent = text;
      if (meta) {
        const m = document.createElement("div");
        m.className = "tv-msg-meta";
        m.textContent = meta;
        div.appendChild(m);
      }
      msgs.appendChild(div);
      msgs.scrollTop = msgs.scrollHeight;
      return div;
    }

    async function ask(question) {
      add(question, "user");
      const typing = add("Thinking…", "bot");
      typing.classList.add("tv-typing");
      try {
        const res = await apiFetch("/api/copilot/ask", {method: "POST", body: {question}});
        typing.remove();
        const src = {llm: "AI model", rule_based: "HR policy", fallback: "fallback"}[res.source] || res.source;
        add(res.answer, "bot", `${src} · ${res.response_time_ms} ms`);
      } catch (e) {
        typing.remove();
        add(e.status === 503 ? "The AI module is currently unavailable. Please try again later or contact HR."
                             : "Sorry — " + e.message, "bot");
      }
    }

    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const q = form.question.value.trim();
      if (!q) return;
      form.question.value = "";
      ask(q);
    });
    document.querySelectorAll("#tvCopilotSuggestions [data-question]").forEach(b =>
      b.addEventListener("click", () => ask(b.dataset.question)));
  }

  // ------------------------------------------------------------------ bootstrapping
  function init() {
    const mode = document.body.dataset.auth;
    if (mode === "required" && !getToken()) { location.href = "/logout"; return; }

    document.addEventListener("click", (ev) => {
      const nav = ev.target.closest("[data-section], [data-section-link]");
      if (nav && !nav.classList.contains("tv-section")) {
        const name = nav.dataset.section || nav.dataset.sectionLink;
        if (showSection(name)) ev.preventDefault();
      }
      const rl = ev.target.closest("[data-reload]");
      if (rl) { ev.preventDefault(); reload(rl.dataset.reload); }
      const lo = ev.target.closest('[data-action="logout"]');
      if (lo) { ev.preventDefault(); logout(); }
    });
    document.getElementById("tvSidebarToggle")?.addEventListener("click", () =>
      document.getElementById("tvSidebar")?.classList.toggle("open"));

    if (mode === "required") {
      initCopilot();
      refreshModuleStatus();
      setInterval(refreshModuleStatus, 30000);
    }
  }

  /** Called by dashboard.js after registering loaders. */
  function start() {
    const hash = location.hash.replace("#", "");
    const fallback = document.body.dataset.defaultSection || "overview";
    if (!(hash && showSection(hash, {push: false}))) showSection(fallback);
  }

  document.addEventListener("DOMContentLoaded", init);

  global.TV = {
    getToken, getUser, setSession, clearSession, logout, apiFetch, ApiError,
    esc, fmtDate, fmtDateTime, fmtMoney, fmtNum, badge,
    loading, showError, toast, toastError, renderTable, formData, fillSelect, withButton,
    register, showSection, reload, start, refreshModuleStatus,
  };
})(window);
