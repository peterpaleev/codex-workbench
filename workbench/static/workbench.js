"use strict";

const element = (id) => document.getElementById(id);
const view = element("workbench");
const promptField = element("prompt");
const send = element("send");
const model = element("model");
const effort = element("effort");
const notice = element("notice");
const filesInput = element("file-input");
const conversation = element("conversation");
const labels = new Intl.NumberFormat();
const sizeLabels = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const uploads = new Set();
let models = [];
let threadId = null;
let threadInfo = null;
let threadVersion = "";
let working = false;
let refreshing = false;
let drawer = null;
let poll = null;

async function api(path, { method = "GET", body } = {}) {
  const headers = { "X-CSRF-Token": view.dataset.csrf };
  if (body && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const response = await fetch(path, { method, headers, body, cache: "no-store" });
  if (response.status === 204) return null;
  const payload = await response.json().catch(() => null);
  if (response.status === 401) {
    window.location.assign("/");
    throw new Error("Sign in again to continue.");
  }
  if (!response.ok || !payload) throw new Error(payload?.error || "Could not complete the request. Try again.");
  return payload;
}

function error(message = "") {
  notice.textContent = message;
  notice.hidden = !message;
}

function node(tag, text, className) {
  const result = document.createElement(tag);
  if (text) result.textContent = text;
  if (className) result.className = className;
  return result;
}

function busyThread() {
  return Boolean(threadInfo?.turns.some((turn) => turn.status === "queued" || turn.status === "running"));
}

function syncControls() {
  const busy = working || busyThread();
  send.disabled = busy || !models.length;
  element("attach").disabled = busy;
  element("upload-files").disabled = busy;
  element("delete-thread").disabled = busy;
  element("delete-thread").hidden = !threadId;
  element("model").disabled = busy || !models.length;
  element("effort").disabled = busy || !models.length;
  for (const button of element("files").querySelectorAll("button")) button.disabled = busy;
}

function modelEfforts(previous) {
  const selection = models.find((item) => item.id === model.value);
  const choices = selection?.efforts ?? [];
  effort.replaceChildren(...choices.map((choice) => new Option(choice, choice)));
  effort.value = choices.includes(previous) ? previous : selection?.default_effort ?? "";
}

async function loadModels() {
  const result = await api("/api/models");
  const priorModel = model.value;
  const priorEffort = effort.value;
  if (JSON.stringify(models) !== JSON.stringify(result.models)) {
    models = result.models;
    model.replaceChildren(...models.map((item) => new Option(item.label, item.id)));
    if (models.some((item) => item.id === priorModel)) model.value = priorModel;
    modelEfforts(priorEffort);
  }
  const availability = element("availability");
  availability.textContent = "The Codex worker is currently unavailable.";
  availability.hidden = Boolean(models.length);
  syncControls();
}

async function loadHistory() {
  const { threads } = await api("/api/threads");
  const previousFocus = document.activeElement?.dataset.thread;
  const history = threads.map((thread) => {
    const item = node("li");
    const button = node("button", thread.title);
    button.type = "button";
    button.dataset.thread = thread.id;
    if (thread.id === threadId) button.setAttribute("aria-current", "true");
    item.append(button);
    return item;
  });
  element("history").replaceChildren(...history);
  if (previousFocus) element("history").querySelector(`[data-thread="${CSS.escape(previousFocus)}"]`)?.focus();
}

function renderFiles(files) {
  const list = element("files");
  const count = element("file-count");
  count.textContent = files.length;
  count.hidden = files.length === 0;
  list.replaceChildren();
  if (!files.length) {
    list.append(node("p", "Upload attachments or download files Codex creates here.", "availability"));
    return;
  }
  for (const [kind, title] of [["input", "Attachments"], ["output", "Generated files"]]) {
    const matches = files.filter((file) => file.kind === kind);
    if (!matches.length) continue;
    const items = node("ul");
    for (const file of matches) {
      const row = node("li");
      const link = node("a", file.name);
      link.href = "/files/" + encodeURIComponent(file.id);
      link.title = formatBytes(file.bytes);
      const remove = node("button", "Remove", "plain danger");
      remove.type = "button";
      remove.dataset.file = file.id;
      remove.setAttribute("aria-label", "Remove " + file.name);
      row.append(link, remove);
      items.append(row);
    }
    list.append(node("h3", title), items);
  }
}

function renderThread(data, forceScroll = false) {
  const signature = JSON.stringify(data);
  if (signature === threadVersion && !forceScroll) return;
  const scrollDown = forceScroll || conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight < 90;
  threadInfo = data;
  threadVersion = signature;
  const turns = data?.turns ?? [];
  element("thread-name").textContent = data?.title ?? "New conversation";
  element("welcome").hidden = turns.length > 0;
  const messages = element("messages");
  const contents = [];
  for (const turn of turns) {
    const user = node("article", turn.prompt, "message user");
    user.setAttribute("aria-label", "Your message");
    contents.push(user);
    if (turn.answer_html || turn.error) {
      const reply = node("article", "", "message assistant");
      reply.setAttribute("aria-label", "Codex reply");
      if (turn.answer_html) reply.innerHTML = turn.answer_html;
      if (turn.error) reply.append(node("p", turn.error, "error"));
      contents.push(reply);
    }
  }
  messages.replaceChildren(...contents);
  const status = element("work-status");
  const active = turns.find((turn) => turn.status === "queued" || turn.status === "running");
  const message = active?.status === "queued" ? "Waiting for Codex…" : active?.progress || "Codex is working…";
  if (status.textContent !== message) status.textContent = message;
  status.hidden = !active;
  renderFiles(data?.files ?? []);
  syncControls();
  if (scrollDown) conversation.scrollTop = conversation.scrollHeight;
}

async function loadThread(forceScroll = false) {
  const requested = threadId;
  if (!requested) {
    renderThread(null, forceScroll);
    return;
  }
  const data = await api("/api/threads/" + requested);
  if (requested !== threadId) return;
  const finished = busyThread() && !data.turns.some((turn) => ["queued", "running"].includes(turn.status));
  renderThread(data, forceScroll);
  if (finished && drawer === "account") await loadAccount();
}

async function selectThread(id) {
  error();
  threadId = id;
  history.replaceState(null, "", id ? "#" + id : location.pathname);
  toggleNav(false);
  renderThread(null, true);
  try {
    await Promise.all([loadThread(true), loadHistory()]);
  } catch (failure) {
    error(failure.message);
  }
}

async function ensureThread() {
  if (threadId) return threadId;
  const { id } = await api("/api/threads", { method: "POST" });
  threadId = id;
  history.replaceState(null, "", "#" + id);
  return id;
}

function formatBytes(value) {
  if (value < 1024) return labels.format(value) + " B";
  if (value < 1024 * 1024) return sizeLabels.format(value / 1024) + " KiB";
  return sizeLabels.format(value / (1024 * 1024)) + " MiB";
}

function number(value) {
  return value === null ? "—" : labels.format(value);
}

async function loadAccount() {
  const usage = await api("/api/account");
  const known = usage.input_tokens !== null || usage.output_tokens !== null;
  const entries = [
    ["Reported tokens", known ? number((usage.input_tokens ?? 0) + (usage.output_tokens ?? 0)) : "—"],
    ["Input tokens", number(usage.input_tokens)],
    ["Output tokens", number(usage.output_tokens)],
    ["Cached input", number(usage.cached_input_tokens)],
    ["Today (UTC)", number(usage.today_tokens) + " / " + number(usage.daily_token_limit)],
    ["File storage", formatBytes(usage.storage_bytes) + " / " + formatBytes(usage.storage_limit_bytes)],
  ];
  element("usage").replaceChildren(...entries.map(([term, detail]) => {
    const row = node("div");
    row.append(node("dt", term), node("dd", detail));
    return row;
  }));
  const note = element("usage-note");
  note.textContent = `Token usage unavailable for ${usage.unreported_turns} task(s).`;
  note.hidden = !usage.unreported_turns;
}

async function toggleDrawer(kind) {
  drawer = drawer === kind ? null : kind;
  for (const [panel, button] of [["file", "show-files"], ["account", "show-account"]]) {
    element(panel + "-panel").hidden = drawer !== panel;
    element(button).setAttribute("aria-expanded", String(drawer === panel));
  }
  if (drawer === "account") {
    toggleNav(false);
    element("close-account").focus();
    try {
      await loadAccount();
    } catch (failure) {
      if (drawer === "account") error(failure.message);
    }
  } else if (drawer === "file") {
    element("close-files").focus();
  }
}

function toggleNav(open) {
  element("sidebar").classList.toggle("open", open);
  element("show-nav").setAttribute("aria-expanded", String(open));
  element("backdrop").hidden = !open;
}

async function refresh() {
  if (refreshing || working || document.hidden) return;
  refreshing = true;
  try {
    if (threadId && busyThread()) await loadThread();
  } catch (failure) {
    error(failure.message);
  } finally {
    refreshing = false;
  }
}

element("composer").addEventListener("submit", async (event) => {
  event.preventDefault();
  const prompt = promptField.value.trim();
  if (!prompt || send.disabled) return;
  working = true;
  syncControls();
  error();
  try {
    const id = await ensureThread();
    await api("/api/threads/" + id + "/turns", {
      method: "POST",
      body: { prompt, model: model.value, effort: effort.value },
    });
    promptField.value = "";
    await Promise.all([loadThread(true), loadHistory()]);
  } catch (failure) {
    error(failure.message);
  } finally {
    working = false;
    syncControls();
  }
});

filesInput.addEventListener("change", async () => {
  if (working || busyThread()) return;
  const files = [...filesInput.files];
  if (!files.length) return;
  working = true;
  syncControls();
  error();
  try {
    const id = await ensureThread();
    for (const file of files) {
      const data = new FormData();
      data.append("file", file);
      await api("/api/threads/" + id + "/files", { method: "POST", body: data });
    }
  } catch (failure) {
    error(failure.message);
  } finally {
    filesInput.value = "";
    working = false;
    try {
      await Promise.all([loadThread(), loadHistory()]);
      if (drawer !== "file") await toggleDrawer("file");
    } catch (failure) {
      error(failure.message);
    }
    syncControls();
  }
});

element("files").addEventListener("click", async (event) => {
  const id = event.target.dataset.file;
  if (!id || uploads.has(id)) return;
  uploads.add(id);
  error();
  try {
    await api("/api/files/" + id, { method: "DELETE" });
    await loadThread();
  } catch (failure) {
    error(failure.message);
  } finally {
    uploads.delete(id);
  }
});

element("delete-thread").addEventListener("click", async () => {
  if (!threadId || working || !window.confirm("Delete this conversation and its files?")) return;
  working = true;
  syncControls();
  try {
    await api("/api/threads/" + threadId, { method: "DELETE" });
    await selectThread(null);
    if (drawer === "account") await loadAccount();
  } catch (failure) {
    error(failure.message);
  } finally {
    working = false;
    syncControls();
  }
});

element("new-thread").addEventListener("click", () => {
  if (!working) selectThread(null);
});
element("history").addEventListener("click", (event) => {
  if (!working && event.target.dataset.thread) selectThread(event.target.dataset.thread);
});
element("show-nav").addEventListener("click", () => toggleNav(!element("sidebar").classList.contains("open")));
element("backdrop").addEventListener("click", () => toggleNav(false));
element("show-account").addEventListener("click", () => toggleDrawer("account"));
element("close-account").addEventListener("click", () => {
  toggleDrawer("account");
  (getComputedStyle(element("show-nav")).display === "none" ? element("show-account") : element("show-nav")).focus();
});
element("show-files").addEventListener("click", () => toggleDrawer("file"));
element("close-files").addEventListener("click", () => {
  toggleDrawer("file");
  element("show-files").focus();
});
element("attach").addEventListener("click", () => filesInput.click());
element("upload-files").addEventListener("click", () => filesInput.click());
element("analyze-shortcut").addEventListener("click", () => {
  if (element("attach").disabled) return;
  promptField.value = "Analyze the attached file and summarize ";
  filesInput.click();
});
model.addEventListener("change", () => modelEfforts(effort.value));
for (const shortcut of document.querySelectorAll("[data-prompt]")) {
  shortcut.addEventListener("click", () => {
    promptField.value = shortcut.dataset.prompt;
    promptField.focus();
  });
}
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    if (drawer) element(drawer === "account" ? "close-account" : "close-files").click();
    if (element("sidebar").classList.contains("open")) {
      toggleNav(false);
      element("show-nav").focus();
    }
  }
  if ((event.metaKey || event.ctrlKey) && event.key === "Enter" && document.activeElement === promptField) {
    element("composer").requestSubmit();
  }
});
document.addEventListener("visibilitychange", refresh);

async function init() {
  const id = location.hash.slice(1);
  await selectThread(/^[0-9a-f]{32}$/.test(id) ? id : null);
  try {
    await loadModels();
  } catch (failure) {
    error(failure.message);
  }
  poll = window.setInterval(refresh, 2000);
  window.setInterval(() => {
    if (!document.hidden && !working) loadModels().catch((failure) => error(failure.message));
  }, 30_000);
}
window.addEventListener("pagehide", () => window.clearInterval(poll));
init();
