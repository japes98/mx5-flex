// MX5-flex desktop window.
//
// This file renders what the engine says. It holds NO install logic and almost no wording: every
// line in the status window, every question and every allowed answer arrives as a JSON event from
// `hrpatch <flow> --json` (see hrpatch/jsonui.py for the protocol). The same file drives macOS and
// Windows; there is nothing platform-specific here.
"use strict";

const $ = (id) => document.getElementById(id);
const T = window.__TAURI__;                       // absent in a plain browser -> demo mode
const el = {
  home: $("home"), run: $("run"), title: $("flow-title"), stop: $("stop"), critical: $("critical"),
  steps: $("steps"), meter: document.querySelector(".meter"), fill: $("bar-fill"),
  activity: $("activity"), elapsed: $("elapsed"), console: $("console"), prompt: $("prompt"),
  result: $("result"), resultTitle: $("result-title"), showLog: $("show-log"), backHome: $("back-home"),
  backupLabel: $("backup-dir-label"), chooseBackup: $("choose-backup"),
};

let st;                                            // per-run state
let backupDir = localStorage.getItem("backupDir") || "";

function reset(flow) {
  st = { flow, logPath: "", steps: [], total: 0, current: 0, pending: new Map(), prompt: null,
         critical: false, busySince: 0, statusText: "", finished: false };
  el.title.textContent = "";
  el.steps.replaceChildren();
  el.console.replaceChildren();
  el.prompt.hidden = el.result.hidden = el.critical.hidden = true;
  el.stop.hidden = false;
  el.meter.classList.remove("busy", "done-ok");
  el.result.classList.remove("ok");
  el.fill.style.width = "0";
  el.activity.textContent = el.elapsed.textContent = "";
}

// ------------------------------------------------------------------ engine bridge
const bridge = T ? {
  start: (flow) => T.core.invoke("start_flow", { flow, backupDir: backupDir || null }),
  answer: (id, answer) => T.core.invoke("answer", { id, answer }),
  stop: (atPrompt) => T.core.invoke("stop", { atPrompt }),
  pickFile: () => T.dialog.open({ multiple: false, directory: false,
    filters: [{ name: "HeadRush updater", extensions: ["zip", "app", "exe", "img"] }, { name: "All files", extensions: ["*"] }] }),
  pickFolder: () => T.dialog.open({ directory: true }),
  reveal: (path) => T.opener.revealItemInDir(path),
  openUrl: (url) => T.opener.openUrl(url),          // in the user's browser; only the pages the app's permissions list
} : demoBridge();

if (T) {
  T.event.listen("engine", (e) => handle(e.payload));
  T.core.invoke("autostart").then((flow) => flow && document.querySelector(`[data-flow=${flow}]`).click());
  T.webview.getCurrentWebview().onDragDropEvent((e) => {
    const isPath = st && st.prompt && st.prompt.kind === "path";
    if (e.payload.type === "over" || e.payload.type === "enter") el.prompt.classList.toggle("over", isPath);
    else if (e.payload.type === "leave") el.prompt.classList.remove("over");
    else if (e.payload.type === "drop" && isPath && e.payload.paths.length) answer(e.payload.paths[0]);
  });
}

// ------------------------------------------------------------------ rendering helpers
const BANNER_ART = /^[\s_\/\\|<>.`'()-]*$/;
const STEP = /^(\d+) of (\d+) - (.+)$/;
const PROGRESS = /^(\s*)(.+?) \.\.\.(?:\s*(.*))?$/;     // "  Building ..." / "  Building ... done (0:39)"

function styled(text, spans) {
  const frag = document.createDocumentFragment();
  let at = 0;
  for (const [a, b, style, url] of [...(spans || [])].sort((x, y) => x[0] - y[0])) {
    if (a < at) continue;
    frag.append(text.slice(at, a));
    const s = document.createElement(style === "link" ? "a" : "span");
    s.className = style; s.textContent = text.slice(a, b);
    if (style === "link") { s.dataset.url = url; s.href = "#"; }
    frag.append(s); at = b;
  }
  frag.append(text.slice(at));
  return frag;
}

function addLine(text, spans, cls) {
  const d = document.createElement("div");
  if (cls) d.className = cls;
  d.append(styled(text, spans));
  const pinned = el.console.scrollHeight - el.console.scrollTop - el.console.clientHeight < 40;
  el.console.append(d);
  if (pinned) el.console.scrollTop = el.console.scrollHeight;
  return d;
}

function setBusy(label) {
  st.busySince = label ? Date.now() : 0;
  st.statusText = "";
  el.meter.classList.toggle("busy", !!label);
  el.activity.textContent = label || "";
  if (!label) el.elapsed.textContent = "";
}

function renderSteps() {
  while (el.steps.children.length < st.total) {
    const li = document.createElement("li");
    li.innerHTML = '<span class="led"></span><span class="name"></span>';
    el.steps.append(li);
  }
  [...el.steps.children].forEach((li, i) => {
    li.className = i + 1 < st.current ? "done" : i + 1 === st.current ? "active" : "";
    li.querySelector(".name").textContent = st.steps[i] || `Step ${i + 1}`;
  });
  const frac = st.total ? (st.current - 1 + 0.5) / st.total : 0;
  el.fill.style.width = `${Math.round(frac * 100)}%`;
}

setInterval(() => {
  if (!st || !st.busySince || st.statusText) return;
  const s = Math.floor((Date.now() - st.busySince) / 1000);
  el.elapsed.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}, 500);

// ------------------------------------------------------------------ events from the engine
function handle(ev) {
  if (!st) return;
  switch (ev.event) {
    case "hello": st.logPath = ev.log || ""; break;
    case "say": onSay(ev.text || "", ev.spans); break;
    case "status": onStatus(ev.text || ""); break;
    case "prompt": onPrompt(ev); break;
    case "log": addLine(ev.text || "", null, "detail"); break;
    case "file": onFile(ev); break;
    case "critical":
      st.critical = !!ev.on; el.critical.hidden = !st.critical; el.stop.hidden = st.critical; stick(); break;
    case "close-blocked":
      el.critical.classList.remove("shake"); void el.critical.offsetWidth; el.critical.classList.add("shake"); break;
    case "exit": onExit(ev.code); break;
  }
}

function onSay(text, spans) {
  const wholeBold = spans && spans.length === 1 && spans[0][2] === "bold" && spans[0][1] - spans[0][0] === text.trim().length;
  if (!el.title.textContent) {                       // the banner, then the flow's own heading
    if (wholeBold) el.title.textContent = text.trim();
    else if (!BANNER_ART.test(text)) addLine(text, spans);
    return;
  }
  const step = wholeBold && text.match(STEP);
  if (step) {
    st.current = +step[1]; st.total = +step[2]; st.steps[st.current - 1] = step[3];
    renderSteps(); setBusy("");
    addLine(text, null, "heading");
    return;
  }
  const m = text.match(PROGRESS);
  if (m) {
    const key = m[2].trim();
    if (/^(done|stopped|found)/.test(m[3] || "")) {  // "... done (0:39)": finish the pending line in place
      const line = st.pending.get(key);
      st.pending.delete(key);
      if (line) { line.replaceChildren(styled(text, spans)); setBusy(""); return; }
    } else {
      st.pending.set(key, addLine(text, spans)); setBusy(key); return;
    }
  }
  addLine(text, spans);
}

// The engine saved a file for the user (the hardware test's "Save report to share"). The engine has
// already said where it is, in words that are safe to copy; this only adds a button that shows
// the file in its folder. The path itself is never drawn in the window.
function onFile(ev) {
  if (!ev.path) return;
  const line = addLine("", null, "saved");
  line.append(button(ev.what === "report" ? "Show the report file" : "Show the file", "ghost", () => bridge.reveal(ev.path)));
  stick();
}

function onStatus(text) {
  const t = text.trim();
  if (!t) { setBusy(""); return; }
  const m = t.match(/^(.*?)(?: \.\.\.)?\s+(\d+:\d\d)$/);
  el.meter.classList.add("busy");
  st.statusText = t;
  el.activity.textContent = m ? m[1] : t;
  el.elapsed.textContent = m ? m[2] : "";
}

function button(label, cls, onClick) {
  const b = document.createElement("button");
  b.className = cls; b.textContent = label; b.addEventListener("click", onClick);
  return b;
}

function onPrompt(p) {
  st.prompt = p;
  setBusy("");
  const q = document.createElement("div");
  q.className = "q";
  q.textContent = p.text.trim().replace(/:$/, "");
  el.prompt.className = "prompt";
  el.prompt.replaceChildren(q);
  if (p.kind === "word") {
    const box = document.createElement("div");
    box.className = "choices";
    for (const w of p.accept) box.append(button(w, "choice", () => answer(w)));
    el.prompt.append(box);
  } else if (p.kind === "path") {
    el.prompt.classList.add("path");
    el.prompt.append(button("Choose file…", "solid", async () => {
      const picked = await bridge.pickFile();
      if (picked) answer(picked);
    }));
  } else {
    const input = document.createElement("input");
    const go = button(p.kind === "exact" ? p.word : "Send", "solid", () => answer(input.value));
    if (p.kind === "exact") {                       // the typed confirmation (FLASH, or TEST)
      el.prompt.classList.add("danger");
      const warn = document.createElement("small");
      warn.textContent = "This is the step that changes your MX5.";
      q.append(warn);
      input.placeholder = "type it here"; input.maxLength = 16; input.autocapitalize = "characters";
      go.disabled = true;                           // convenience only: the engine still checks the word
      input.addEventListener("input", () => { go.disabled = input.value.trim() !== p.word; });
    } else {
      input.className = "line";
    }
    input.spellcheck = false;
    input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !go.disabled) go.click(); });
    el.prompt.append(input, go);
    setTimeout(() => input.focus(), 0);
  }
  el.prompt.hidden = false;
  stick();
}

function answer(value) {
  const p = st.prompt;
  if (!p) return;
  st.prompt = null;
  el.prompt.hidden = true;
  addLine(`› ${p.kind === "path" ? value.split(/[\\/]/).pop() : value}`, null, "answer");
  bridge.answer(p.id, String(value));
}

function onExit(code) {
  st.finished = true; st.prompt = null;
  setBusy("");
  el.prompt.hidden = el.critical.hidden = true;
  el.stop.hidden = true;
  const ok = code === 0;
  if (ok) { st.current = st.total + 1; renderSteps(); el.fill.style.width = "100%"; el.meter.classList.add("done-ok"); }
  el.result.classList.toggle("ok", ok);
  el.resultTitle.textContent = ok ? "Finished" : "Stopped";
  el.backHome.textContent = ok ? "Finish" : "Back to start";    // either way it returns to the start screen
  el.showLog.hidden = !st.logPath;
  el.result.hidden = false;
  stick();
}

// keep the newest line in view when a panel appears and the status window shrinks
function stick() { requestAnimationFrame(() => { el.console.scrollTop = el.console.scrollHeight; }); }

// ------------------------------------------------------------------ buttons
function showBackupDir() { el.backupLabel.textContent = backupDir || "your home folder"; }
showBackupDir();

el.chooseBackup.addEventListener("click", async () => {
  const dir = await bridge.pickFolder();
  if (dir) { backupDir = dir; localStorage.setItem("backupDir", dir); showBackupDir(); }
});

for (const card of document.querySelectorAll("[data-flow]")) {      // the cards (Upgrade, Revert, Check) and the USB test
  card.addEventListener("click", async () => {
    reset(card.dataset.flow);
    el.home.hidden = true; el.run.hidden = false;
    try { await bridge.start(card.dataset.flow); }
    catch (e) { addLine(String(e), null, "red"); onExit(1); }
  });
}

el.stop.addEventListener("click", async () => {
  try { await bridge.stop(!!st.prompt); } catch (e) { addLine(String(e), null, "red"); }
});
el.backHome.addEventListener("click", () => { el.run.hidden = true; el.home.hidden = false; st = null; });
el.showLog.addEventListener("click", () => bridge.reveal(st.logPath));
// Every link, on the start screen and in what the engine says, opens in the user's browser. The
// window itself never goes anywhere and nothing is ever downloaded by the app.
document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-url]");
  if (!a) return;
  e.preventDefault();
  bridge.openUrl(a.dataset.url);
});
document.addEventListener("keydown", (e) => {       // Cmd/Ctrl+D: show the build's own detail lines
  if ((e.metaKey || e.ctrlKey) && e.key === "d") el.console.classList.toggle("show-details");
});

// ------------------------------------------------------------------ demo mode (plain browser only)
// Replays a recorded engine event stream so the window can be designed and screenshotted without
// Tauri or an MX5:  ui/index.html?flow=install&auto=5  (auto-answers the first 5 prompts).
function demoBridge() {
  const q = new URLSearchParams(location.search);
  const auto = +(q.get("auto") || 0), pace = +(q.get("pace") || 12);
  const answers = { path: "/Users/you/Downloads/HeadRush Updater - Mac.zip", word: null, exact: "FLASH" };
  let waiting = null;
  async function play(flow) {
    const lines = (await (await fetch(`demo/${flow}.jsonl`)).text()).split("\n").filter(Boolean);
    for (const line of lines) {
      const ev = JSON.parse(line);
      handle(ev);
      if (ev.event === "prompt") {
        if (ev.id <= auto) answer(answers[ev.kind] ?? (ev.accept.includes("yes") ? "yes" : ev.accept[ev.accept.length - 1]));
        await new Promise((r) => { waiting = r; if (ev.id <= auto) r(); });
      } else {
        const slow = ev.event === "say" && /\.\.\.$/.test(ev.text);      // linger on "Building ..."
        await new Promise((r) => setTimeout(r, slow ? pace * 150 : pace));
      }
    }
  }
  if (q.get("flow")) window.addEventListener("load", () => document.querySelector(`[data-flow=${q.get("flow")}]`).click());
  return {
    start: (flow) => { play(flow); return Promise.resolve(); },
    answer: () => waiting && waiting(),
    stop: () => handle({ event: "exit", code: 1 }),
    pickFile: () => Promise.resolve(answers.path),
    pickFolder: () => Promise.resolve("/Users/you/Documents"),
    reveal: () => {},
    openUrl: (url) => window.open(url, "_blank", "noopener"),
  };
}
