"use strict";

// ---------------------------------------------------------------- helpers

const $ = (selector, root = document) => root.querySelector(selector);
let strings = {};
const tr = (key, values = {}) =>
  (strings[key] || key).replace(/\{(\w+)\}/g, (all, name) => (name in values ? values[name] : all));

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children);
  return node;
}

function iconButton(symbol, key, onclick, className = "") {
  return el("button", { type: "button", className, title: tr(key), ariaLabel: tr(key), onclick }, symbol);
}

function remember(key, value) {
  try { localStorage.setItem(`wildcam.${key}`, JSON.stringify(value)); } catch { /* private window */ }
}

function recall(key, fallback) {
  try {
    const value = JSON.parse(localStorage.getItem(`wildcam.${key}`));
    return value === null ? fallback : value;
  } catch { return fallback; }
}

let noticeTimer = 0;
function notice(text, error = false) {
  const node = $("#notice");
  node.textContent = text;
  node.className = error ? "error" : "";
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { node.textContent = ""; }, error ? 15000 : 8000);
}

async function api(method, path, data) {
  const options = { method };
  if (data !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(data);
  }
  const response = await fetch(path, options);
  if (response.status === 401) {
    location.replace("/login");
    throw new Error("401");
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(result.error || `${response.status}`);
  return result;
}

// Run an action; failures become a notice.
async function attempt(action) {
  try { return await action(); } catch (error) { notice(error.message, true); return undefined; }
}

function openDialog(title, content, actions) {
  const dialog = $("#dialog");
  dialog.replaceChildren(el("h2", {}, title), content, el("div", { className: "actions" }, ...actions));
  if (!dialog.open) dialog.showModal();
}
const closeDialog = () => $("#dialog").close();

function ask(text) {
  return new Promise((resolve) => {
    const dialog = $("#dialog");
    let answer = false;
    openDialog(tr("dialog.title.confirm"), el("p", {}, text), [
      el("button", { type: "button", onclick: closeDialog }, tr("web.cancel")),
      el("button", { type: "button", className: "primary", onclick: () => { answer = true; closeDialog(); } }, "OK"),
    ]);
    dialog.addEventListener("close", () => resolve(answer), { once: true });
  });
}

// ------------------------------------------------------------------ state

let cameras = [];
let loaded = false;
const status = new Map();
let shown = recall("shown", []);          // ticked cameras, several in the large view
let single = recall("single", null);      // clicked camera, used while none is ticked
let expanded = null;                      // key of the maximized tile
let quality = recall("quality", "medium");
let padOpen = recall("pad", true);
const closedLenses = new Set();
const started = new Set(shown.length ? shown : single === null ? [] : [single]);

const cameraById = (id) => cameras.find((camera) => camera.id === id);
const stateOf = (id) => status.get(id) || { running: false, connected: false, recording: false, message: "", proxy: "" };

// -------------------------------------------------------------- WebSocket

let socket = null;
let retryDelay = 1000;

function send(message) {
  if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
}

function connect() {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  const current = new WebSocket(`${scheme}://${location.host}/ws`);
  socket = current;
  current.binaryType = "arraybuffer";
  current.onopen = () => {
    retryDelay = 1000;
    $("#offline").hidden = true;
    for (const picture of pictures.values()) picture.queue = Promise.resolve();
    sendWatch();
    sendViews();
  };
  current.onmessage = (event) => {
    if (typeof event.data === "string") onMessage(JSON.parse(event.data));
    else onFrame(event.data, current);
  };
  current.onclose = () => {
    stopPtz();
    $("#offline").hidden = false;
    // A 401 here leads to the sign-in page.
    setTimeout(() => {
      api("GET", "/api/settings").catch(() => {}).finally(connect);
    }, retryDelay);
    retryDelay = Math.min(retryDelay * 2, 15000);
  };
}

function onMessage(message) {
  if (message.type === "cameras") {
    cameras = message.cameras;
    const ids = new Set(cameras.map((camera) => camera.id));
    shown = shown.filter((id) => ids.has(id));
    if (!ids.has(single)) single = null;
    for (const id of [...started]) if (!ids.has(id)) started.delete(id);
    for (const id of [...status.keys()]) if (!ids.has(id)) status.delete(id);
    if (!loaded) {
      loaded = true;
      sendWatch();
    }
    renderList();
    renderTiles();
  } else if (message.type === "status") {
    status.set(message.camera, message);
    updateStatus(message.camera);
  } else if (message.type === "stopped") {
    started.delete(message.camera);
  } else if (message.type === "notice") {
    notice(message.text, message.error);
  } else if (message.type === "stats") {
    showStats(message);
  } else if (message.type === "scan") {
    onScan(message);
  } else if (message.type === "found") {
    onFound(message.camera);
  }
}

// What this page needs. A hidden page needs nothing: battery cameras may sleep.
function sendWatch() {
  if (loaded) send({ type: "watch", cameras: document.hidden ? [] : [...started] });
}

function start(id) {
  // Send the list without the camera first: only a new entry counts as a start,
  // and the camera may have given up on its own (e.g. wrong password).
  if (started.delete(id) && !stateOf(id).running) sendWatch();
  started.add(id);
  sendWatch();
}

// --------------------------------------------------------------- pictures

let nextPictureId = 1;
const pictures = new Map();

class Picture {
  constructor(camera, half, options = {}) {
    this.id = nextPictureId++;
    this.camera = camera;
    this.half = half;
    this.fps = options.fps || 15;
    this.small = Boolean(options.small);
    this.paused = false;
    this.crop = null;
    this.queue = Promise.resolve();
    this.canvas = el("canvas", { width: 16, height: 9 });
    this.onframe = null;
    pictures.set(this.id, this);
    resizeObserver.observe(this.canvas);
  }

  clear() {
    this.canvas.getContext("2d").clearRect(0, 0, this.canvas.width, this.canvas.height);
  }

  remove() {
    resizeObserver.unobserve(this.canvas);
    pictures.delete(this.id);
  }
}

const resizeObserver = new ResizeObserver(() => sendViews());

let viewsPending = false;
function sendViews() {
  if (viewsPending) return;
  viewsPending = true;
  setTimeout(() => {
    viewsPending = false;
    const views = [];
    if (!document.hidden) {
      for (const p of pictures.values()) {
        const width = Math.round(p.canvas.clientWidth * (window.devicePixelRatio || 1));
        if (width > 0 && !p.paused) {
          views.push({ id: p.id, camera: p.camera, half: p.half, crop: p.crop, fps: p.fps,
            width: p.small ? Math.min(width, 480) : width, quality: p.small ? "low" : quality });
        }
      }
    }
    send({ type: "views", views });
  }, 30);
}

function onFrame(buffer, from) {
  const header = new DataView(buffer);
  const id = header.getUint32(0);
  const acknowledge = () => { if (from === socket) send({ type: "ack", view: id }); };
  const picture = pictures.get(id);
  if (!picture) {
    acknowledge();
    return;
  }
  const blob = new Blob([new Uint8Array(buffer, 8)], { type: "image/jpeg" });
  // One after the other, so that frames cannot overtake each other.
  picture.queue = picture.queue.then(async () => {
    try {
      const bitmap = await createImageBitmap(blob);
      if (stateOf(picture.camera).connected && !picture.paused) {
        const { canvas } = picture;
        if (canvas.width !== bitmap.width || canvas.height !== bitmap.height) {
          canvas.width = bitmap.width;
          canvas.height = bitmap.height;
        }
        canvas.getContext("2d").drawImage(bitmap, 0, 0);
        if (picture.onframe) picture.onframe();
      }
      bitmap.close();
    } catch { /* a damaged picture, the next one follows */ } finally {
      acknowledge();
    }
  });
}

// The part of the canvas element that shows the picture (object-fit: contain).
function pictureRect(canvas) {
  const box = canvas.getBoundingClientRect();
  const scale = Math.min(box.width / canvas.width, box.height / canvas.height);
  const width = canvas.width * scale;
  const height = canvas.height * scale;
  return { left: box.left + (box.width - width) / 2, top: box.top + (box.height - height) / 2, width, height };
}

const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

// ------------------------------------------------------------ camera list

const cards = new Map();

function renderList() {
  const list = $("#list");
  const scroll = list.scrollTop;
  for (const card of cards.values()) card.picture.remove();
  cards.clear();
  list.replaceChildren(...cameras.map(makeCard));
  list.scrollTop = scroll;
  for (const camera of cameras) updateStatus(camera.id);
  updateThumbs();
}

// A camera visible in the large view gets no second picture in the list. Those
// behind an expanded tile do.
function updateThumbs() {
  const large = new Set([...tiles.values()].map((tile) => tile.camera));
  for (const [id, card] of cards) {
    const paused = large.has(id);
    if (paused && !card.picture.paused) card.picture.clear();
    card.picture.paused = paused;
    card.away.hidden = !paused;
  }
  sendViews();
}

function makeCard(camera) {
  const { id } = camera;
  const picture = new Picture(id, "full", { fps: 2, small: true });
  const away = el("span", { className: "away", hidden: true }, tr("camera.preview.shown_large"));
  const check = el("input", { type: "checkbox", checked: shown.includes(id), title: tr("web.show"),
    ariaLabel: `${camera.name}: ${tr("web.show")}`, onchange: () => setShown(id, check.checked) });
  const state = el("span", { className: "state" });
  const name = el("span", { className: "name", draggable: true }, camera.name + (camera.battery ? " 🔋" : ""));
  const toggle = iconButton("▶", "web.start", () => {
    if (!stateOf(id).running) start(id);
    else attempt(() => api("POST", `/api/cameras/${id}/stop`));
  });
  const record = iconButton("●", "web.record", () => attempt(() =>
    api("POST", `/api/cameras/${id}/record`, { enabled: !stateOf(id).recording })));
  const shot = iconButton("📷", "web.snapshot", () => attempt(() => api("POST", `/api/cameras/${id}/snapshot`)));
  const ai = iconButton("AI", "web.ai", async () => {
    const enabled = !camera.detection_enabled;
    if (enabled && camera.battery && !(await ask(tr("web.confirm_battery", { name: camera.name })))) return;
    attempt(() => api("POST", `/api/cameras/${id}/detection`, { enabled }));
  }, camera.detection_enabled ? "active" : "");
  const edit = iconButton("✎", "web.edit", () => editCamera(camera));
  const remove = iconButton("🗑", "web.remove", async () => {
    if (await ask(tr("web.confirm_remove", { name: camera.name }))) {
      attempt(() => api("DELETE", `/api/cameras/${id}`));
    }
  });
  const node = el("div", { className: "card" },
    el("div", { className: "info" }, check, name, state),
    el("button", { type: "button", className: "thumb", title: camera.name, ariaLabel: camera.name,
      onclick: () => select(id) }, picture.canvas, away),
    el("div", { className: "buttons" }, toggle, record, shot, ai, edit, remove));
  name.addEventListener("dragstart", (event) => event.dataTransfer.setData("text/wildcam", String(id)));
  node.addEventListener("dragover", (event) => {
    if (!event.dataTransfer.types.includes("text/wildcam")) return;
    event.preventDefault();
    node.classList.add("drop");
  });
  node.addEventListener("dragleave", () => node.classList.remove("drop"));
  node.addEventListener("drop", (event) => {
    event.preventDefault();
    node.classList.remove("drop");
    const moved = Number(event.dataTransfer.getData("text/wildcam"));
    if (!moved || moved === id) return;
    const ids = cameras.map((item) => item.id);
    const target = ids.indexOf(id);
    ids.splice(ids.indexOf(moved), 1);
    ids.splice(target, 0, moved);
    attempt(() => api("PUT", "/api/order", { ids }));
  });
  cards.set(id, { node, picture, away, state, toggle, record, shot });
  return node;
}

function updateStatus(id) {
  const camera = cameraById(id);
  const card = cards.get(id);
  if (!camera || !card) return;
  const s = stateOf(id);
  const proxy = !s.running && s.proxy ? tr(`proxy.status.${s.proxy}`) : "";
  card.state.textContent = proxy || s.message || tr("camera.status.offline");
  card.state.className = `state ${s.connected ? "on" : s.running ? "bad" : ""}`;
  card.toggle.textContent = s.running ? "■" : "▶";
  card.toggle.title = card.toggle.ariaLabel = tr(s.running ? "web.stop" : "web.start");
  card.record.disabled = !s.connected && !s.recording;
  card.record.classList.toggle("recording", s.recording);
  card.shot.disabled = !s.connected;
  card.node.classList.toggle("selected", displayed().includes(id));
  card.node.classList.toggle("detecting", camera.detection_enabled);
  card.node.classList.toggle("alarm", Boolean(s.connected && s.alarm));
  if (!s.connected) card.picture.clear();
  for (const tile of tiles.values()) if (tile.camera === id) tile.update();
  updateToolbar();
}

function updateToolbar() {
  const active = cameras.filter((camera) => stateOf(camera.id).running).length;
  $("#count").textContent = tr("label.camera_count", { total: cameras.length, active });
  const recording = cameras.some((camera) => stateOf(camera.id).recording);
  const button = $("#record-all");
  button.textContent = tr(recording ? "btn.record_all_stop" : "btn.record_all");
  button.classList.toggle("recording", recording);
}

function showStats(stats) {
  const focus = displayed().length === 1 ? displayed()[0] : null;
  const rates = Object.values(stats.fps);
  let fps = "–";
  if (focus !== null && stats.fps[focus] !== undefined) fps = stats.fps[focus].toFixed(1);
  else if (rates.length) fps = `Σ ${Math.round(rates.reduce((a, b) => a + b, 0))}`;
  $("#stats").textContent = tr("label.stats",
    { mem: stats.memory, down: stats.down, up: stats.up, total: stats.total, fps });
}

// -------------------------------------------------------------- large view

const tiles = new Map();
const displayed = () => (shown.length ? shown : single === null ? [] : [single]);

function select(id) {
  closedLenses.delete(`${id}:upper`);
  closedLenses.delete(`${id}:lower`);
  if (!shown.length) {
    single = id;
    expanded = null;
  } else if (!shown.includes(id)) {
    shown.push(id);
  }
  showSelection(id);
}

function setShown(id, on) {
  shown = shown.filter((other) => other !== id);
  if (on) shown.push(id);
  closedLenses.delete(`${id}:upper`);
  closedLenses.delete(`${id}:lower`);
  expanded = null;
  showSelection(on ? id : null);
}

function showSelection(id) {
  remember("shown", shown);
  remember("single", single);
  if (id !== null) start(id);
  renderList();
  renderTiles();
}

function closeTile(tile) {
  if (tile.half !== "full") {
    closedLenses.add(tile.key);
    if (["upper", "lower"].some((half) => !closedLenses.has(`${tile.camera}:${half}`))) {
      expanded = null;
      renderTiles();
      return;
    }
  }
  expanded = null;
  shown = shown.filter((id) => id !== tile.camera);
  if (single === tile.camera) single = null;
  showSelection(null);
}

function renderTiles() {
  stopPtz();
  const wanted = [];
  for (const id of displayed()) {
    const camera = cameraById(id);
    if (!camera) continue;
    for (const half of camera.split ? ["upper", "lower"] : ["full"]) {
      const key = `${id}:${half}`;
      if (!closedLenses.has(key)) wanted.push([key, id, half]);
    }
  }
  if (!wanted.some(([key]) => key === expanded)) expanded = null;
  const visible = expanded ? wanted.filter(([key]) => key === expanded) : wanted;
  const keys = new Set(visible.map(([key]) => key));
  for (const [key, tile] of tiles) {
    if (!keys.has(key)) {
      tile.picture.remove();
      tiles.delete(key);
    }
  }
  const nodes = visible.map(([key, id, half]) => {
    if (!tiles.has(key)) tiles.set(key, new Tile(key, id, half));
    return tiles.get(key).node;
  });
  const container = $("#tiles");
  container.style.gridTemplateColumns = `repeat(${Math.max(1, Math.ceil(Math.sqrt(nodes.length)))}, minmax(0, 1fr))`;
  container.replaceChildren(...(nodes.length ? nodes : [el("p", { className: "empty" }, tr("big.select_camera"))]));
  for (const tile of tiles.values()) {
    tile.setPad(expanded === tile.key || (visible.length === 1 && tile.half === "full"));
    tile.update();
  }
  updateThumbs();
}

class Tile {
  constructor(key, camera, half) {
    this.key = key;
    this.camera = camera;
    this.half = half;
    this.drag = null;
    this.picture = new Picture(camera, half);
    this.canvas = this.picture.canvas;
    this.title = el("span", { className: "title" });
    this.text = el("div", { className: "text" });
    this.pad = null;
    this.selection = el("div", { className: "selection", hidden: true });
    this.node = el("div", { className: "tile" }, this.canvas, this.text, this.selection,
      el("div", { className: "bar" }, this.title,
        iconButton("−", "web.zoom_out", () => this.zoom(0.8)),
        iconButton("+", "web.zoom_in", () => this.zoom(1.25)),
        iconButton("▢", "web.zoom_reset", () => this.setCrop(null)),
        iconButton("⛶", "web.expand", () => this.expand()),
        iconButton("✕", "web.close", () => closeTile(this))));
    this.picture.onframe = () => { this.text.hidden = true; };
    this.canvas.addEventListener("wheel", (event) => {
      event.preventDefault();
      const point = this.point(event);
      if (point && event.deltaY) this.zoom(event.deltaY < 0 ? 1.25 : 0.8, point);
    }, { passive: false });
    this.canvas.addEventListener("dblclick", () => {
      if (this.picture.crop) this.setCrop(null);
      else this.expand();
    });
    this.canvas.addEventListener("pointerdown", (event) => this.dragStart(event));
    this.canvas.addEventListener("pointermove", (event) => this.dragMove(event));
    this.canvas.addEventListener("pointerup", (event) => this.dragEnd(event));
    this.canvas.addEventListener("pointercancel", () => this.dragCancel());
  }

  update() {
    const camera = cameraById(this.camera);
    if (!camera) return;
    const s = stateOf(this.camera);
    const lens = this.half === "full" ? "" : ` · ${tr(`web.${this.half}`)}`;
    this.title.textContent = (s.recording ? "🔴 REC " : "") + camera.name + lens;
    this.node.classList.toggle("detecting", camera.detection_enabled);
    this.node.classList.toggle("alarm", Boolean(s.connected && s.alarm));
    if (!s.connected) {
      this.picture.clear();
      this.setCrop(null);
      this.text.hidden = false;
      this.text.textContent = s.message || tr("camera.preview.waiting");
      if (this.pad) stopPtz();
    }
  }

  expand() {
    expanded = expanded === this.key ? null : this.key;
    renderTiles();
  }

  // Relative position of the pointer in the picture, null beside it.
  point(event) {
    const rect = pictureRect(this.canvas);
    const x = (event.clientX - rect.left) / rect.width;
    const y = (event.clientY - rect.top) / rect.height;
    return x >= 0 && x <= 1 && y >= 0 && y <= 1 ? [x, y] : null;
  }

  // The server cuts the region out of the full-resolution frame.
  setCrop(crop) {
    if (crop && crop[2] >= 0.999 && crop[3] >= 0.999) crop = null;
    if (crop === null && this.picture.crop === null) return;
    this.picture.crop = crop;
    this.canvas.classList.toggle("zoomed", crop !== null);
    sendViews();
  }

  zoom(factor, [ax, ay] = [0.5, 0.5]) {
    const [x, y, w, h] = this.picture.crop || [0, 0, 1, 1];
    const nw = clamp(w / factor, 0.02, 1);
    const nh = clamp(h / factor, 0.02, 1);
    this.setCrop([clamp(x + ax * (w - nw), 0, 1 - nw), clamp(y + ay * (h - nh), 0, 1 - nh), nw, nh]);
  }

  // Mouse/pen: drag a rectangle to zoom in. Touch: move the zoomed picture.
  dragStart(event) {
    const point = this.point(event);
    if (!point || event.button !== 0 || !stateOf(this.camera).connected) return;
    const touch = event.pointerType === "touch";
    if (touch && !this.picture.crop) return;
    this.canvas.setPointerCapture(event.pointerId);
    this.drag = { touch, x: event.clientX, y: event.clientY, crop: this.picture.crop };
  }

  dragMove(event) {
    if (!this.drag) return;
    const rect = pictureRect(this.canvas);
    if (this.drag.touch) {
      const [x, y, w, h] = this.drag.crop;
      this.setCrop([clamp(x - ((event.clientX - this.drag.x) / rect.width) * w, 0, 1 - w),
        clamp(y - ((event.clientY - this.drag.y) / rect.height) * h, 0, 1 - h), w, h]);
      return;
    }
    const box = this.node.getBoundingClientRect();
    const area = this.dragArea(event, rect);
    Object.assign(this.selection.style, { left: `${area.left - box.left}px`, top: `${area.top - box.top}px`,
      width: `${area.width}px`, height: `${area.height}px` });
    this.selection.hidden = false;
  }

  dragArea(event, rect) {
    const x = clamp(event.clientX, rect.left, rect.left + rect.width);
    const y = clamp(event.clientY, rect.top, rect.top + rect.height);
    return { left: Math.min(x, this.drag.x), top: Math.min(y, this.drag.y),
      width: Math.abs(x - this.drag.x), height: Math.abs(y - this.drag.y) };
  }

  dragEnd(event) {
    if (this.drag && !this.drag.touch) {
      const rect = pictureRect(this.canvas);
      const area = this.dragArea(event, rect);
      if (area.width >= 8 && area.height >= 8) {
        const [x, y, w, h] = this.picture.crop || [0, 0, 1, 1];
        this.setCrop([x + ((area.left - rect.left) / rect.width) * w, y + ((area.top - rect.top) / rect.height) * h,
          Math.max(0.02, (area.width / rect.width) * w), Math.max(0.02, (area.height / rect.height) * h)]);
      }
    }
    this.dragCancel();
  }

  dragCancel() {
    this.drag = null;
    this.selection.hidden = true;
  }

  setPad(allowed) {
    if (this.pad) this.pad.remove();
    this.pad = null;
    const camera = cameraById(this.camera);
    if (!allowed || !camera || !camera.ptz || this.half === "upper") return;
    const cross = el("div", { className: "cross", hidden: !padOpen });
    for (const [direction, symbol] of [["up", "▲"], ["left", "◀"], ["right", "▶"], ["down", "▼"]]) {
      const button = iconButton(symbol, `ptz.${direction}`, () => {}, direction);
      button.addEventListener("pointerdown", (event) => {
        if (event.button !== 0) return;
        button.setPointerCapture(event.pointerId);
        movePtz(this.camera, direction);
      });
      for (const name of ["pointerup", "pointercancel", "lostpointercapture"]) button.addEventListener(name, stopPtz);
      button.addEventListener("contextmenu", (event) => event.preventDefault());
      cross.append(button);
    }
    cross.append(iconButton("■", "ptz.stop", () => send({ type: "ptz_stop" }), "stop"));
    this.pad = el("div", { className: "ptz" }, cross, iconButton("✥", "ptz.toggle", () => {
      padOpen = !padOpen;
      remember("pad", padOpen);
      stopPtz();
      cross.hidden = !padOpen;
    }));
    this.node.append(this.pad);
  }
}

// -------------------------------------------------------------------- PTZ

let ptzTimer = 0;

function movePtz(camera, direction) {
  stopPtz();
  send({ type: "ptz_move", camera, direction });
  // Without this sign of life the server stops the camera by itself.
  ptzTimer = setInterval(() => send({ type: "ptz_keep" }), 400);
}

function stopPtz() {
  if (!ptzTimer) return;
  clearInterval(ptzTimer);
  ptzTimer = 0;
  send({ type: "ptz_stop" });
}

window.addEventListener("blur", stopPtz);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) stopPtz();
  sendWatch();
  sendViews();
});

// ------------------------------------------------------------------ forms

function field(label, props = {}, className = "") {
  const input = props.options
    ? el("select", {}, ...props.options.map((value) => el("option", { value }, value)))
    : el("input", { type: "text", autocomplete: "off", ...props });
  if (props.options) input.value = props.value;
  const text = el("span", {}, label);
  const node = el("label", { className: props.type === "checkbox" ? `check ${className}` : className },
    ...(props.type === "checkbox" ? [input, text] : [text, input]));
  return { node, input };
}

const fieldGrid = (fields) => el("div", { className: "fields" }, ...fields.map((item) => item.node));
const list = (text) => text.split(",").map((item) => item.trim()).filter(Boolean);

function connectionForm(connection, editing) {
  const f = {
    type: field(tr("web.type"), { options: ["rtsp", "rtsps", "netvue", "v380"], value: connection.type }),
    host: field(tr("web.host"), { value: connection.host }),
    port: field(tr("web.port"), { type: "number", min: 1, max: 65535, value: connection.port }),
    username: field(tr("web.user"), { value: connection.username }),
    password: field(tr("web.password"), { type: "password", autocomplete: "new-password",
      placeholder: editing && connection.has_password ? tr("web.keep_password") : "" }),
    path: field(tr("web.path"), { value: connection.path, placeholder: "h264Preview_01_main" }),
    device_id: field(tr("web.device_id"), { value: connection.device_id, inputMode: "numeric" }),
  };
  const ports = { rtsp: 554, rtsps: 322, netvue: 5555, v380: 8800 };
  const adapt = () => {
    const type = f.type.input.value;
    f.path.node.hidden = !type.startsWith("rtsp");
    f.device_id.node.hidden = type !== "v380";
  };
  f.type.input.addEventListener("change", () => {
    f.port.input.value = ports[f.type.input.value];
    adapt();
  });
  adapt();
  return {
    node: fieldGrid(Object.values(f)),
    value: () => Object.fromEntries(Object.entries(f).map(([key, item]) => [key, item.input.value])),
  };
}

function cameraForm(title, camera, save) {
  const editing = Boolean(camera);
  const connection = camera ? camera.connection
    : { type: "rtsp", host: "", port: 554, username: "", path: "", device_id: "", has_password: false, proxied: false };
  const name = field(tr("label.name"), { value: camera ? camera.name : "" });
  const uid = field("UID", { value: camera ? camera.uid : "" });
  const model = field(tr("web.model"), { value: camera ? camera.model : "" });
  const ptz = field(tr("web.ptz"), { type: "checkbox", checked: Boolean(camera && camera.ptz) });
  const change = field(tr("web.change_connection"), { type: "checkbox", checked: !editing }, "wide");
  const parts = connectionForm(connection, editing);
  const url = field(tr("web.full_url"), { placeholder: "rtsp://user:password@192.168.1.100:554/path" }, "wide");
  const section = el("div", { hidden: editing });
  if (connection.proxied) section.append(el("p", {}, tr("web.proxy_hint")));
  else section.append(parts.node);
  section.append(fieldGrid([url]));
  change.input.addEventListener("change", () => { section.hidden = !change.input.checked; });
  const error = el("p", { className: "error", role: "alert" });
  openDialog(title, el("div", {}, fieldGrid(editing ? [name, uid, model, ptz, change] : [name, uid, model]),
    section, error), [
    el("button", { type: "button", onclick: closeDialog }, tr("web.cancel")),
    el("button", { type: "button", className: "primary", onclick: async () => {
      const data = { name: name.input.value, uid: uid.input.value, model: model.input.value };
      if (editing) data.ptz = ptz.input.checked;
      if (change.input.checked) {
        if (url.input.value.trim()) data.url = url.input.value.trim();
        else if (!connection.proxied) data.connection = parts.value();
      }
      try {
        await save(data);
        closeDialog();
      } catch (problem) {
        error.textContent = problem.message;
      }
    } }, tr("web.save")),
  ]);
}

const editCamera = (camera) => cameraForm(tr("dialog.edit.title"), camera,
  (data) => api("PUT", `/api/cameras/${camera.id}`, data));
const addCamera = () => cameraForm(tr("btn.add"), null, (data) => api("POST", "/api/cameras", data));

// -------------------------------------------------------------- discovery

let scan = null;

async function openScan() {
  const { network } = await api("GET", "/api/scan");
  const fields = [
    field(tr("web.network"), { value: network }),
    field(tr("web.user"), { value: "admin" }),
    field(tr("web.password"), { type: "password", autocomplete: "new-password" }),
  ];
  const progress = el("progress", { max: 100, value: 0 });
  const text = el("p", {});
  const rows = el("tbody");
  const run = el("button", { type: "button", className: "primary", onclick: () => attempt(async () => {
    rows.replaceChildren();
    scan.boxes.clear();
    const [net, user, password] = fields.map((item) => item.input.value);
    await api("POST", "/api/scan", { network: net, username: user, password });
    run.disabled = true;
  }) }, tr("web.scan_start"));
  const stop = el("button", { type: "button", onclick: () => attempt(() => api("DELETE", "/api/scan")) },
    tr("web.scan_stop"));
  const add = el("button", { type: "button", onclick: () => attempt(async () => {
    const ips = [...scan.boxes].filter(([, box]) => box.checked && !box.disabled).map(([ip]) => ip);
    const result = await api("POST", "/api/scan/add", { ips });
    closeDialog();
    const hints = [tr("web.added", { count: result.added })];
    if (result.proxied) hints.push(tr("dialog.discovery.proxy_hint", { count: result.proxied }));
    if (result.netvue.length) hints.push(tr("web.netvue_key", { cameras: result.netvue.join(", ") }));
    if (result.battery.length) hints.push(`🔋 ${result.battery.join(", ")}`);
    notice(hints.join(" "));
  }) }, tr("web.add_selected"));
  scan = { progress, text, rows, run, boxes: new Map() };
  openDialog(tr("btn.discover"), el("div", {}, fieldGrid(fields),
    el("div", { className: "toolbar" }, run, stop), progress, text, el("table", {}, rows)),
  [el("button", { type: "button", onclick: closeDialog }, tr("web.close")), add]);
}

function onScan(message) {
  if (!scan) return;
  scan.progress.value = message.progress;
  scan.text.textContent = message.done ? tr("web.scan_done", { count: message.count }) : message.message;
  if (message.done) scan.run.disabled = false;
}

function onFound(found) {
  if (!scan) return;
  const box = el("input", { type: "checkbox", checked: !found.match, disabled: Boolean(found.match),
    ariaLabel: found.ip });
  scan.boxes.set(found.ip, box);
  scan.rows.append(el("tr", {}, el("td", {}, box), el("td", {}, found.ip), el("td", {}, found.name),
    el("td", {}, [found.manufacturer, found.model].filter(Boolean).join(" ")),
    el("td", {}, found.match ? tr("web.in_list", { name: found.match }) : found.ports.join(", "))));
}

// ---------------------------------------------------------- configuration

async function renderConfig() {
  const { detection: d, email: e, language, models } = await api("GET", "/api/settings");
  const button = (text, onclick, className = "") => {
    const node = el("button", { type: "button", className, onclick: async () => {
      node.disabled = true;
      await attempt(onclick);
      node.disabled = false;
    } }, text);
    return node;
  };
  const group = (title, ...content) => el("fieldset", {}, el("legend", {}, title), ...content);
  const numeric = (key, min, max, step, value) => field(tr(key), { type: "number", min, max, step, value });

  const languageSelect = el("select", { onchange: () => attempt(async () => {
    await api("PUT", "/api/settings/language", { language: languageSelect.value });
    location.reload();
  }) }, el("option", { value: "de" }, "Deutsch"), el("option", { value: "en" }, "English"));
  languageSelect.value = language;

  const df = {
    model: field(tr("label.detection_model"), { value: d.model }),
    device: field(tr("label.detection_device"), { options: ["auto", "cuda", "cpu"], value: d.device }),
    imgsz: numeric("label.detection_imgsz", 320, 1536, 32, d.imgsz),
    confidence: numeric("label.detection_conf", 0.05, 0.95, 0.05, d.confidence),
    analysis_fps_per_camera: numeric("label.detection_fps", 0.2, 15, 0.1, d.analysis_fps_per_camera),
    cooldown_seconds: numeric("label.detection_cooldown", 0, 3600, 1, d.cooldown_seconds),
    event_suppress_seconds: numeric("label.detection_suppress", 0, 600, 1, d.event_suppress_seconds),
    event_clip_seconds: numeric("label.detection_clip", 1, 180, 1, d.event_clip_seconds),
    motion_min_pixels: numeric("label.detection_motion_pixels", 0, 200, 1, d.motion_min_pixels),
    classes: field(tr("label.detection_classes"), { value: d.classes.join(", ") }, "wide"),
    motion_required_classes: field(tr("label.detection_motion_classes"),
      { value: d.motion_required_classes.join(", ") }, "wide"),
  };
  df.model.input.setAttribute("list", "models");
  const saveDetection = async () => {
    const data = Object.fromEntries(Object.entries(df).map(([key, item]) =>
      [key, item.input.type === "number" ? Number(item.input.value) : item.input.value]));
    data.classes = list(data.classes);
    data.motion_required_classes = list(data.motion_required_classes);
    await api("PUT", "/api/settings/detection", data);
  };

  const ef = {
    enabled: field(tr("label.email_enabled"), { type: "checkbox", checked: e.enabled }),
    use_tls: field(tr("label.smtp_tls"), { type: "checkbox", checked: e.use_tls }),
    smtp_host: field(tr("label.smtp_host"), { value: e.smtp_host }),
    smtp_port: numeric("label.smtp_port", 1, 65535, 1, e.smtp_port),
    smtp_username: field(tr("label.smtp_username"), { value: e.smtp_username }),
    smtp_password: field(tr("label.smtp_password"), { type: "password", autocomplete: "new-password",
      placeholder: e.has_password ? tr("web.keep_password") : "" }),
    from: field(tr("label.email_from"), { value: e.from }),
    to: field(tr("label.email_to"), { value: [].concat(e.to).join(", ") }),
  };
  const saveEmail = async () => {
    const data = Object.fromEntries(Object.entries(ef).map(([key, item]) =>
      [key, item.input.type === "checkbox" ? item.input.checked : item.input.value]));
    data.smtp_port = Number(data.smtp_port);
    data.to = list(data.to);
    await api("PUT", "/api/settings/email", data);
    ef.smtp_password.input.value = "";
  };

  const current = field(tr("web.current_password"), { type: "password", autocomplete: "current-password" });
  const next = field(tr("web.new_password"), { type: "password", autocomplete: "new-password", minLength: 10 });

  $("#tab-config").replaceChildren(
    group(tr("group.camera_config"), el("div", { className: "toolbar" },
      button(tr("btn.add"), addCamera),
      button(tr("btn.discover"), openScan, "primary"),
      button(tr("btn.proxy_config"), async () => {
        const { count } = await api("POST", "/api/proxy-config");
        notice(tr("web.proxy_written", { count }));
      }),
      button(tr("btn.clear_all"), async () => {
        if (await ask(tr("web.confirm_clear"))) await api("DELETE", "/api/cameras");
      }),
      el("label", {}, `${tr("label.language")} `, languageSelect))),
    group(tr("group.detection_config"), fieldGrid(Object.values(df)),
      el("datalist", { id: "models" }, ...models.map((value) => el("option", { value }))),
      el("div", { className: "toolbar" },
        button(tr("web.save"), async () => { await saveDetection(); notice(tr("web.saved")); }, "primary"),
        button(tr("btn.model_test"), async () => {
          await saveDetection();
          notice(tr("status.model_test_running"));
          notice((await api("POST", "/api/test/model")).message);
        }))),
    group(tr("group.email_config"), fieldGrid(Object.values(ef)),
      el("div", { className: "toolbar" },
        button(tr("web.save"), async () => { await saveEmail(); notice(tr("web.saved")); }, "primary"),
        button(tr("btn.email_test"), async () => {
          await saveEmail();
          notice(tr("status.email_test_sending"));
          notice((await api("POST", "/api/test/email")).message);
        }))),
    group(tr("web.access"), fieldGrid([current, next]),
      button(tr("web.change_password"), async () => {
        await api("POST", "/api/password", { current: current.input.value, new: next.input.value });
        notice(tr("web.password_changed"));
        setTimeout(() => location.replace("/login"), 1500);
      })),
  );
}

// ------------------------------------------------------------------ files

let fileKind = "recordings";

const selectedFiles = new Set();  // names in the folder shown
let deleting = false;

function updateDelete() {
  const count = selectedFiles.size;
  const button = $("#files-delete");
  button.disabled = deleting || count === 0;
  button.textContent = count ? tr("web.delete_count", { count }) : tr("web.delete");
}

async function deleteFiles() {
  const kind = fileKind;
  const names = [...selectedFiles];
  if (deleting || !names.length || !(await ask(tr("web.confirm_delete", { count: names.length })))) return;
  deleting = true;
  updateDelete();
  try {
    const { deleted, busy, failed } = await api("POST", `/api/files/${kind}/delete`, { names });
    const parts = [tr("web.deleted", { count: deleted.length })];
    if (busy.length) parts.push(tr("web.delete_busy", { count: busy.length }));
    if (failed.length) parts.push(tr("web.delete_failed", { count: failed.length }));
    notice(parts.join(" "), busy.length + failed.length > 0);
  } finally {
    deleting = false;
    updateDelete();
  }
  await renderFiles();
}

async function renderFiles() {
  const kind = fileKind;
  const { files } = await api("GET", `/api/files/${kind}`);
  if (kind !== fileKind) return;
  const names = new Set(files.map((file) => file.name));
  for (const name of selectedFiles) if (!names.has(name)) selectedFiles.delete(name);
  const boxes = new Map();
  const mark = (name, on) => {
    boxes.get(name).checked = on;
    if (on) selectedFiles.add(name);
    else selectedFiles.delete(name);
  };
  const all = el("input", { type: "checkbox", id: "files-all", onchange: () => {
    for (const name of boxes.keys()) mark(name, all.checked);
    update();
  } });
  const update = () => {
    all.checked = boxes.size > 0 && selectedFiles.size === boxes.size;
    all.indeterminate = selectedFiles.size > 0 && !all.checked;
    updateDelete();
  };
  for (const name of names) {
    const box = el("input", { type: "checkbox", checked: selectedFiles.has(name),
      ariaLabel: tr("web.select_file", { name }), onchange: () => { mark(name, box.checked); update(); } });
    boxes.set(name, box);
  }
  const rows = files.map((file) => el("tr", {},
    el("td", { className: "select" }, boxes.get(file.name)),
    el("td", {}, el("a", { href: `/api/files/${kind}/${encodeURIComponent(file.name)}`,
      target: file.name.endsWith(".jpg") ? "_blank" : "", rel: "noopener" }, file.name)),
    el("td", { className: "number" }, `${(file.size / 1048576).toFixed(1)} MB`),
    el("td", { className: "number" }, new Date(file.time * 1000).toLocaleString(document.documentElement.lang))));
  $("#files").replaceChildren(rows.length
    ? el("table", {},
      el("thead", {}, el("tr", {}, el("th", { className: "select" }, all),
        el("th", { colSpan: 3 }, el("label", { htmlFor: "files-all" }, tr("web.select_all"))))),
      el("tbody", {}, ...rows))
    : el("p", {}, tr("web.no_files")));
  update();
}

// ------------------------------------------------------------------ start

function openTab(name) {
  for (const button of document.querySelectorAll("#tabs button")) {
    button.classList.toggle("active", button.dataset.tab === name);
    $(`#tab-${button.dataset.tab}`).hidden = button.dataset.tab !== name;
  }
  stopPtz();
  if (name === "config") attempt(renderConfig);
  if (name === "files") attempt(renderFiles);
  sendViews();
}

async function main() {
  const data = await api("GET", "/api/strings");
  strings = data.strings;
  document.documentElement.lang = data.language;
  $("#source").href = data.source;
  for (const node of document.querySelectorAll("[data-text]")) node.textContent = tr(node.dataset.text);
  for (const node of document.querySelectorAll("[data-title]")) node.title = tr(node.dataset.title);

  $("#tabs").addEventListener("click", (event) => {
    if (event.target.dataset.tab) openTab(event.target.dataset.tab);
  });
  $("#file-kinds").addEventListener("click", (event) => {
    if (event.target.id === "files-delete") {
      attempt(deleteFiles);
      return;
    }
    if (event.target.dataset.kind) {
      fileKind = event.target.dataset.kind;
      // Nothing of the old folder may stay selected for the new one.
      selectedFiles.clear();
      $("#files").replaceChildren();
      updateDelete();
      for (const button of document.querySelectorAll("[data-kind]")) {
        button.classList.toggle("active", button.dataset.kind === fileKind);
      }
    } else if (event.target.id !== "files-refresh") return;
    attempt(renderFiles);
  });
  $("#logout").addEventListener("click", () => attempt(async () => {
    await api("POST", "/api/logout");
    location.replace("/login");
  }));
  $("#quality").value = quality;
  $("#quality").addEventListener("change", (event) => {
    quality = event.target.value;
    remember("quality", quality);
    sendViews();
  });
  $("#start-all").addEventListener("click", async () => {
    if (cameras.some((camera) => camera.battery) && !(await ask(tr("web.confirm_battery_all")))) return;
    for (const camera of cameras) start(camera.id);
  });
  $("#stop-all").addEventListener("click", () => attempt(() =>
    Promise.all(cameras.map((camera) => api("POST", `/api/cameras/${camera.id}/stop`)))));
  $("#record-all").addEventListener("click", () => attempt(() => {
    const recording = cameras.filter((camera) => stateOf(camera.id).recording);
    const targets = recording.length ? recording : cameras.filter((camera) => stateOf(camera.id).connected);
    return Promise.all(targets.map((camera) =>
      api("POST", `/api/cameras/${camera.id}/record`, { enabled: !recording.length })));
  }));
  $("#dialog").addEventListener("close", () => {
    if (scan && scan.run.disabled) api("DELETE", "/api/scan").catch(() => {});
    scan = null;
  });
  renderTiles();
  connect();
}

main().catch((error) => notice(error.message, true));
