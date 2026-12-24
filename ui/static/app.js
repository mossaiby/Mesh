// The page behind ui/web.py. HTML in messages ("html" fields) was made and escaped
// by ui/html.py; everything else is inserted as text.
"use strict";

const $ = (id) => document.getElementById(id);
const scroller = $("scroller"), transcript = $("transcript"), questions = $("questions");
const input = $("input"), popup = $("completions");

// The token arrives in the address once; keep it out of sight but survive a reload.
if (location.hash.length > 1) {
  sessionStorage.setItem("token", location.hash.slice(1));
  history.replaceState(null, "", "/");
}

let socket = null, finished = false, retryDelay = 500;
let busy = false, streams = new Map(), tools = new Map();

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function send(message) {
  if (!socket || socket.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(message));
  return true;
}

function notice(text) {
  $("notice").textContent = text || "";
  $("notice").hidden = !text;
}

// --- scrolling: follow new output only while the reader is at the bottom ---

let following = true;
scroller.addEventListener("scroll", () => {
  following = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40;
  $("latest").hidden = following;
});
function follow() {
  if (following) scroller.scrollTop = scroller.scrollHeight;
  else $("latest").hidden = false;
}
$("latest").onclick = () => { following = true; follow(); $("latest").hidden = true; };
new ResizeObserver(follow).observe(scroller);

// --- messages from Mesh ---

function addCopyButtons(root) {
  for (const pre of root.querySelectorAll("pre")) {
    if (pre.querySelector(".copy")) continue;
    const button = el("button", "copy", "Copy");
    button.type = "button";
    button.onclick = async () => {
      await navigator.clipboard.writeText(pre.querySelector("code").textContent);
      button.textContent = "Copied";
      setTimeout(() => { button.textContent = "Copy"; }, 1200);
    };
    pre.append(button);
  }
}

// Typesetting is cached because the block being written is replaced many times a second.
const typeset = new Map();
function renderMath(root) {
  for (const node of root.querySelectorAll(".math")) {
    const source = node.textContent, displayMode = node.classList.contains("display");
    const key = `${displayMode} ${source}`;
    if (!typeset.has(key)) {
      if (typeset.size > 1000) typeset.clear();
      try {
        typeset.set(key, { html: katex.renderToString(source, { displayMode, strict: false }) });
      } catch (error) {
        typeset.set(key, { error: error.message });
      }
    }
    const { html, error } = typeset.get(key);
    if (html) {
      node.innerHTML = html;
    } else {  // not valid LaTeX: leave the source readable
      node.classList.add("invalid");
      node.title = error;
    }
  }
}

function toolText(html) {
  const node = el("pre", "text");
  node.innerHTML = html;
  return node;
}

function clearAll() {
  transcript.replaceChildren();
  streams.clear();
  tools.clear();
}

const handlers = {
  reset(m) {
    clearAll();
    questions.replaceChildren();
    promptHistory = m.history;
    historyIndex = promptHistory.length;
  },
  clear: clearAll,
  out(m) {
    const node = el("pre", "out");
    node.innerHTML = m.html;
    transcript.append(node);
  },
  user(m) {
    transcript.append(el("div", "user", m.text));
    following = true;
  },
  stream(m) {
    const body = el("div", "md"), blocks = el("div", "blocks"), tail = el("div", "tail");
    body.append(blocks, tail);
    const stream = { blocks, tail };
    if (m.kind === "reasoning") {
      const box = el("details");
      stream.summary = el("summary", "", "Thinking…");
      box.open = m.expanded;
      box.append(stream.summary, body);
      transcript.append(box);
    } else {
      transcript.append(body);
    }
    streams.set(m.id, stream);
  },
  block(m) {
    const stream = streams.get(m.id);
    if (!stream) return;
    const piece = el("template");
    piece.innerHTML = m.html;
    addCopyButtons(piece.content);
    renderMath(piece.content);
    stream.tail.replaceChildren();
    stream.blocks.append(piece.content);
  },
  tail(m) {
    const stream = streams.get(m.id);
    if (!stream) return;
    stream.tail.innerHTML = m.html;
    renderMath(stream.tail);
  },
  whole(m) {
    const stream = streams.get(m.id);
    if (!stream) return;
    stream.blocks.replaceChildren();
    handlers.block(m);
  },
  close(m) {
    const stream = streams.get(m.id);
    if (stream && stream.summary) stream.summary.textContent = `Thought for ${m.seconds} s`;
    streams.delete(m.id);
  },
  tool(m) {
    const box = el("details"), summary = el("summary");
    const status = el("span", "", "running…");
    summary.append(el("b", "", m.name), " ", status, " ", el("span", "", m.summary));
    box.open = m.expanded;
    box.append(summary, el("h4", "", "Arguments"), toolText(m.args || "none"));
    transcript.append(box);
    tools.set(m.id, { box, status });
  },
  tool_result(m) {
    const tool = tools.get(m.id);
    if (!tool) return;
    tool.status.textContent = m.failed ? "failed" : "";
    tool.status.className = m.failed ? "failed" : "";
    tool.box.append(el("h4", "", "Result"), toolText(m.result));
    tools.delete(m.id);
  },
  ask(m) { showQuestion(m); },
  answered(m) {
    const card = document.getElementById(`ask-${m.id}`);
    if (card) {
      const hadFocus = card.contains(document.activeElement);
      card.remove();
      if (hadFocus) (questions.querySelector("input") || input).focus();
    }
    const line = el("div", "answered", `${m.question.split("\n")[0]}  `);
    line.append(el("b", "", m.answer || "(empty)"));
    transcript.append(line);
    updateTitle();
  },
  state(m) {
    if (busy && !m.busy) for (const tool of tools.values()) tool.status.textContent = "interrupted";
    busy = m.busy;
    $("stop").hidden = !busy;
    $("model").textContent = m.model;
    $("mode").textContent = `${m.mode} mode`;
    $("usage").textContent = `${m.tokens_in.toLocaleString()} in, ${m.tokens_out.toLocaleString()} out` +
      (m.cost > 0 ? `, $${m.cost.toFixed(4)}` : "");
    $("queued").replaceChildren(...m.queued.map((text) => el("div", "", `Queued: ${text}`)));
  },
  restore(m) {
    input.value = [m.text, input.value].filter(Boolean).join("\n");
    resizeInput();
  },
  completions(m) { if (m.seq === completionSeq) showCompletions(m.items); },
  bye() {
    finished = true;
    notice("Mesh has exited. You can close this window.");
  },
};

function connect() {
  socket = new WebSocket(`ws://${location.host}/ws`);
  socket.onopen = () => {
    socket.send(sessionStorage.getItem("token") || "");
    retryDelay = 500;
    lastCols = 0;
    reportSize();
  };
  socket.onmessage = (event) => {
    const message = JSON.parse(event.data);
    notice("");
    handlers[message.t](message);
    $("working").hidden = !busy || streams.size > 0 || questions.childElementCount > 0;
    follow();
  };
  socket.onclose = (event) => {
    if (finished) return;
    if (event.code === 4401) {
      notice("This page is not connected to a running Mesh. Open the address Mesh printed when it started.");
      return;
    }
    notice("Connection to Mesh lost, trying again…");
    setTimeout(connect, retryDelay);
    retryDelay = Math.min(retryDelay * 2, 5000);
  };
}

// Mesh lays out tables for this many characters per line.
let lastCols = 0;
function reportSize() {
  const probe = el("pre", "out", "0".repeat(100));
  probe.style.cssText = "position:absolute;visibility:hidden;white-space:pre";
  transcript.append(probe);
  const cols = Math.floor(transcript.clientWidth / (probe.getBoundingClientRect().width / 100));
  probe.remove();
  if (cols !== lastCols && send({ t: "size", cols })) lastCols = cols;
}
let resizeTimer;
addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(reportSize, 200); });

// --- questions ---

function updateTitle() {
  document.title = questions.childElementCount ? "● Mesh needs an answer" : "Mesh";
}

function showQuestion(m) {
  const card = el("section", "ask");
  card.id = `ask-${m.id}`;
  card.tabIndex = -1;
  card.setAttribute("aria-label", "Question from Mesh");
  card.append(el("div", "question", m.question));
  const answer = (value) => send({ t: "answer", id: m.id, value });
  const buttons = el("div", "buttons");
  const button = (label, value) => {
    const node = el("button", "", label);
    node.type = "button";
    node.onclick = () => answer(value);
    buttons.append(node);
  };
  let field = null, afterAppend = null;
  const addField = (placeholder) => {
    field = el("input");
    field.placeholder = placeholder;
    field.setAttribute("aria-label", placeholder);
    card.append(field);
  };

  if (m.kind === "pick") {
    addField("Type to filter");
    const list = el("div", "list");
    let shown = [], selected = 0;
    const draw = () => {
      list.replaceChildren(...shown.map((text, i) => {
        const row = el("div", i === selected ? "item selected" : "item", text);
        row.onclick = () => answer(text);
        return row;
      }));
      const row = list.children[selected];
      if (row) row.scrollIntoView({ block: "nearest" });
    };
    field.oninput = () => {
      const wanted = field.value.toLowerCase();
      shown = m.options.filter((text) => text.toLowerCase().includes(wanted));
      selected = 0;
      draw();
    };
    field.onkeydown = (event) => {
      const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
      if (step && shown.length) {
        selected = (selected + step + shown.length) % shown.length;
        draw();
        event.preventDefault();
      } else if (event.key === "Enter" && shown.length) {
        answer(shown[selected]);
        event.preventDefault();
      }
    };
    card.append(list);
    shown = m.options;
    selected = m.initial;
    afterAppend = draw;
  } else if (m.kind === "confirm") {
    button(m.yes, true);
    button(m.no, false);
  } else {
    for (const option of m.options || []) button(option, option);
    if (m.kind === "text" || m.custom) {
      addField(m.options && m.options.length ? "Or type another answer and press Enter" : "Type your answer and press Enter");
      field.onkeydown = (event) => {
        if (event.key !== "Enter" || event.isComposing) return;
        event.preventDefault();
        if (field.value.trim() || m.kind === "text") answer(field.value.trim());
      };
    }
  }
  if (m.kind !== "confirm" && !(m.options || []).includes("Deny")) button("Cancel", null);
  card.append(buttons);
  card.addEventListener("keydown", (event) => {
    if (event.key === "Escape") { answer(null); event.stopPropagation(); }
  });
  questions.append(card);
  if (afterAppend) afterAppend();
  updateTitle();
  following = true;
  // Focus a text field, never an approval button: a stray Enter must not approve anything.
  if (!input.value) (field || card).focus();
}

// --- message box ---

let promptHistory = [], historyIndex = 0;
let completionSeq = 0, completionItems = [], completionIndex = -1;

function resizeInput() {
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight}px`;
}

function setInput(text) {
  input.value = text;
  resizeInput();
  hideCompletions();
}

function submit() {
  const text = input.value.trim();
  if (!text || !send({ t: "prompt", text })) return;
  promptHistory.push(text);
  historyIndex = promptHistory.length;
  setInput("");
}

function hideCompletions() {
  completionSeq++;
  completionItems = [];
  completionIndex = -1;
  popup.hidden = true;
}

function showCompletions(items) {
  completionItems = items;
  completionIndex = -1;
  popup.hidden = !items.length;
  popup.replaceChildren(...items.map((item, i) => {
    const row = el("div", "item");
    row.setAttribute("role", "option");
    row.append(el("span", "", item.display), el("span", "meta", item.meta));
    row.onmousedown = (event) => { event.preventDefault(); acceptCompletion(i); };
    return row;
  }));
  popup.scrollTop = 0;
}

function selectCompletion(step) {
  const count = completionItems.length;
  completionIndex = completionIndex < 0 ? (step > 0 ? 0 : count - 1) : (completionIndex + step + count) % count;
  [...popup.children].forEach((row, i) => row.classList.toggle("selected", i === completionIndex));
  popup.children[completionIndex].scrollIntoView({ block: "nearest" });
}

function requestCompletions() {
  const before = input.value.slice(0, input.selectionStart);
  completionSeq++;
  if (!before.trim()) return hideCompletions();
  send({ t: "complete", seq: completionSeq, text: before });
}

function acceptCompletion(index) {
  const item = completionItems[index], cursor = input.selectionStart;
  const before = Array.from(input.value.slice(0, cursor));  // Mesh counts characters, not UTF-16 units
  const start = before.slice(0, before.length + item.start).join("") + item.text;
  input.value = start + input.value.slice(cursor);
  input.setSelectionRange(start.length, start.length);
  hideCompletions();
  resizeInput();
}

input.addEventListener("input", () => { resizeInput(); requestCompletions(); });
input.addEventListener("blur", hideCompletions);
input.addEventListener("keydown", (event) => {
  if (event.isComposing) return;
  const { key } = event;
  const open = !popup.hidden;
  const historyStep = { ArrowUp: -1, ArrowDown: 1 }[key];
  if (key === "Enter" && !event.shiftKey && !event.altKey) {
    if (open && completionIndex >= 0) acceptCompletion(completionIndex);
    else submit();
  } else if (key === "Tab" && open && !event.shiftKey) {
    acceptCompletion(Math.max(completionIndex, 0));
  } else if (key === "Escape" && open) {
    hideCompletions();
    event.stopPropagation();
  } else if (historyStep && open) {
    selectCompletion(historyStep);
  } else if (historyStep && (!input.value || input.value === promptHistory[historyIndex])) {
    historyIndex = Math.max(0, Math.min(promptHistory.length, historyIndex + historyStep));
    setInput(promptHistory[historyIndex] || "");
  } else {
    return;
  }
  event.preventDefault();
});

$("composer").onsubmit = (event) => { event.preventDefault(); submit(); input.focus(); };
$("stop").onclick = () => { send({ t: "stop" }); input.focus(); };
$("model").onclick = () => send({ t: "prompt", text: "/switch" });

addEventListener("keydown", (event) => {
  const copying = String(getSelection()) || input.selectionStart !== input.selectionEnd;
  const interrupt = event.key === "Escape" || (event.key === "c" && event.ctrlKey && !copying);
  if (busy && interrupt) { send({ t: "stop" }); event.preventDefault(); }
});

connect();
