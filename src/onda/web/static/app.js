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
    chatSaved: false, // conversations are kept on disk (chat with memory)
    pasted: [], // texts pasted into the message being written
    conversation: null, // id of the one on the page
    project: null, // id of the project on the page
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

  // ---- Asking before an action ----------------------------------------------------
  // In the page: some browsers do not open their own window for this, and answer "no"
  // for the owner without saying so. Gives null (cancelled) or { checked }.

  function ask(text, yes, option) {
    const box = $("#ask");
    $("#ask-text").textContent = text;
    $("#ask-yes").textContent = t(yes);
    $("#ask-check").checked = false;
    $("#ask-option-text").textContent = option || "";
    $("#ask-option").hidden = !option;
    box.returnValue = "";
    const opened = Date.now();
    return new Promise((resolve) => {
      // Closed in any other way (Cancel, Esc, back on the phone): no.
      box.onclose = () => resolve(box.returnValue === "yes" ? { checked: $("#ask-check").checked } : null);
      $("#ask-cancel").onclick = () => box.close("");
      // The second tap of a double tap on the page must not confirm.
      $("#ask-yes").onclick = () => Date.now() - opened > 400 && box.close("yes");
      try {
        box.showModal();
      } catch (e) {
        showError({ error: "no_dialog" });
        resolve(null);
      }
    });
  }

  // ---- End of asking --------------------------------------------------------------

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
    const memory = (await api("GET", "/api/memory/projects")).ok;
    $("#open-projects").hidden = !memory;
    $("#open-about").hidden = !memory;
    const pigeon = await api("GET", "/api/pigeon");
    $("#open-pigeon").hidden = !pigeon.ok;
    if (pigeon.ok) {
      const n = pigeon.data.received.filter((q) => q.state === "waiting").length;
      $("#open-pigeon").textContent = t("pigeon.received") + (n > 0 ? " (" + n + ")" : "");
    }
    $("#open-history").hidden = !state.chatSaved;
  }

  // ---- Projects and "Cosa so di te" -----------------------------------------------------

  function day(iso) {
    return new Date(iso).toLocaleDateString(state.lang, { day: "numeric", month: "short", year: "numeric" });
  }

  function button(key, cls, fn) {
    const b = el("button", t(key), cls);
    b.type = "button";
    b.addEventListener("click", () => fn(b));
    return b;
  }

  // One change on the server, then the page again.
  function change(b, path, body, reload) {
    return busy(b, async () => {
      const r = await api("POST", "/api/memory/" + path, body);
      if (!r.ok) return showError(r.data);
      return reload();
    });
  }

  // A small form that opens in place of the buttons of a card.
  function inlineForm(card, field, submit) {
    const actions = card.querySelector(".actions");
    const form = el("form", undefined, "stack");
    const row = el("div", undefined, "row");
    const close = () => {
      form.remove();
      actions.hidden = false;
    };
    row.append(button("memory.cancel", "", close), el("button", t("memory.save"), "primary"));
    form.append(field, row);
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      submit(row.lastChild, field.value);
    });
    actions.hidden = true;
    card.append(form);
    field.focus();
  }

  function textField(value, max, label) {
    const field = el("textarea");
    field.rows = 3;
    field.maxLength = max;
    field.required = true;
    field.value = value;
    field.setAttribute("aria-label", label);
    return field;
  }

  function linkText(link) {
    return t("memory.link_" + link.type + (link.of ? "" : "_back"), { what: link.content });
  }

  function entryCard(e, projects, here, reload) {
    const card = el("article", undefined, "server entry" + (e.state === "corrected" ? " corrected" : ""));
    const about = [t("memory.kind_" + e.kind)];
    if (e.outcome) about.push(t("memory.outcome_" + e.outcome));
    if (e.state === "corrected") about.push(t("memory.corrected"));
    about.push(day(e.created_at));
    card.append(el("small", about.join(" · ")), el("p", e.content));
    // The server accepts only http and https; checked here too, since an
    // address with "javascript:" would run in this page.
    if (e.url && /^https?:/.test(e.url)) {
      const a = el("a", e.url);
      a.href = e.url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      card.append(a);
    }
    for (const link of e.links) card.append(el("small", linkText(link)));
    const actions = el("div", undefined, "actions");
    if (e.state !== "corrected") {
      actions.append(
        button("memory.correct", "", () =>
          inlineForm(card, textField(e.content, 500, t("memory.correct")), (b, content) =>
            change(b, "entries/" + e.id + "/correct", { content }, reload)
          )
        )
      );
    }
    if (here !== null || projects.length > 0) {
      actions.append(
        button("memory.move", "", () => {
          const pick = el("select");
          pick.setAttribute("aria-label", t("memory.move"));
          for (const p of [...projects, { id: null, name: t("memory.about") }]) {
            if (p.id === here) continue;
            const o = el("option", p.name);
            o.value = p.id === null ? "" : p.id;
            pick.append(o);
          }
          inlineForm(card, pick, (b, value) =>
            change(b, "entries/" + e.id + "/move", { project_id: value === "" ? null : Number(value) }, reload)
          );
        })
      );
    }
    actions.append(
      button("memory.delete", "danger", async (b) => {
        const linked = e.links.map(linkText).join("\n");
        const text = t("memory.confirm_entry") + (linked ? "\n\n" + t("memory.linked") + "\n" + linked : "");
        if (await ask(text, "memory.delete")) change(b, "entries/" + e.id + "/delete", {}, reload);
      })
    );
    card.append(actions);
    return card;
  }

  // The form to add an entry by hand. About the owner there are only facts.
  function entryForm(here, reload) {
    const box = el("details");
    box.append(el("summary", t(here === null ? "memory.add_fact" : "memory.add_entry")));
    const form = el("form", undefined, "stack");
    const field = (key, input) => {
      const label = el("label");
      label.append(el("span", t(key)), input);
      return label;
    };
    const choice = (prefix, values) => {
      const pick = el("select");
      for (const v of values) {
        const o = el("option", t(prefix + v));
        o.value = v;
        pick.append(o);
      }
      return pick;
    };
    const kind = choice("memory.kind_", here === null ? ["stated"] : ["stated", "tried", "decision", "web"]);
    const content = textField("", 500, t("memory.text"));
    const outcome = choice("memory.outcome_", ["works", "fails", "partial"]);
    const url = el("input");
    url.type = "url";
    const outcomeField = field("memory.outcome", outcome);
    const urlField = field("memory.url", url);
    const adapt = () => {
      outcomeField.hidden = kind.value !== "tried";
      urlField.hidden = kind.value !== "web";
      url.required = kind.value === "web";
    };
    kind.addEventListener("change", adapt);
    adapt();
    const kindField = field("memory.kind", kind);
    kindField.hidden = here === null;
    form.append(kindField, field("memory.text", content), outcomeField, urlField);
    form.append(el("button", t("memory.add"), "primary"));
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const body = { project_id: here, kind: kind.value, content: content.value, outcome: outcome.value, url: url.value };
      change(form.lastChild, "entries", body, reload);
    });
    box.append(form);
    return box;
  }

  async function showHistory() {
    const r = await api("GET", "/api/chat/history");
    if (!r.ok) return showError(r.data);
    drawHistory(r.data.conversations);
    show("history");
  }

  function drawHistory(list) {
    $("#history-empty").hidden = list.length > 0;
    $("#history-delete-all").hidden = list.length === 0;
    $("#history-delete-all").dataset.entries = list.reduce((n, c) => n + c.entries, 0);
    $("#history-list").replaceChildren(
      ...list.map((c) => {
        const card = el("article", undefined, "server entry");
        card.append(el("small", [day(c.last_at), c.project].filter(Boolean).join(" · ")), el("p", c.title));
        const actions = el("div", undefined, "actions");
        actions.append(
          button("memory.open", "", (b) =>
            busy(b, async () => {
              const r = await api("POST", "/api/chat/open", { id: c.id });
              return r.ok ? showHome() : showError(r.data);
            })
          ),
          button("memory.delete", "danger", (b) => deleteChats(b, "delete", { id: c.id }, c.entries))
        );
        card.append(actions);
        return card;
      })
    );
  }

  // Entries noted from a conversation stay, unless the owner wants them gone too.
  async function deleteChats(b, path, body, entries) {
    const text = t(path === "delete" ? "history.confirm" : "history.confirm_all");
    const answer = await ask(text, "memory.delete", entries > 0 ? t("history.with_entries", { n: entries }) : "");
    if (!answer) return;
    const with_entries = answer.checked;
    busy(b, async () => {
      const r = await api("POST", "/api/chat/" + path, { ...body, with_entries });
      return r.ok ? drawHistory(r.data.conversations) : showError(r.data);
    });
  }

  async function showProjects() {
    const r = await api("GET", "/api/memory/projects");
    if (!r.ok) return showError(r.data);
    $("#projects-empty").hidden = r.data.projects.length > 0;
    $("#projects-list").replaceChildren(
      ...r.data.projects.map((p) => {
        const card = el("article", undefined, "server entry");
        card.append(el("h2", p.name));
        card.append(
          el("small", [t("memory.status_" + p.status), t("memory.count", { n: p.entries }), day(p.last_at)].join(" · "))
        );
        if (p.description) card.append(el("p", p.description));
        card.append(button("memory.open", "", (b) => busy(b, () => showProject(p.id))));
        return card;
      })
    );
    show("projects");
  }

  async function showProject(id) {
    const r = await api("GET", "/api/memory/projects/" + id);
    if (!r.ok) return showError(r.data);
    const p = r.data.project;
    const reload = () => showProject(id);
    if (state.project !== id || state.screen !== "project") $("#project-edit").open = false;
    state.project = id;
    $("#project-name").textContent = p.name;
    $("#project-description").textContent = p.description;
    const f = $("#project-form");
    // Not f.name: a form has its own "name".
    for (const key of ["name", "description", "status"]) f.elements[key].value = p[key];
    f.dataset.count = r.data.entries.length;
    $("#project-entries").replaceChildren(
      entryForm(id, reload),
      ...r.data.entries.map((e) => entryCard(e, r.data.projects, id, reload))
    );
    show("project");
  }

  function answerCard(q) {
    const label = (value) => (q.option_labels[value] || {})[state.lang] || value;
    const card = el("article", undefined, "server entry");
    card.append(el("small", q.prompt[state.lang] || q.prompt.en));
    card.append(q.value ? el("p", label(q.value)) : el("p", t("memory.no_answer"), "muted"));
    const actions = el("div", undefined, "actions");
    actions.append(
      button("memory.edit", "", () => {
        let field;
        if (q.kind === "choice") {
          field = el("select");
          for (const value of q.options) {
            const o = el("option", label(value));
            o.value = value;
            field.append(o);
          }
          if (q.value) field.value = q.value;
          field.setAttribute("aria-label", t("memory.edit"));
        } else {
          field = textField(q.value || "", q.max_len, t("memory.edit"));
        }
        inlineForm(card, field, (b, value) =>
          busy(b, async () => {
            const r = await api("POST", "/api/interview/answer", { question_id: q.id, value });
            if (!r.ok) return showError(r.data);
            return showAbout();
          })
        );
      })
    );
    if (q.value) {
      actions.append(
        button("memory.delete", "danger", async (b) => {
          if (!(await ask(t("memory.confirm_answer"), "memory.delete"))) return;
          change(b, "answers/" + q.id + "/delete", {}, async () => {
            // Deleted on purpose: do not ask again at the next login.
            await api("POST", "/api/interview/later", {});
            return showAbout();
          });
        })
      );
    }
    card.append(actions);
    return card;
  }

  async function showAbout() {
    const r = await api("GET", "/api/memory/about");
    if (!r.ok) return showError(r.data);
    state.interviewOpen = r.data.answers.some((q) => q.required && !q.value);
    $("#about-answers").replaceChildren(...r.data.answers.map(answerCard));
    $("#about-entries").replaceChildren(
      entryForm(null, showAbout),
      ...r.data.entries.map((e) => entryCard(e, r.data.projects, null, showAbout))
    );
    $("#about-notes-box").hidden = r.data.notes.length === 0;
    $("#about-notes").replaceChildren(
      ...r.data.notes.map((n) => {
        const card = el("article", undefined, "server entry");
        card.append(el("small", day(n.created_at)), el("p", n.content));
        const actions = el("div", undefined, "actions");
        actions.append(
          button("memory.delete", "danger", async (b) => {
            if (await ask(t("memory.confirm_note"), "memory.delete")) change(b, "notes/" + n.id + "/delete", {}, showAbout);
          })
        );
        card.append(actions);
        return card;
      })
    );
    show("about");
  }

  // ---- The Piccione: questions between paired nodes -----------------------------------------

  // One change on the server, then the page again. The answer goes to `done`.
  function pigeonDo(b, path, body, done) {
    return busy(b, async () => {
      const r = await api("POST", "/api/pigeon/" + path, body);
      if (!r.ok) return showError(r.data);
      if (done) done(r.data);
      return showPigeon();
    });
  }

  function questionCard(q, state_key) {
    const card = el("article", undefined, "server entry");
    card.append(el("small", q.peer + " · " + day(q.created_at)), el("h2", q.subject), el("p", q.problem));
    if (state_key) card.append(el("small", t(state_key)));
    card.append(el("div", undefined, "actions"));
    return card;
  }

  function receivedCard(q) {
    const card = questionCard(q, { yes: "pigeon.said_yes", later: "pigeon.said_later" }[q.state]);
    const choose = (choice) => async (b) => {
      if (choice === "no" && !(await ask(t("pigeon.confirm_no"), "pigeon.no"))) return;
      pigeonDo(b, "questions/" + q.id + "/decide", { choice });
    };
    const actions = card.lastChild;
    if (q.state === "yes") actions.append(button("pigeon.write", "primary", () => answerForm(card, q)));
    else actions.append(button("pigeon.yes", "", choose("yes")));
    actions.append(button("pigeon.no", "", choose("no")));
    if (q.state === "waiting") actions.append(button("pigeon.later", "", choose("later")));
    return card;
  }

  // "How did it end?", then the exact text, then the confirmation.
  function answerForm(card, q) {
    const actions = card.querySelector(".actions");
    const form = el("form", undefined, "stack");
    const text = textField("", 2000, t("pigeon.how"));
    const label = el("label");
    label.append(el("span", t("pigeon.how")), text);
    const pick = el("select");
    for (const v of ["solved", "workaround", "open"]) {
      const o = el("option", t("pigeon.outcome_" + v));
      o.value = v;
      pick.append(o);
    }
    const pickLabel = el("label");
    pickLabel.append(el("span", t("pigeon.outcome")), pick);
    const row = el("div", undefined, "row");
    const close = () => {
      form.remove();
      actions.hidden = false;
    };
    row.append(button("memory.cancel", "", close), el("button", t("pigeon.preview"), "primary"));
    form.append(label, pickLabel, row);
    form.addEventListener("submit", (ev) => {
      ev.preventDefault();
      busy(row.lastChild, async () => {
        const r = await api("POST", "/api/pigeon/questions/" + q.id + "/preview", {
          text: text.value,
          outcome: pick.value,
        });
        if (!r.ok) return showError(r.data);
        showPreview(form, q, r.data);
      });
    });
    actions.hidden = true;
    card.append(form);
    text.focus();
  }

  function showPreview(form, q, p) {
    const box = el("div", undefined, "warning stack");
    box.append(el("strong", t("pigeon.preview_title")), traceText(p));
    box.append(el("p", t("pigeon.preview_to", { names: p.to.join(", ") })), el("p", t("pigeon.preview_stays")));
    const row = el("div", undefined, "row");
    row.append(
      button("pigeon.edit", "", () => {
        box.remove();
        form.hidden = false;
      }),
      button("pigeon.confirm", "primary", (b) =>
        pigeonDo(b, "questions/" + q.id + "/answer", { text: p.text, outcome: p.outcome, date: p.date, to: p.to })
      )
    );
    box.append(row);
    form.hidden = true;
    form.after(box);
    box.scrollIntoView({ block: "nearest" });
  }

  function traceText(a) {
    const box = el("blockquote");
    const line = (key, text) => box.append(el("small", t(key)), el("p", text));
    line("pigeon.subject", a.subject);
    line("pigeon.problem", a.problem);
    line("pigeon.how", a.text);
    box.append(el("small", t("pigeon.outcome_" + a.outcome) + " · " + day(a.date + "T12:00:00")));
    return box;
  }

  function answerGiven(a) {
    const card = el("article", undefined, "server entry");
    card.append(traceText(a));
    const names = (state_) => a.given.filter((g) => g.state === state_).map((g) => g.peer).join(", ");
    if (names("sent")) card.append(el("small", t("pigeon.given", { names: names("sent") })));
    if (names("unsent")) card.append(el("small", t("pigeon.not_given", { names: names("unsent") })));
    const actions = el("div", undefined, "actions");
    actions.append(
      button("pigeon.withdraw", "danger", async (b) => {
        if (!(await ask(t("pigeon.confirm_withdraw"), "pigeon.withdraw"))) return;
        pigeonDo(b, "answers/withdraw", { id: a.id }, (r) => {
          const text = [t("pigeon.withdrawn")];
          if (r.told.length > 0) text.push(t("pigeon.told", { names: r.told.join(", ") }));
          if (r.waiting.length > 0) text.push(t("pigeon.not_told", { names: r.waiting.join(", ") }));
          $("#pigeon-note").textContent = text.join(" ");
          $("#pigeon-note").hidden = false;
          window.scrollTo(0, 0);
        });
      })
    );
    card.append(actions);
    return card;
  }

  function sentCard(q) {
    const waiting = q.answer ? null : "pigeon.state_sent";
    const card = questionCard(q, q.state === "sent" ? waiting : "pigeon.state_unsent");
    if (q.answer) {
      const a = q.answer;
      const box = el("blockquote");
      const about = t("pigeon.outcome_" + a.outcome) + " · " + day(a.date + "T12:00:00");
      box.append(el("small", t("pigeon.answered", { name: q.peer })), el("p", a.text), el("small", about));
      if (a.withdrawn) box.append(el("small", t("pigeon.was_withdrawn")));
      card.lastChild.before(box);
    }
    card.lastChild.append(
      button("memory.delete", "danger", async (b) => {
        if (await ask(t("pigeon.confirm_forget"), "memory.delete")) pigeonDo(b, "questions/" + q.id + "/forget", {});
      })
    );
    return card;
  }

  function peerCard(p) {
    const card = el("article", undefined, "server entry");
    card.append(el("h2", p.name), el("small", t("pigeon.since", { day: day(p.paired_at) })));
    card.append(
      button("pigeon.remove", "danger", async (b) => {
        if (await ask(t("pigeon.confirm_remove", { name: p.name }), "pigeon.remove")) pigeonDo(b, "peers/remove", { did: p.did });
      })
    );
    return card;
  }

  async function showPigeon() {
    const r = await api("GET", "/api/pigeon");
    if (!r.ok) return showError(r.data);
    const { peers, received, sent } = r.data;
    if (state.screen !== "pigeon") {
      $("#pigeon-code-box").hidden = true;
      $("#pigeon-note").hidden = true;
      $("#pigeon-new").open = peers.length === 0;
    }
    if (!$("#pigeon-name").value) $("#pigeon-name").value = r.data.name;
    $("#pigeon-stopped").hidden = r.data.running;
    $("#pigeon-no-way").hidden = !r.data.no_way_mac;
    $("#pigeon-empty").hidden = received.length > 0;
    $("#pigeon-received").replaceChildren(...received.map(receivedCard));
    $("#pigeon-answers-box").hidden = r.data.answers.length === 0;
    $("#pigeon-answers").replaceChildren(...r.data.answers.map(answerGiven));
    $("#pigeon-ask").hidden = peers.length === 0;
    const pick = $("#pigeon-ask-form").elements.did;
    const chosen = pick.value;
    pick.replaceChildren(
      ...peers.map((p) => {
        const o = el("option", p.name);
        o.value = p.did;
        return o;
      })
    );
    if (peers.some((p) => p.did === chosen)) pick.value = chosen;
    $("#pigeon-sent").replaceChildren(...sent.map(sentCard));
    $("#pigeon-no-peers").hidden = peers.length > 0;
    $("#pigeon-peers").replaceChildren(...peers.map(peerCard));
    show("pigeon");
  }

  // ---- Chat (one conversation, streamed answers) ---------------------------------------

  // ---- Following the answer (tests/test_web_chat_scroll.py runs this part by itself)

  // Safari on an iPhone went black for a second while an answer arrived
  // (2026-12-26). WebKit has a report of layers that go blank when the page
  // scrolls in the same step in which it changes (bug 310087), which happened here
  // for every piece of text. So: the text in one frame, the scroll in a later
  // one, when the new text has been drawn, and only if there is something below.
  const follow = { on: true, y: 0, node: null, text: "", wait: 0, running: false };

  function roomBelow() {
    const d = document.documentElement;
    // The larger one: Safari's bars change innerHeight. Never beyond the end.
    return d.scrollHeight - Math.max(d.clientHeight, window.innerHeight) - window.scrollY;
  }

  // The owner scrolls up: stop following. Back at the end: go on.
  function onScroll() {
    if (roomBelow() <= 2) follow.on = true;
    else if (window.scrollY < follow.y) follow.on = false;
    follow.y = window.scrollY;
  }

  function followFrame() {
    if (follow.wait > 0) {
      follow.wait -= 1;
      if (follow.wait === 0 && follow.on && !$("#chat").closest("[data-screen]").hidden) {
        const room = roomBelow();
        if (room > 1) window.scrollTo(0, window.scrollY + room);
      }
    } else if (follow.text) {
      writeAnswer();
      follow.wait = 1;
    }
    follow.running = follow.wait > 0 || follow.text !== "";
    if (follow.running) requestAnimationFrame(followFrame);
  }

  function runFollow() {
    if (follow.running) return;
    follow.running = true;
    requestAnimationFrame(followFrame);
  }

  // After a change made outside a frame: it is drawn in the next one.
  function scrollSoon() {
    follow.wait = 2;
    runFollow();
  }

  function scrollDown() {
    follow.on = true;
    scrollSoon();
  }

  function addToAnswer(node, text) {
    follow.node = node;
    follow.text += text;
    runFollow();
  }

  function writeAnswer() {
    if (!follow.text) return;
    follow.node.append(follow.text);
    follow.text = "";
    if (!$("#chat-status").hidden) chatStatus("");
  }

  // ---- End of following the answer

  function chatBubble(role, text) {
    const box = el("div", undefined, "msg " + role);
    box.append(el("span", t(role === "user" ? "chat.you" : "chat.onda"), "who"));
    const body = el("span", text);
    box.append(body);
    $("#chat-log").append(box);
    $("#chat-empty").hidden = true;
    return body;
  }

  // The explicit way into memory: this message, as it is, no model in between.
  function rememberButton(box, id, done) {
    box.dataset.id = id;
    if (done) return box.append(el("small", t("chat.remembered")));
    box.append(
      button("chat.remember", "link remember", (b) =>
        busy(b, async () => {
          clearError();
          const r = await api("POST", "/api/chat/remember", { id });
          if (!r.ok) return showError(r.data);
          const where = r.data.project || t("memory.about");
          b.replaceWith(el("small", t("chat.remembered_in", { where })));
        })
      )
    );
  }

  // What arrived with a paste or a drop: somebody else's words, which must not
  // become facts of the owner. Positions count characters, not UTF-16 units.
  function pastedSpans(message) {
    const out = [];
    const at = (i) => Array.from(message.slice(0, i)).length;
    // Changed after the paste: look for its sentences, those still there.
    const texts = state.pasted.flatMap((p) => (message.includes(p) ? [p] : p.split(/\n+|(?<=[.!?…])\s+/)));
    for (const text of texts.map((s) => s.trim()).filter(Boolean)) {
      for (let i = message.indexOf(text); i >= 0; i = message.indexOf(text, i + text.length)) {
        out.push([at(i), at(i + text.length)]);
      }
    }
    return out.length > 200 ? [[0, at(message.length)]] : out;
  }

  function notePaste(transfer) {
    const text = ((transfer && transfer.getData("text/plain")) || "").replace(/\r\n?/g, "\n").trim();
    if (text) state.pasted.push(text);
  }

  function chatStatus(text) {
    $("#chat-status").textContent = text || "";
    $("#chat-status").hidden = !text;
    // A shorter page may have moved by itself: that is not the owner scrolling up.
    follow.y = window.scrollY;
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
    r.data.messages.forEach((m, i) => {
      const body = chatBubble(m.role, m.content);
      if (r.data.saved && m.role === "user") rememberButton(body.parentNode, m.id, m.remembered);
      if (r.data.forgotten === i + 1) $("#chat-log").append(el("small", t("chat.forgotten")));
    });
    state.chatSaved = !!r.data.saved;
    state.conversation = r.data.conversation_id || null;
    $("#chat-empty").textContent = t(state.chatSaved ? "chat.empty_saved" : "chat.empty");
    projectPicker(r.data.projects || [], r.data.project);
    $("#chat-empty").hidden = r.data.messages.length > 0;
    if (r.data.messages.length > 0) $("#interview-invite").hidden = true;
    chatStatus("");
    if (r.data.messages.length > 0) scrollDown();
  }

  // Which project the next questions are about: Onda decides, or the owner.
  function projectPicker(projects, chosen) {
    const options = [["auto", t("chat.project_auto")], ...projects.map((p) => [String(p.id), p.name])];
    options.push(["", t("chat.project_none")]);
    $("#chat-project").replaceChildren(
      ...options.map(([value, name]) => {
        const o = el("option", name);
        o.value = value;
        return o;
      })
    );
    $("#chat-project").value = chosen === null ? "" : String(chosen);
    $("#chat-project-box").hidden = projects.length === 0;
  }

  function pickProject(pick) {
    const value = pick.value === "auto" ? "auto" : pick.value === "" ? null : Number(pick.value);
    return busy(pick, async () => {
      const r = await api("POST", "/api/chat/project", { project: value });
      if (!r.ok) {
        showError(r.data);
        return loadChat();
      }
    });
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
    let moved = false;
    try {
      const resp = await fetch("/api/chat", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message, lang: state.lang, pasted: pastedSpans(message) }),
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
            if (ev.type === "start") {
              // Above the answer: the project whose entries Onda is reading.
              if (ev.projects.length > 0) {
                answer.parentNode.firstChild.textContent =
                  t("chat.onda") + " · " + t("chat.about", { project: ev.projects.join(" / ") });
              }
              // Another conversation than the one on the page: it began after a
              // pause, or on another device.
              moved = ev.conversation_id !== state.conversation;
            } else if (ev.type === "delta") {
              addToAnswer(answer, ev.text);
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
      writeAnswer(); // what was waiting for its frame
      state.chatAbort = null;
      chatStreaming(false);
    }
    if (done) {
      state.pasted = [];
      if (moved) await loadChat();
      else if (done.message_id) rememberButton(question, done.message_id, false);
      if (state.conversation === null && state.chatSaved) state.conversation = done.conversation_id;
      const first = done.first_token_seconds === null ? "-" : done.first_token_seconds;
      chatStatus(done.truncated ? t("chat.truncated") : t("chat.stats", { seconds: done.seconds, first }));
      scrollSoon();
      return;
    }
    if (failed && failed.stopped) {
      chatStatus(t("chat.stopped"));
      scrollSoon();
      return;
    }
    // Not stored by the node: take the bubbles away and give the text back.
    follow.on = false; // the error is at the top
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
      if (state.screen === "history") showHistory();
      if (state.screen === "projects") showProjects();
      if (state.screen === "project") showProject(state.project);
      if (state.screen === "about") showAbout();
      if (state.screen === "pigeon") showPigeon();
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

    // From one page to another: start at the top, without an old error.
    const go = (fn) => (ev) => busy(ev.target, fn).then(() => window.scrollTo(0, 0));
    for (const b of $$("[data-home]")) b.addEventListener("click", () => busy(b, showHome));
    on("#open-history", "click", go(showHistory));
    on("#history-delete-all", "click", (ev) =>
      deleteChats(ev.target, "delete-all", {}, Number(ev.target.dataset.entries))
    );
    window.addEventListener("scroll", onScroll, { passive: true });
    on("#chat-input", "paste", (ev) => notePaste(ev.clipboardData));
    on("#chat-input", "drop", (ev) => notePaste(ev.dataTransfer));
    on("#chat-project", "change", (ev) => pickProject(ev.target));
    on("#open-projects", "click", go(showProjects));
    on("#open-about", "click", go(showAbout));
    on("#open-pigeon", "click", go(showPigeon));
    on("#pigeon-ask-form", "submit", (ev) => {
      ev.preventDefault();
      const f = ev.target;
      const body = {};
      for (const key of ["did", "subject", "problem"]) body[key] = f.elements[key].value;
      pigeonDo(f.querySelector("button"), "questions", body, () => {
        f.elements.subject.value = f.elements.problem.value = "";
      });
    });
    on("#pigeon-code-form", "submit", (ev) => {
      ev.preventDefault();
      pigeonDo(ev.target.querySelector("button"), "code", { name: $("#pigeon-name").value }, (data) => {
        $("#pigeon-code").value = data.code;
        $("#pigeon-code-help").textContent = t("pigeon.code_help", { minutes: data.minutes });
        $("#pigeon-code-box").hidden = false;
      });
    });
    on("#pigeon-code", "focus", (ev) => ev.target.select());
    on("#pigeon-pair-form", "submit", (ev) => {
      ev.preventDefault();
      const f = ev.target;
      const body = { name: $("#pigeon-name").value, code: f.elements.code.value };
      pigeonDo(f.querySelector("button"), "pair", body, () => {
        f.reset();
        $("#pigeon-new").open = false;
      });
    });
    on("#project-back", "click", go(showProjects));
    on("#project-new-form", "submit", (ev) => {
      ev.preventDefault();
      const f = ev.target;
      busy(f.querySelector("button"), async () => {
        const body = { name: f.elements.name.value, description: f.elements.description.value };
        const r = await api("POST", "/api/memory/projects", body);
        if (!r.ok) return showError(r.data);
        f.reset();
        $("#project-new").open = false;
        return showProject(r.data.id);
      });
    });
    on("#project-form", "submit", (ev) => {
      ev.preventDefault();
      const f = ev.target;
      const body = {};
      for (const key of ["name", "description", "status"]) body[key] = f.elements[key].value;
      $("#project-edit").open = false;
      change(f.querySelector("button.primary"), "projects/" + state.project, body, () => showProject(state.project));
    });
    on("#project-delete", "click", async (ev) => {
      const text = t("memory.confirm_project", { n: $("#project-form").dataset.count });
      if (await ask(text, "memory.delete")) change(ev.target, "projects/" + state.project + "/delete", {}, showProjects);
    });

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
