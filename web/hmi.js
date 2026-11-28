// DSIF live-progress HMI page.
// Listens to /api/events (one Progress object ~4x a second), fetches /api/job when the
// job changes, and draws: the toolpath from above, the readouts, the reaching hands.
"use strict";

const $ = (id) => document.getElementById(id);
if (new URLSearchParams(location.search).has("kiosk")) document.documentElement.classList.add("kiosk");
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const COL = { top: css("--top"), bot: css("--bot"), axis: css("--axis"), ink: css("--ink"), surface: css("--surface") };

const state = {
  p: null,            // latest Progress from the server
  job: null,          // planned path from /api/job
  jobId: null,
  loadingJob: null,
  lastMessage: 0,     // performance.now() of the last message
  view: null,         // canvas transform for the current job
  base: null,         // pre-drawn "to do" path (offscreen canvas)
};

// ------------------------------------------------------------------ live data
function connect() {
  const events = new EventSource("/api/events");   // reconnects by itself
  events.onmessage = (e) => {
    state.p = JSON.parse(e.data);
    state.lastMessage = performance.now();
    const id = state.p.job_id;
    if (id && id !== state.jobId && id !== state.loadingJob) loadJob(id);
    if (!id && state.p.phase === "idle") { state.job = null; state.jobId = null; state.base = null; }
    render();
  };
  events.onerror = () => renderStatus();
}

async function loadJob(id) {
  state.loadingJob = id;
  try {
    const r = await fetch("/api/job", { cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    const job = await r.json();
    state.job = job;
    state.jobId = job.job_id;
    buildView();
  } catch (err) {
    console.warn("could not load the job path", err);
  } finally {
    state.loadingJob = null;
    render();
  }
}

// ------------------------------------------------------------------ toolpath view
const canvas = $("canvas");
const ctx = canvas.getContext("2d");

function buildView() {
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(rect.width * dpr);
  canvas.height = Math.round(rect.height * dpr);
  if (!state.job) { state.view = null; state.base = null; return; }

  const [x0, y0, x1, y1] = state.job.bounds;
  const padTop = 40, pad = 26;                      // room for the legend
  const w = rect.width - 2 * pad, h = rect.height - padTop - pad;
  const s = Math.min(w / Math.max(x1 - x0, 1e-6), h / Math.max(y1 - y0, 1e-6));
  const ox = pad + (w - s * (x1 - x0)) / 2, oy = padTop + (h - s * (y1 - y0)) / 2;
  // Machine Y points up; screen Y points down.
  state.view = { s, dpr, X: (x) => (ox + (x - x0) * s) * dpr, Y: (y) => (oy + (y1 - y) * s) * dpr };

  // The whole path as "to do", drawn once.
  const base = document.createElement("canvas");
  base.width = canvas.width; base.height = canvas.height;
  const b = base.getContext("2d");
  b.strokeStyle = COL.axis; b.lineWidth = 1 * dpr; b.lineJoin = "round";
  polyline(b, state.job.top || state.job.bottom, 0, (state.job.top || state.job.bottom).length - 1);
  b.stroke();
  state.base = base;
  updateScaleBar();
}

function polyline(c, pts, from, to) {
  const { X, Y } = state.view;
  c.beginPath();
  for (let i = from; i <= to; i++) {
    const [x, y] = pts[i];
    i === from ? c.moveTo(X(x), Y(y)) : c.lineTo(X(x), Y(y));
  }
}

function updateScaleBar() {
  const s = state.view.s;
  const nice = [1, 2, 5, 10, 20, 25, 50, 100, 200, 500];
  const mm = nice.find((v) => v * s >= 70) || nice[nice.length - 1];
  $("scale-bar").style.width = `${Math.round(mm * s)}px`;
  $("scale-label").textContent = `${mm} mm`;
}

function drawPlan() {
  const { p, job, view } = state;
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  const msg = $("plan-msg");
  if (!job || !view) {
    msg.textContent = !p ? "" : p.phase === "idle" ? "No job running" :
      p.phase === "no_job_file" || p.phase === "mismatch" ? p.message : (state.loadingJob ? "Loading toolpath…" : "");
    return;
  }
  msg.textContent = "";
  ctx.drawImage(state.base, 0, 0);
  const pts = job.top || job.bottom;
  const n = pts.length;
  const finished = p.phase === "done";
  const point = finished ? n - 1 : p.point;
  const dpr = view.dpr;
  ctx.lineJoin = "round"; ctx.lineCap = "round";

  if (point != null) {
    const k = Math.max(0, (p.contour || 1) - 1);
    const cStart = k === 0 ? 0 : job.contour_ends[k - 1] + 1;
    const cEnd = job.contour_ends[k];
    const live = job.top ? p.live_top : p.live_bottom;

    // Everything formed so far.
    ctx.globalAlpha = 0.55; ctx.strokeStyle = COL.top; ctx.lineWidth = 1.2 * dpr;
    polyline(ctx, pts, 0, Math.max(0, point - 1));
    if (live && !finished) ctx.lineTo(view.X(live[0]), view.Y(live[1]));
    ctx.stroke();

    if (!finished) {
      // The contour being formed: the whole loop faintly, the formed part bold.
      ctx.globalAlpha = 0.35; ctx.strokeStyle = COL.ink; ctx.lineWidth = 2 * dpr;
      polyline(ctx, pts, cStart, cEnd); ctx.stroke();
      ctx.globalAlpha = 1; ctx.strokeStyle = COL.top; ctx.lineWidth = 2.6 * dpr;
      polyline(ctx, pts, cStart, Math.max(cStart, point - 1));
      if (live) ctx.lineTo(view.X(live[0]), view.Y(live[1]));
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  // Live tool positions: bottom first so the top tool sits on top; 2px surface ring.
  if (!finished) {
    marker(p.live_bottom, COL.bot);
    marker(p.live_top, COL.top);
  }
}

function marker(pos, color) {
  if (!pos) return;
  const { X, Y, dpr } = state.view;
  ctx.beginPath();
  ctx.arc(X(pos[0]), Y(pos[1]), 6 * dpr, 0, 2 * Math.PI);
  ctx.fillStyle = color; ctx.fill();
  ctx.lineWidth = 2 * dpr; ctx.strokeStyle = COL.surface; ctx.stroke();
}

// ------------------------------------------------------------------ readouts
const PHASES = {
  starting:    ["Starting…", ""],
  idle:        ["Idle", ""],
  approach:    ["↓ Moving to start", ""],
  forming:     ["● Forming", "good"],
  retract:     ["↑ Retracting", ""],
  done:        ["✓ Finished", "good"],
  stopped:     ["■ Stopped early", "serious"],
  offline:     ["⚠ Duet offline", "critical"],
  no_job_file: ["⚠ No job file", "warning"],
  mismatch:    ["⚠ Job file mismatch", "warning"],
};

function fmtTime(s) {
  if (s == null || !isFinite(s)) return "–";
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`
           : `${m}:${String(sec).padStart(2, "0")}`;
}

function setVal(id, value, unit) {
  $(id).innerHTML = value == null ? "–" : `${value}${unit ? `<small>${unit}</small>` : ""}`;
}

function renderReadouts() {
  const p = state.p;
  const [label, cls] = PHASES[p.phase] || [p.phase, ""];
  const badge = $("phase");
  badge.textContent = label;
  badge.className = `badge ${cls}`;
  $("job").textContent = p.job_name ? `${p.job_name} · ${p.points.toLocaleString()} points` : " ";

  const has = p.point != null;
  setVal("v-contour", has ? `${p.contour}<small>/ ${p.contours}</small>` : null);
  setVal("v-z", p.z != null && has ? p.z.toFixed(2) : null, "mm");
  setVal("v-gap", p.gap != null && has ? p.gap.toFixed(2) : null, "mm");
  setVal("v-wall", p.wall_angle != null && has ? p.wall_angle.toFixed(0) : null, "°");
  setVal("v-elapsed", p.elapsed != null ? fmtTime(p.elapsed) : null);
  setVal("v-left", p.time_left != null ? fmtTime(p.time_left) : null);
  setVal("v-point", has ? p.point.toLocaleString() : null);
  // Only meaningful while forming (during approach/retract the tools are meant to be off the path).
  const dev = p.phase === "forming" || (p.phase === "offline" && p.point != null) ? p.deviation : null;
  setVal("v-dev", dev != null ? (p.off_path ? "⚠ " : "") + dev.toFixed(2) : null, "mm");
  $("t-dev").classList.toggle("alert", !!p.off_path);
}

// ------------------------------------------------------------------ the hands
// The hand drawing is 120 units from wrist to fingertip; it is drawn 1.35x that size.
const HAND = { y: 84, scale: 1.35, tip: 120 * 1.35, start: 30, gap: 1.5, width: 1024 };

function renderHands() {
  const p = state.p;
  let f = p.phase === "done" ? 1 : p.phase === "idle" || p.phase === "starting" ? 0 : (p.fraction || 0);
  f = Math.min(1, Math.max(0, f));
  const end = HAND.width / 2 - HAND.tip - HAND.gap;     // wrist position when the tips touch
  const x = HAND.start + f * (end - HAND.start);
  const left = $("hand-left"), right = $("hand-right");
  if (!HAND.placed) {
    // First update: jump straight to the position (no sweep in from the corner),
    // then let later updates glide.
    left.style.transition = right.style.transition = "none";
    requestAnimationFrame(() => requestAnimationFrame(() => {
      left.style.transition = right.style.transition = "";
    }));
    HAND.placed = true;
  }
  left.style.transform = `translate(${x}px, ${HAND.y}px) scale(${HAND.scale})`;
  right.style.transform = `translate(${HAND.width - x}px, ${HAND.y}px) scale(${-HAND.scale}, ${HAND.scale})`;

  const svg = $("hands");
  svg.classList.toggle("touching", p.phase === "done");
  svg.classList.toggle("dim", p.stale || p.phase === "stopped" || p.phase === "offline");
  const pct = f * 100;
  $("pct").textContent = p.phase === "idle" || p.phase === "starting" ? "" :
    (pct >= 99.95 && p.phase !== "done" ? "99.9" : pct.toFixed(1)) + " %";
  // Also in the tab label, so progress is visible from the other tabs.
  $("tab-pct").textContent = ["forming", "approach", "retract", "stopped", "offline"].includes(p.phase)
    && p.point != null ? `${Math.floor(pct)} %` : p.phase === "done" ? "✓" : "";
  svg.setAttribute("aria-valuenow", pct.toFixed(1));
}

// ------------------------------------------------------------------ status line
function renderStatus() {
  const p = state.p;
  const age = (performance.now() - state.lastMessage) / 1000;
  const lost = !p || age > 3;
  const bar = $("status");
  let msg, cls = "";
  if (lost) {
    msg = p ? `⚠ Lost connection to the HMI server (last update ${fmtTime(age)} ago), retrying…`
            : "Connecting to the HMI server…";
    cls = p ? "critical" : "";
  } else if (p.off_path) {
    msg = `⚠ TOOLS OFF THE PLANNED PATH by ${p.deviation.toFixed(2)} mm · contour ${p.contour}/${p.contours}` +
          (p.z != null ? `, Z ${p.z.toFixed(2)}` : "") + ` · point ${p.point}`;
    cls = "warning";
  } else {
    msg = p.message || "";
    if (p.phase === "offline") cls = "critical";
  }
  $("s-msg").textContent = msg;
  bar.className = cls;
  const live = !lost && !p.stale && p.phase !== "offline";
  $("s-dot").className = `dot${live ? " live" : ""}`;
  $("s-duet").textContent = !p ? "" : `Duet: ${p.duet_state}` + (live ? " · live" : " · not live");
}

function render() {
  if (!state.p) { renderStatus(); return; }
  renderReadouts();
  renderHands();
  if (tabs.current === "progress") drawPlan();   // the drawing is the only costly part
  renderStatus();
}

// ------------------------------------------------------------------ tabs
// Progress | Duet controls | Camera | Websites. What the last three show comes from
// hmi.toml via /api/config.
const tabs = { current: "progress", cfg: null, lastTouch: performance.now(), site: 0,
               duetLoaded: false, siteLoaded: null, camRetry: null };

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

// "localhost" in hmi.toml means "the Pi". On a laptop it must become the Pi's address.
function localize(u) {
  try {
    const x = new URL(u, location.href);
    const local = (h) => h === "localhost" || h === "127.0.0.1";
    if (local(x.hostname) && !local(location.hostname)) x.hostname = location.hostname;
    return x.href;
  } catch { return u; }
}

// Show a message over a tab (html = "" hides it), optionally with a "Try again" button.
function message(id, html, retry) {
  const el = $(id);
  el.innerHTML = html ? `<div class="msg-body">${html}</div>` : "";   // one block: text flows normally
  el.hidden = !html;
  if (html && retry) {
    const b = document.createElement("button");
    b.textContent = "Try again";
    b.addEventListener("click", retry);
    el.appendChild(b);
  }
}

async function embedCheck(query) {
  try {
    const r = await fetch(`/api/embed-check?${query}`, { cache: "no-store" });
    return await r.json();
  } catch { return { embeddable: null, reason: "the HMI server did not answer" }; }
}

function showTab(name) {
  tabs.current = name;
  tabs.lastTouch = performance.now();
  document.querySelectorAll("#tabs button").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === name);
    b.setAttribute("aria-selected", b.dataset.tab === name);
  });
  for (const t of ["progress", "duet", "camera", "sites"]) $(`tab-${t}`).hidden = t !== name;
  if (name === "camera") startCamera(); else stopCamera();   // no stream while not watched
  if (name === "progress") { buildView(); render(); }
  if (name === "duet") loadDuet();
  if (name === "sites") showSite(tabs.site);
}

// ---- Duet Web Control (loaded once, then kept, so it keeps its own state) ----
async function loadDuet(force) {
  const url = tabs.cfg && tabs.cfg.duet_url;
  if (!url) return message("duet-msg", "<b>No Duet address yet</b>Set <code>[duet] host</code> in <code>hmi.toml</code>.");
  if (tabs.duetLoaded && !force) return;
  message("duet-msg", "Connecting to the Duet…");
  const c = await embedCheck("target=duet");
  if (c.embeddable === false) return message("duet-msg", `<b>Duet Web Control can't be shown here</b>${esc(c.reason)}.`);
  if (c.embeddable === null) return message("duet-msg", `<b>The Duet is not reachable</b>${esc(c.reason)}`, () => loadDuet(true));
  $("duet-frame").src = localize(url);
  tabs.duetLoaded = true;
  message("duet-msg", "");
}

// ---- camera ----
function startCamera() {
  const cam = tabs.cfg && tabs.cfg.camera;
  const img = $("camera-img"), frame = $("camera-frame");
  clearTimeout(tabs.camRetry);
  if (!cam || !cam.url) {
    img.hidden = frame.hidden = true;
    return message("camera-msg", "<b>No camera set up yet</b>Set <code>[camera] url</code> in <code>hmi.toml</code> (see the README).");
  }
  const url = localize(cam.url);
  message("camera-msg", "");
  if (cam.type === "page") {           // the camera's own web page
    img.hidden = true; frame.hidden = false;
    if (frame.getAttribute("src") !== url) frame.src = url;
    return;
  }
  frame.hidden = true; img.hidden = false;   // an MJPEG stream: a picture that keeps updating
  img.onerror = () => {
    message("camera-msg", "<b>Camera not reachable</b>Trying again every 5 s…");
    tabs.camRetry = setTimeout(() => { if (tabs.current === "camera") startCamera(); }, 5000);
  };
  img.src = url;
}

function stopCamera() {
  clearTimeout(tabs.camRetry);
  const img = $("camera-img");
  img.onerror = null;
  img.removeAttribute("src");          // closes the stream
}

// ---- websites ----
function buildSiteButtons() {
  const box = $("site-buttons");
  box.innerHTML = "";
  tabs.cfg.sites.forEach((s, i) => {
    const b = document.createElement("button");
    b.textContent = s.name;
    b.addEventListener("click", () => showSite(i));
    box.appendChild(b);
  });
  box.hidden = tabs.cfg.sites.length < 2;   // one site needs no buttons
}

async function showSite(i, force) {
  const sites = tabs.cfg ? tabs.cfg.sites : [];
  if (!sites.length) {
    return message("site-msg", "<b>No websites set up yet</b>Add <code>[[sites]]</code> entries " +
                               "(a name and a url) to <code>hmi.toml</code>.");
  }
  tabs.site = i;
  [...$("site-buttons").children].forEach((b, k) => b.classList.toggle("active", k === i));
  if (tabs.siteLoaded === i && !force) return;
  const s = sites[i], frame = $("site-frame");
  frame.removeAttribute("src");
  tabs.siteLoaded = null;
  message("site-msg", `Loading ${esc(s.name)}…`);
  const c = await embedCheck(`site=${i}`);
  if (tabs.site !== i) return;                       // another button was tapped meanwhile
  if (c.embeddable === false) {
    return message("site-msg", `<b>${esc(s.name)} can't be shown inside the HMI</b>` +
                   `${esc(c.reason)}.<br>Open it on a laptop or phone instead:<br><code>${esc(s.url)}</code>`);
  }
  if (c.embeddable === null) {
    return message("site-msg", `<b>${esc(s.name)} is not reachable</b>${esc(c.reason)}`, () => showSite(i, true));
  }
  frame.src = localize(s.url);
  tabs.siteLoaded = i;
  message("site-msg", "");
}

// ---- back to Progress after a while untouched (Camera and Websites only) ----
["pointerdown", "keydown", "wheel"].forEach((ev) =>
  window.addEventListener(ev, () => { tabs.lastTouch = performance.now(); }, true));
// Taps inside an embedded page don't reach this page, but the first one moves the focus away.
window.addEventListener("blur", () => { tabs.lastTouch = performance.now(); });
setInterval(() => {
  const limit = tabs.cfg ? tabs.cfg.return_after_s : 0;
  if (limit > 0 && (tabs.current === "camera" || tabs.current === "sites")
      && performance.now() - tabs.lastTouch > limit * 1000) showTab("progress");
}, 5000);

async function loadConfig() {
  try {
    const r = await fetch("/api/config", { cache: "no-store" });
    tabs.cfg = await r.json();
    buildSiteButtons();
    if (tabs.current !== "progress") showTab(tabs.current);
  } catch {
    setTimeout(loadConfig, 3000);      // server restarting: try again
  }
}

document.querySelectorAll("#tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
window.addEventListener("resize", () => { if (tabs.current === "progress") { buildView(); render(); } });
setInterval(renderStatus, 1000);   // notice a silent connection even with no messages
buildView();
loadConfig();
connect();
