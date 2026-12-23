// Onda web UI: first access, login, the first-boot wizard and the minimal
// chat (v0.3).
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
    commands: {}, // what to type on this kind of installation ({onda}, ...)
    target: null, // {backend, url, models}
    llm: null, // last GET /api/llm
    interviewOpen: false, // some interview questions have no answer yet
    completed: false, // the wizard was finished: the engine page can go back
    chatAbort: null, // AbortController of the answer being streamed
    setupWatch: null, // timer: was the setup completed on the phone?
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
    for (const [k, v] of Object.entries({ ...state.commands, ...vars })) {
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
    takeSetupCode();
    const resp = await fetch("/static/i18n.json", { credentials: "same-origin" });
    state.texts = await resp.json();
    const saved = storedLang();
    const browser = (navigator.language || "it").slice(0, 2);
    setLang(saved || (browser === "en" ? "en" : "it"));

    const status = await api("GET", "/api/status");
    if (!status.ok) return showError(status.data);
    state.node = status.data.node;
    state.commands = status.data.commands;
    applyTexts();
    if (status.data.setup_required) return saved ? showSetup() : show("lang");
    if (!status.data.authenticated) return show("login");
    return route();
  }

  // The installer opens the page with the setup code in the address, after
  // "#": browsers never send that part to the server. It is removed at once,
  // so the code does not stay in the address bar or in the history.
  function takeSetupCode() {
    const m = /^#setup=([A-Za-z0-9-]{1,32})$/.exec(location.hash);
    if (!m) return;
    history.replaceState(null, "", location.pathname + location.search);
    $("#setup-form").setup_code.value = m[1];
  }

  // ---- Phone ----------------------------------------------------------------------

  // On this computer the first access can go on from the phone. The setup
  // code in the QR code is the one this page received from the installer:
  // the server never gives it out.
  async function showSetup() {
    show("setup");
    const here = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
    $("#setup-phone").hidden = true;
    if (!here) return;
    const code = $("#setup-form").setup_code.value.trim();
    const r = await api("POST", "/api/phone", { setup_code: code });
    if (!r.ok || !r.data.url || state.screen !== "setup") return;
    $("#setup-phone-help").textContent = t(r.data.with_code ? "phone.scan_setup" : "phone.scan_code");
    $("#setup-phone-qr").src = r.data.qr;
    $("#setup-phone-url").textContent = r.data.url;
    $("#setup-phone").hidden = false;
    if (state.setupWatch === null) state.setupWatch = setInterval(watchSetup, 3000);
  }

  function endSetup() {
    clearInterval(state.setupWatch);
    state.setupWatch = null;
    $("#setup-phone").hidden = true;
    $("#setup-phone-qr").removeAttribute("src");
  }

  // Once the password is chosen on the phone, the code is spent: the QR code
  // goes away and this page asks for the new password.
  async function watchSetup() {
    const sending = () => $("#setup-form").querySelector("button").disabled;
    if (state.screen !== "setup" || sending()) return;
    const r = await api("GET", "/api/status");
    if (!r.ok || r.data.setup_required || state.screen !== "setup" || sending()) return;
    endSetup();
    $("#setup-form").reset();
    clearError();
    $("#login-note").hidden = false;
    show("login");
  }

  async function showPhone() {
    const r = await api("POST", "/api/phone", {});
    if (!r.ok) return showError(r.data);
    const url = r.data.url;
    $("#phone-help").textContent = t(url ? "phone.scan" : "phone.local_only");
    $("#phone-qr").hidden = !url;
    if (url) $("#phone-qr").src = r.data.qr;
    $("#phone-url").textContent = url || "";
    $("#phone-network").hidden = !url;
    show("phone");
  }

  async function route() {
    const w = await api("GET", "/api/wizard");
    if (!w.ok) return showError(w.data);
    state.completed = w.data.completed;
    state.interviewOpen = !w.data.interview_complete;
    if (state.interviewOpen && !w.data.interview_later) return showInterview();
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

  async function postponeInterview(button) {
    await busy(button, async () => {
      const r = await api("POST", "/api/interview/later", {});
      if (!r.ok) return showError(r.data);
      return route();
    });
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

  // Two addresses that differ only by a final slash are the same server.
  function sameUrl(a, b) {
    return a.replace(/\/+$/, "") === b.replace(/\/+$/, "");
  }

  // True when choosing this server would leave the engine as it is: it is
  // already in use and its model is fixed at startup.
  function alreadyInUse(backend, url) {
    const e = state.llm.effective;
    return (
      state.completed &&
      e.backend === backend &&
      sameUrl(e.url, url) &&
      state.llm.choices[backend].model !== null
    );
  }

  async function showLLM() {
    show("llm");
    $("#llm-back").hidden = !state.completed;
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
    if (!llm.ok) return showError(llm.data);
    renderLLMState(llm.data);
    await detect();
  }

  function renderLLMState(data) {
    state.llm = data;
    const e = data.effective;
    $("#llm-current").textContent = t("llm.current", {
      backend: e.backend,
      url: e.url,
      model: e.model || "-",
    });
    $("#llm-locked").hidden = data.locked.length === 0;
    $("#llm-locked").textContent = t("llm.locked", { keys: data.locked_by.join(", ") });
    // "Another address" only for the engine types whose address is free.
    const select = $("#custom-form").backend;
    let first = null;
    for (const o of select.options) {
      const c = data.choices[o.value];
      o.hidden = o.disabled = !c.allowed || c.url !== null;
      if (!o.disabled && first === null) first = o.value;
    }
    $("#custom").hidden = first === null;
    if (first !== null && select.selectedOptions[0].disabled) select.value = first;
  }

  async function detect() {
    const box = $("#servers");
    box.replaceChildren(el("p", t("common.wait"), "muted"));
    const r = await api("GET", "/api/llm/detect");
    if (!r.ok) return showError(r.data);
    const choices = state.llm.choices;
    // Offer only what would take effect: not a server whose type or address
    // is ruled out by a value fixed at startup.
    const servers = r.data.servers.filter((s) => {
      const c = choices[s.backend];
      return c.allowed && (c.url === null || sameUrl(c.url, s.url));
    });
    box.replaceChildren();
    // An address fixed at startup that detection does not look at. It is not
    // probed here: "Check" goes through the endpoint guard first.
    for (const [backend, c] of Object.entries(choices)) {
      if (!c.allowed || c.url === null) continue;
      if (servers.some((s) => s.backend === backend)) continue;
      const card = el("div", undefined, "server");
      card.append(el("h2", t("llm.server_" + backend)));
      card.append(el("small", c.url));
      const check = el("button", t("llm.check"));
      check.type = "button";
      check.addEventListener("click", () => checkAddress(backend, c.url, check));
      card.append(check);
      box.append(card);
    }
    if (!servers.some((s) => s.reachable)) {
      if (servers.length > 0) box.append(el("p", t("llm.detected_none"), "muted"));
      return;
    }
    for (const s of servers) {
      const card = el("div", undefined, "server");
      card.append(el("h2", t("llm.server_" + s.backend)));
      card.append(el("small", s.url));
      if (!s.reachable) {
        card.append(el("p", t("llm.not_running"), "muted"));
      } else if (alreadyInUse(s.backend, s.url)) {
        card.append(el("p", t("llm.in_use", { model: choices[s.backend].model || "-" }), "muted"));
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
    const fixed = state.llm.choices[target.backend].model;
    $("#model-field").hidden = fixed !== null;
    $("#model-fixed").hidden = fixed === null;
    if (fixed !== null) {
      $("#model-fixed").textContent = t("llm.model_fixed", { model: fixed || "-" });
      sel.hidden = true;
      input.value = fixed; // what selectTarget sends
    } else if (target.models.length > 0) {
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

  function checkCustom(form, button) {
    return checkAddress(form.backend.value, form.url.value.trim(), button);
  }

  async function checkAddress(backend, url, button) {
    const body = { backend, url, lang: state.lang };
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
    if (alreadyInUse(result.backend, result.url)) return;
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
    state.completed = true;
    const llm = await api("GET", "/api/llm");
    $("#home-intro").textContent = t("home.intro", { node: state.node });
    if (llm.ok) {
      const e = llm.data.effective;
      $("#home-engine").textContent = t("home.engine", { backend: e.backend, model: e.model || "-" });
      const by = llm.data.in_use_locked_by;
      $("#home-fixed").textContent = t("home.fixed", { keys: by.join(", ") });
      $("#home-fixed").hidden = by.length === 0;
    }
    $("#change-engine").textContent =
      llm.ok && !llm.data.can_change ? t("home.engine_details") : t("home.change_engine");
    $("#home-menu").open = false;
    $("#open-interview").hidden = !state.interviewOpen;
    $("#interview-invite").hidden = !state.interviewOpen; // loadChat hides it in a conversation
    show("home");
    await loadChat();
  }

  // ---- Chat (one conversation, streamed answers) ---------------------------------------

  // Follow the answer, unless the owner scrolled up to read.
  function nearBottom() {
    const d = document.documentElement;
    return d.scrollHeight - d.clientHeight - d.scrollTop < 120;
  }

  function scrollDown() {
    window.scrollTo(0, document.documentElement.scrollHeight);
  }

  function chatBubble(role, text) {
    const box = el("div", undefined, "msg " + role);
    box.append(el("span", t(role === "user" ? "chat.you" : "chat.onda"), "who"));
    const body = el("span", text);
    box.append(body);
    $("#chat-log").append(box);
    $("#chat-empty").hidden = true;
    return body;
  }

  function chatStatus(text) {
    $("#chat-status").textContent = text || "";
    $("#chat-status").hidden = !text;
  }

  function chatStreaming(on) {
    $("#chat-send").disabled = on;
    $("#chat-stop").hidden = !on;
    $("#chat-new").disabled = on;
  }

  async function loadChat() {
    if (state.chatAbort) return; // an answer is streaming into the page
    const r = await api("GET", "/api/chat");
    const available = r.ok;
    $("#chat").hidden = !available;
    $("#chat-new").hidden = !available;
    $("#chat-title").hidden = !available;
    $("#home-title").hidden = available;
    if (!available) return;
    $("#chat-log").replaceChildren();
    for (const m of r.data.messages) chatBubble(m.role, m.content);
    $("#chat-empty").hidden = r.data.messages.length > 0;
    if (r.data.messages.length > 0) $("#interview-invite").hidden = true;
    chatStatus("");
    if (r.data.messages.length > 0) scrollDown();
  }

  async function newChat(button) {
    await busy(button, async () => {
      const r = await api("POST", "/api/chat/reset", {});
      if (!r.ok) return showError(r.data);
      return loadChat();
    });
  }

  async function sendChat() {
    const input = $("#chat-input");
    const message = input.value.trim();
    if (!message || state.chatAbort) return;
    clearError();
    const controller = new AbortController();
    state.chatAbort = controller;
    chatStreaming(true);
    const question = chatBubble("user", message).parentNode;
    const answer = chatBubble("assistant", "");
    input.value = "";
    $("#interview-invite").hidden = true;
    chatStatus(t("chat.thinking"));
    scrollDown();
    let failed = null;
    let done = null;
    try {
      const resp = await fetch("/api/chat", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message, lang: state.lang }),
        signal: controller.signal,
      });
      if (!resp.ok) {
        let data = {};
        try {
          data = await resp.json();
        } catch (e) {
          data = {};
        }
        if (resp.status === 401) show("login");
        failed = data.error ? data : { error: "generic" };
      } else {
        // NDJSON: one event per line; a line may arrive in several chunks.
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";
        for (;;) {
          const { value, done: end } = await reader.read();
          if (end) break;
          buf += decoder.decode(value, { stream: true });
          let cut;
          while ((cut = buf.indexOf("\n")) >= 0) {
            const line = buf.slice(0, cut).trim();
            buf = buf.slice(cut + 1);
            if (!line) continue;
            const ev = JSON.parse(line);
            if (ev.type === "delta") {
              const follow = nearBottom();
              answer.textContent += ev.text;
              chatStatus("");
              if (follow) scrollDown();
            } else if (ev.type === "done") {
              done = ev;
            } else if (ev.type === "error") {
              failed = ev;
            }
          }
        }
        if (!done && !failed) failed = { error: "network" };
      }
    } catch (e) {
      failed = e && e.name === "AbortError" ? { stopped: true } : { error: "network" };
    } finally {
      state.chatAbort = null;
      chatStreaming(false);
    }
    if (done) {
      const first = done.first_token_seconds === null ? "-" : done.first_token_seconds;
      const follow = nearBottom();
      chatStatus(done.truncated ? t("chat.truncated") : t("chat.stats", { seconds: done.seconds, first }));
      if (follow) scrollDown();
      return;
    }
    if (failed && failed.stopped) {
      chatStatus(t("chat.stopped"));
      return;
    }
    // Not stored by the node: take the bubbles away and give the text back.
    question.remove();
    answer.parentNode.remove();
    if (!input.value) input.value = message;
    $("#chat-empty").hidden = $("#chat-log").children.length > 0;
    chatStatus("");
    showError(failed);
  }

  // ---- Events -------------------------------------------------------------------------

  function on(sel, event, fn) {
    $(sel).addEventListener(event, fn);
  }

  function wire() {
    for (const b of $$("[data-lang]")) {
      b.addEventListener("click", () => {
        setLang(b.dataset.lang);
        showSetup();
      });
    }
    on("#lang-switch", "change", (ev) => {
      setLang(ev.target.value);
      if (state.screen === "interview") showInterview();
      if (state.screen === "home") showHome();
      if (state.screen === "setup") showSetup();
      if (state.screen === "phone") showPhone();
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
        endSetup();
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
        $("#login-note").hidden = true;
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
    on("#q-later", "click", (ev) => postponeInterview(ev.target));
    on("#open-interview", "click", () => showInterview());
    on("#invite-interview", "click", () => showInterview());
    // The link opened in a tab that already shows this page.
    window.addEventListener("hashchange", () => {
      takeSetupCode();
      if (state.screen === "setup") showSetup();
    });
    on("#open-phone", "click", () => showPhone());
    on("#phone-back", "click", () => showHome());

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
    on("#llm-back", "click", () => showHome());
    document.addEventListener("click", (ev) => {
      if (!$("#home-menu").contains(ev.target)) $("#home-menu").open = false;
    });

    on("#chat-form", "submit", (ev) => {
      ev.preventDefault();
      sendChat();
    });
    on("#chat-input", "keydown", (ev) => {
      // Ctrl/Cmd+Enter sends; Enter alone is a new line (phones have no Ctrl).
      if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) {
        ev.preventDefault();
        sendChat();
      }
    });
    on("#chat-stop", "click", () => {
      if (state.chatAbort) state.chatAbort.abort();
    });
    on("#chat-new", "click", (ev) => {
      $("#home-menu").open = false;
      newChat(ev.target);
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    wire();
    start().catch(() => showError({ error: "network" }));
  });
})();
