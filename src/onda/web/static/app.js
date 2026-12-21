// Onda web UI: first access, login and the first-boot wizard (v0.3).
// Plain JavaScript, no build step, no external resource. Every text coming
// from the server or the user is inserted with textContent, never as HTML.
"use strict";

(function () {
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  const state = {
    lang: "it",
    texts: {},
    screen: "loading",
    node: "",
    target: null, // {backend, url, models}
  };

  // ---- Language ---------------------------------------------------------------

  function storedLang() {
    try {
      return window.localStorage.getItem("onda.lang");
    } catch (e) {
      return null;
    }
  }

  function storeLang(lang) {
    try {
      window.localStorage.setItem("onda.lang", lang);
    } catch (e) {
      /* private mode: the choice lasts for this page only */
    }
  }

  function t(key, vars) {
    const table = state.texts[state.lang] || {};
    let text = table[key];
    if (text === undefined) text = (state.texts.en || {})[key];
    if (text === undefined) return key;
    for (const [k, v] of Object.entries(vars || {})) {
      text = text.split("{" + k + "}").join(String(v));
    }
    return text;
  }

  function applyTexts() {
    document.documentElement.lang = state.lang;
    $("#lang-switch").value = state.lang;
    for (const el of $$("[data-i18n]")) el.textContent = t(el.dataset.i18n);
  }

  function setLang(lang) {
    state.lang = lang === "en" ? "en" : "it";
    storeLang(state.lang);
    applyTexts();
  }

  // ---- Server calls -------------------------------------------------------------

  async function api(method, path, body) {
    const opts = { method, credentials: "same-origin", headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let resp;
    try {
      resp = await fetch(path, opts);
    } catch (e) {
      return { ok: false, status: 0, data: { error: "network" } };
    }
    let data = {};
    try {
      data = await resp.json();
    } catch (e) {
      data = {};
    }
    if (resp.status === 401 && data.error === "not_logged_in" && state.screen !== "login") {
      show("login");
    }
    return { ok: resp.ok, status: resp.status, data };
  }

  // ---- Screens and messages -----------------------------------------------------

  function show(name) {
    state.screen = name;
    for (const s of $$("[data-screen]")) s.hidden = s.dataset.screen !== name;
    $("#logout").hidden = ["loading", "lang", "setup", "login"].includes(name);
  }

  function clearError() {
    $("#error").hidden = true;
    $("#error").textContent = "";
  }

  function showError(data) {
    const code = (data && data.error) || "generic";
    let key = "err." + code;
    if (code === "password_rejected") key = "err.password_" + (data.reason || "invalid");
    let text = t(key, { seconds: data.retry_after || "", message: data.message || "" });
    if (text === key) text = t("err.generic");
    $("#error").textContent = text;
    $("#error").hidden = false;
    window.scrollTo(0, 0);
  }

  async function busy(button, fn) {
    clearError();
    if (button) button.disabled = true;
    try {
      await fn();
    } finally {
      if (button) button.disabled = false;
    }
  }

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }

  function formatBytes(n) {
    if (!n) return t("llm.hardware_unknown");
    return (n / 1024 ** 3).toFixed(1) + " GB";
  }

  // ---- Routing ------------------------------------------------------------------

  async function start() {
    const resp = await fetch("/static/i18n.json", { credentials: "same-origin" });
    state.texts = await resp.json();
    const saved = storedLang();
    const browser = (navigator.language || "it").slice(0, 2);
    setLang(saved || (browser === "en" ? "en" : "it"));

    const status = await api("GET", "/api/status");
    if (!status.ok) return showError(status.data);
    state.node = status.data.node;
    if (status.data.setup_required) return show(saved ? "setup" : "lang");
    if (!status.data.authenticated) return show("login");
    return route();
  }

  async function route() {
    const w = await api("GET", "/api/wizard");
    if (!w.ok) return showError(w.data);
    if (!w.data.interview_complete) return showInterview();
    if (!w.data.llm_selected) return showLLM();
    if (!w.data.completed) return w.data.llm_tested ? showSummary() : show("test");
    return showHome();
  }

  // ---- Interview -----------------------------------------------------------------

  let currentQuestion = null;

  async function showInterview() {
    const r = await api("GET", "/api/interview");
    if (!r.ok) return showError(r.data);
    const next = r.data.next;
    if (!next) return route();
    currentQuestion = next;
    const answered = Object.values(r.data.answers).filter((a) => a.current).length;
    $("#q-progress").textContent = t("interview.progress", { n: answered + 1, total: r.data.total });
    $("#q-prompt").textContent = next.prompt[state.lang] || next.prompt.en;
    const choice = $("#q-choice");
    const text = $("#q-text");
    if (next.kind === "choice") {
      choice.replaceChildren(
        ...next.options.map((opt) => {
          const o = el("option", (next.option_labels[opt] || {})[state.lang] || opt);
          o.value = opt;
          return o;
        })
      );
      choice.hidden = false;
      text.hidden = true;
    } else {
      const prev = r.data.answers[next.id];
      text.value = prev && typeof prev.value === "string" ? prev.value : "";
      text.maxLength = next.max_len;
      text.hidden = false;
      choice.hidden = true;
    }
    $("#q-skip").hidden = next.required;
    show("interview");
    (next.kind === "choice" ? choice : text).focus();
  }

  async function answer(value, button) {
    await busy(button, async () => {
      const r = await api("POST", "/api/interview/answer", {
        question_id: currentQuestion.id,
        value,
      });
      if (!r.ok) return showError(r.data);
      return showInterview();
    });
  }

  // ---- LLM engine ------------------------------------------------------------------

  async function showLLM() {
    show("llm");
    $("#select-form").hidden = true;
    $("#confirm-form").hidden = true;
    $("#blocked").hidden = true;
    $("#tier").hidden = true;
    const [hw, llm] = await Promise.all([api("GET", "/api/hardware"), api("GET", "/api/llm")]);
    if (hw.ok) {
      const cpu = hw.data.cpu_model
        ? hw.data.cpu_model + (hw.data.cpu_count ? " (" + hw.data.cpu_count + " CPU)" : "")
        : t("llm.hardware_unknown");
      $("#hw").textContent = t("llm.hardware", { ram: formatBytes(hw.data.ram_bytes), cpu });
    }
    if (llm.ok) renderLLMState(llm.data);
    await detect();
  }

  function renderLLMState(data) {
    const e = data.effective;
    $("#llm-current").textContent = t("llm.current", {
      backend: e.backend,
      url: e.url,
      model: e.model || "-",
    });
    $("#llm-locked").hidden = data.locked.length === 0;
    $("#llm-locked").textContent = t("llm.locked", { keys: data.locked.join(", ") });
  }

  async function detect() {
    const box = $("#servers");
    box.replaceChildren(el("p", t("common.wait"), "muted"));
    const r = await api("GET", "/api/llm/detect");
    if (!r.ok) return showError(r.data);
    const reachable = r.data.servers.filter((s) => s.reachable);
    box.replaceChildren();
    if (reachable.length === 0) {
      box.append(el("p", t("llm.detected_none"), "muted"));
      return;
    }
    for (const s of r.data.servers) {
      const card = el("div", undefined, "server");
      card.append(el("h2", t("llm.server_" + s.backend)));
      card.append(el("small", s.url));
      if (!s.reachable) {
        card.append(el("p", t("llm.not_running"), "muted"));
      } else {
        if (s.models.length === 0) card.append(el("p", t("llm.no_models"), "muted"));
        const use = el("button", t("llm.select"), "primary");
        use.type = "button";
        use.addEventListener("click", () => openSelect(s));
        card.append(use);
      }
      box.append(card);
    }
  }

  function openSelect(target) {
    state.target = target;
    $("#select-target").textContent = t("llm.server_" + target.backend) + " · " + target.url;
    const sel = $("#model-select");
    const input = $("#model-input");
    if (target.models.length > 0) {
      sel.replaceChildren(
        ...target.models.map((m) => {
          const o = el("option", m);
          o.value = m;
          return o;
        })
      );
      sel.hidden = false;
      input.hidden = true;
      $("#model-label").textContent = t("llm.choose_model");
    } else {
      sel.hidden = true;
      input.hidden = false;
      input.value = "";
      $("#model-label").textContent =
        target.backend === "ollama" ? t("llm.model_name") : t("llm.model_optional");
    }
    $("#select-form").hidden = false;
    $("#select-form").scrollIntoView();
  }

  async function checkCustom(form, button) {
    const body = {
      backend: form.backend.value,
      url: form.url.value.trim(),
      lang: state.lang,
    };
    await busy(button, async () => {
      $("#confirm-form").hidden = true;
      $("#blocked").hidden = true;
      $("#select-form").hidden = true;
      const r = await api("POST", "/api/llm/check", body);
      if (!r.ok) return showError(r.data);
      return handleCheck(r.data);
    });
  }

  async function handleCheck(result) {
    $("#tier").textContent = t("llm.tier_" + result.tier);
    $("#tier").hidden = false;
    state.target = { backend: result.backend, url: result.url, models: [] };
    if (result.status === "blocked") {
      $("#blocked").textContent = t("llm.blocked_remote");
      $("#blocked").hidden = false;
      return;
    }
    if (result.status === "needs_confirmation") {
      $("#warning-text").textContent = result.warning;
      $("#confirm-form").accept.checked = false;
      $("#confirm-form").hidden = false;
      return;
    }
    const m = await api("POST", "/api/llm/models", {
      backend: result.backend,
      url: result.url,
    });
    openSelect(m.ok ? m.data : state.target);
  }

  async function confirmTarget(button) {
    await busy(button, async () => {
      const r = await api("POST", "/api/llm/confirm", {
        backend: state.target.backend,
        url: state.target.url,
        lang: state.lang,
        accept: true,
      });
      if (!r.ok) return showError(r.data);
      $("#confirm-form").hidden = true;
      return handleCheck(r.data);
    });
  }

  async function selectTarget(button) {
    const sel = $("#model-select");
    const model = sel.hidden ? $("#model-input").value.trim() : sel.value;
    await busy(button, async () => {
      const r = await api("POST", "/api/llm/select", {
        backend: state.target.backend,
        url: state.target.url,
        model,
      });
      if (!r.ok) return showError(r.data);
      $("#test-result").hidden = true;
      $("#test-answer").hidden = true;
      return show("test");
    });
  }

  // ---- Test, summary, home --------------------------------------------------------------

  async function runTest(button) {
    await busy(button, async () => {
      $("#test-result").textContent = t("common.wait");
      $("#test-result").hidden = false;
      $("#test-answer").hidden = true;
      const r = await api("POST", "/api/llm/test", { lang: state.lang });
      if (!r.ok) return showError(r.data);
      if (!r.data.ok) {
        $("#test-result").textContent = t("test.failed");
        return;
      }
      $("#test-result").textContent = t("test.ok", { seconds: r.data.seconds });
      $("#test-answer").textContent = r.data.answer;
      $("#test-answer").hidden = false;
    });
  }

  async function showSummary() {
    const [llm, w] = await Promise.all([api("GET", "/api/llm"), api("GET", "/api/wizard")]);
    if (!llm.ok) return showError(llm.data);
    const e = llm.data.effective;
    const list = $("#summary-list");
    list.replaceChildren(
      el("li", t("summary.engine", { backend: e.backend, model: e.model || "-" })),
      el("li", w.ok && w.data.llm_tested ? t("summary.tested") : t("summary.not_tested"))
    );
    show("summary");
  }

  async function finish(button) {
    await busy(button, async () => {
      const r = await api("POST", "/api/wizard/complete", {});
      if (!r.ok) return showError(r.data);
      return showHome();
    });
  }

  async function showHome() {
    const llm = await api("GET", "/api/llm");
    $("#home-intro").textContent = t("home.intro", { node: state.node });
    if (llm.ok) {
      const e = llm.data.effective;
      $("#home-engine").textContent = t("home.engine", { backend: e.backend, model: e.model || "-" });
    }
    show("home");
  }

  // ---- Events -------------------------------------------------------------------------

  function on(sel, event, fn) {
    $(sel).addEventListener(event, fn);
  }

  function wire() {
    for (const b of $$("[data-lang]")) {
      b.addEventListener("click", () => {
        setLang(b.dataset.lang);
        show("setup");
      });
    }
    on("#lang-switch", "change", (ev) => {
      setLang(ev.target.value);
      if (state.screen === "interview") showInterview();
      if (state.screen === "home") showHome();
      if (state.screen === "summary") showSummary();
    });
    on("#logout", "click", async () => {
      await api("POST", "/api/logout", {});
      show("login");
    });

    on("#setup-form", "submit", (ev) => {
      ev.preventDefault();
      const f = ev.target;
      if (f.password.value !== f.password2.value) {
        $("#error").textContent = t("setup.mismatch");
        $("#error").hidden = false;
        return;
      }
      busy(f.querySelector("button"), async () => {
        const r = await api("POST", "/api/setup", {
          setup_code: f.setup_code.value,
          password: f.password.value,
        });
        if (!r.ok) return showError(r.data);
        f.reset();
        return route();
      });
    });

    on("#login-form", "submit", (ev) => {
      ev.preventDefault();
      const f = ev.target;
      busy(f.querySelector("button"), async () => {
        const r = await api("POST", "/api/login", { password: f.password.value });
        if (!r.ok) return showError(r.data);
        f.reset();
        return route();
      });
    });

    on("#interview-form", "submit", (ev) => {
      ev.preventDefault();
      const value = currentQuestion.kind === "choice" ? $("#q-choice").value : $("#q-text").value;
      answer(value, ev.target.querySelector("button.primary"));
    });
    on("#q-skip", "click", (ev) => answer(null, ev.target));

    on("#detect", "click", (ev) => busy(ev.target, detect));
    on("#custom-form", "submit", (ev) => {
      ev.preventDefault();
      checkCustom(ev.target, ev.target.querySelector("button"));
    });
    on("#confirm-form", "submit", (ev) => {
      ev.preventDefault();
      confirmTarget(ev.target.querySelector("button"));
    });
    on("#select-form", "submit", (ev) => {
      ev.preventDefault();
      selectTarget(ev.target.querySelector("button"));
    });

    on("#test-run", "click", (ev) => runTest(ev.target));
    on("#test-back", "click", () => showLLM());
    on("#test-continue", "click", () => showSummary());
    on("#summary-back", "click", () => show("test"));
    on("#finish", "click", (ev) => finish(ev.target));
    on("#change-engine", "click", () => showLLM());
  }

  document.addEventListener("DOMContentLoaded", () => {
    wire();
    start().catch(() => showError({ error: "network" }));
  });
})();
