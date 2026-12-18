"""
The sandboxed viewer page the provider serves from its page route.

A single self-contained HTML document: it picks a player from the ``players``
sub-path, streams that player's band frames from the ``ws`` sub-path and draws
them as classic equalizer bars on a canvas. The render logic mirrors the
frontend's useEqBarsRenderer: NTP-style clock sync, a consume-on-read frame
scheduler, attack/decay smoothing, peak holds and a gamma lift for quiet
content.
"""

PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EQ Bars</title>
<style>
  :root {
    color-scheme: dark;
    --bar-a: #22d3ee;
    --bar-b: #a78bfa;
    --bg: #0b0e14;
    --text: rgba(255, 255, 255, 0.85);
    --muted: rgba(255, 255, 255, 0.45);
    --panel: rgba(255, 255, 255, 0.07);
  }
  @media (prefers-color-scheme: light) {
    :root {
      color-scheme: light;
      --bar-a: #0891b2;
      --bar-b: #7c3aed;
      --bg: #f4f6fa;
      --text: rgba(0, 0, 0, 0.85);
      --muted: rgba(0, 0, 0, 0.45);
      --panel: rgba(0, 0, 0, 0.06);
    }
  }
  * { box-sizing: border-box; margin: 0; }
  html, body { height: 100%; }
  body {
    background: var(--bg);
    color: var(--text);
    font: 14px/1.4 system-ui, -apple-system, "Segoe UI", sans-serif;
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }
  header {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 10px 16px;
    z-index: 2;
  }
  header h1 { font-size: 15px; font-weight: 600; letter-spacing: 0.02em; }
  header .spacer { flex: 1; }
  select, .dot {
    font: inherit;
    color: var(--text);
    background: var(--panel);
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 4px 8px;
  }
  .dot {
    display: inline-block;
    width: 8px; height: 8px;
    border-radius: 50%;
    padding: 0;
    background: var(--muted);
  }
  .dot.on { background: #34d399; }
  #status { color: var(--muted); font-size: 13px; }
  #stage { position: relative; flex: 1; min-height: 0; }
  canvas { position: absolute; inset: 0; width: 100%; height: 100%; }
  #overlay {
    position: absolute; inset: 0;
    display: none;
    align-items: center; justify-content: center;
    color: var(--muted);
    font-size: 15px;
    text-align: center;
    padding: 24px;
  }
  #overlay.show { display: flex; }
</style>
</head>
<body>
<header>
  <h1>EQ Bars</h1>
  <span class="dot" id="dot"></span>
  <span id="status">connecting&hellip;</span>
  <span class="spacer"></span>
  <select id="player" aria-label="Player"></select>
</header>
<div id="stage">
  <canvas id="canvas"></canvas>
  <div id="overlay"></div>
</div>
<script>
"use strict";

// ---- NTP-style clock sync against the relay (server monotonic clock) ----
const SYNC_BURST = 8;
const SYNC_BURST_MS = 250;
const SYNC_INTERVAL_MS = 5000;
const MAX_SAMPLES = 40;
const samples = [];
function addSample(t1, t2, t3, t4) {
  samples.push({ offset: (t2 - t1 + t3 - t4) / 2, delay: (t4 - t1 - (t3 - t2)) / 2 });
  if (samples.length > MAX_SAMPLES) samples.shift();
}
function offsetUs() {
  if (!samples.length) return null;
  return samples.reduce((best, s) => (s.delay < best.delay ? s : best)).offset;
}
const nowUs = () => Math.round(performance.now() * 1000);

// ---- Frame scheduler: sorted buffer, consume-on-read ----
const frames = [];
const MAX_FRAMES = 512;
function pushFrame(frame) {
  let i = frames.length;
  while (i > 0 && frames[i - 1].timestampUs > frame.timestampUs) i--;
  frames.splice(i, 0, frame);
  if (frames.length > MAX_FRAMES) frames.splice(0, frames.length - MAX_FRAMES);
}
function pickAt(now) {
  let picked = null, i = 0;
  while (i < frames.length && frames[i].timestampUs <= now) { picked = frames[i]; i++; }
  if (i > 0) frames.splice(0, i);
  return picked;
}

// ---- Render loop (mirrors useEqBarsRenderer) ----
const STARVATION_MS = 300;
const ATTACK = 0.55;
const DECAY = 0.12;
const PEAK_HOLD = 0.04;
const PEAK_FALL_PER_SEC = 0.35;
const LEVEL_GAMMA = 0.6;
const DEFAULT_BARS = 32;
const MAX_BUFFER_PIXELS = 2560;

const canvas = document.getElementById("canvas");
const ctx = canvas.getContext("2d");
const stage = document.getElementById("stage");
const overlay = document.getElementById("overlay");
const statusEl = document.getElementById("status");
const dotEl = document.getElementById("dot");
const playerSel = document.getElementById("player");

let displayed = [];
let peaks = [];
let lastLevels = null;
let lastFrameAt = 0;
let barColors = null;

function barPalette() {
  const style = getComputedStyle(document.documentElement);
  return [style.getPropertyValue("--bar-a").trim(), style.getPropertyValue("--bar-b").trim()];
}
barColors = barPalette();
new MutationObserver(() => { barColors = barPalette(); })
  .observe(document.documentElement, { attributes: true, attributeFilter: ["class", "style"] });

function resize() {
  const rect = stage.getBoundingClientRect();
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const scale = Math.min(1, MAX_BUFFER_PIXELS / Math.max(1, rect.width * dpr));
  canvas.width = Math.max(1, Math.round(rect.width * dpr * scale));
  canvas.height = Math.max(1, Math.round(rect.height * dpr * scale));
}
new ResizeObserver(resize).observe(stage);
resize();

function draw(nowMs) {
  const bands = displayed.length || DEFAULT_BARS;
  if (displayed.length !== bands) {
    displayed = new Array(bands).fill(0);
    peaks = new Array(bands).fill(0);
  }
  const offset = offsetUs();
  const frame = offset === null ? null : pickAt(nowUs() + offset);
  if (frame) {
    if (frame.levels.length !== displayed.length) {
      displayed = new Array(frame.levels.length).fill(0);
      peaks = new Array(frame.levels.length).fill(0);
    }
    lastLevels = frame.levels;
    lastFrameAt = nowMs;
  }
  const starved = nowMs - lastFrameAt > STARVATION_MS;
  const n = displayed.length;
  for (let i = 0; i < n; i++) {
    const target = !starved && lastLevels && i < lastLevels.length
      ? Math.pow(lastLevels[i], LEVEL_GAMMA) : 0;
    displayed[i] += (target - displayed[i]) * (target > displayed[i] ? ATTACK : DECAY);
    if (displayed[i] > peaks[i]) peaks[i] = displayed[i] + PEAK_HOLD;
    else peaks[i] = Math.max(displayed[i], peaks[i] - PEAK_FALL_PER_SEC / 60);
  }

  const { width, height } = canvas;
  ctx.clearRect(0, 0, width, height);
  const gap = Math.max(1, Math.round(width / n / 8));
  const barWidth = (width - gap * (n + 1)) / n;
  const gradient = ctx.createLinearGradient(0, height, 0, 0);
  gradient.addColorStop(0, barColors[0]);
  gradient.addColorStop(1, barColors[1]);
  ctx.fillStyle = gradient;
  for (let i = 0; i < n; i++) {
    const x = gap + i * (barWidth + gap);
    const barHeight = Math.max(0, Math.min(1, displayed[i])) * height;
    const peakY = height - Math.max(0, Math.min(1, peaks[i])) * height;
    if (barHeight > 0) ctx.fillRect(x, height - barHeight, barWidth, barHeight);
    ctx.fillRect(x, peakY, barWidth, Math.max(1, height * 0.008));
  }
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);

// ---- Relay connection ----
let ws = null;
let closing = false;
let syncTimer = null;
let reconnectTimer = null;

function setStatus(text, streaming) {
  statusEl.textContent = text;
  dotEl.className = "dot" + (streaming ? " on" : "");
}

function showOverlay(text) {
  overlay.textContent = text || "";
  overlay.classList.toggle("show", !!text);
}

function wsUrl(playerId) {
  const url = new URL("ws", location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  if (playerId) url.searchParams.set("player", playerId);
  return url;
}

function startSync() {
  let burst = 0;
  const ping = () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ type: "client/time", payload: { client_transmitted: nowUs() } }));
  };
  syncTimer = setInterval(() => {
    ping();
    if (++burst >= SYNC_BURST) {
      clearInterval(syncTimer);
      syncTimer = setInterval(ping, SYNC_INTERVAL_MS);
    }
  }, SYNC_BURST_MS);
}

function disconnect(silent) {
  closing = true;
  if (syncTimer !== null) clearInterval(syncTimer);
  syncTimer = null;
  if (reconnectTimer !== null) clearTimeout(reconnectTimer);
  reconnectTimer = null;
  if (ws) {
    try {
      if (ws.readyState === WebSocket.OPEN)
        ws.send(JSON.stringify({ type: "client/goodbye" }));
      ws.close();
    } catch (err) { /* closing anyway */ }
    ws = null;
  }
  frames.length = 0;
  samples.length = 0;
  if (!silent) setStatus("not connected", false);
}

function connect() {
  disconnect(true);
  closing = false;
  const playerId = playerSel.value;
  setStatus("connecting\u2026", false);
  const socket = new WebSocket(wsUrl(playerId));
  ws = socket;

  socket.onopen = () => {
    // the page route is already user- and scope-authenticated: no token
    startSync();
    setStatus("waiting for playback\u2026", false);
  };
  socket.onmessage = (event) => {
    if (typeof event.data !== "string") return;
    let message;
    try { message = JSON.parse(event.data); } catch { return; }
    const payload = message.payload;
    switch (message.type) {
      case "server/time": {
        if (!payload) return;
        if (![payload.client_transmitted, payload.server_received, payload.server_transmitted]
              .every(Number.isFinite)) return;
        addSample(payload.client_transmitted, payload.server_received,
                  payload.server_transmitted, nowUs());
        return;
      }
      case "stream/start":
        frames.length = 0;
        setStatus("streaming", true);
        showOverlay("");
        return;
      case "bands": {
        if (!payload || !Number.isFinite(payload.ts_us) || !Array.isArray(payload.levels)) return;
        pushFrame({
          timestampUs: payload.ts_us,
          levels: payload.levels.map((l) =>
            Number.isFinite(l) ? Math.min(1, Math.max(0, l)) : 0),
        });
        setStatus("streaming", true);
        showOverlay("");
        return;
      }
      case "stream/clear":
        frames.length = 0;
        return;
      case "stream/end":
        frames.length = 0;
        setStatus("waiting for playback\u2026", false);
        showOverlay("Playback stopped \u2014 the bars pick up again when it resumes.");
        return;
      case "error":
        setStatus(message.message || "relay error", false);
        return;
      default:
        return;
    }
  };
  socket.onclose = () => {
    if (ws !== socket) return;
    ws = null;
    if (closing) return;
    setStatus("reconnecting\u2026", false);
    reconnectTimer = setTimeout(connect, 3000);
  };
  socket.onerror = () => {};
}

// ---- Player picker ----
let userPicked = false;
playerSel.addEventListener("change", () => {
  userPicked = true;
  lastLevels = null;
  lastFrameAt = 0;
  connect();
});

async function refreshPlayers() {
  try {
    const resp = await fetch("players");
    if (resp.status === 410) {
      disconnect(true);
      setStatus("page expired", false);
      showOverlay("This page has expired \u2014 open it again from Music Assistant.");
      return;
    }
    if (!resp.ok) return;
    const players = await resp.json();
    const current = playerSel.value;
    playerSel.replaceChildren();
    for (const p of players) {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name || p.id;
      playerSel.appendChild(opt);
    }
    if (current && players.some((p) => p.id === current)) {
      playerSel.value = current;
    } else if (!userPicked) {
      const playing = players.find((p) => p.state === "playing");
      playerSel.value = (playing || players[0] || {}).id || "";
      if (!ws && playerSel.value) connect();
    }
    if (!players.length) setStatus("no players", false);
  } catch (err) {
    /* keep the previous list */
  }
}

refreshPlayers();
setInterval(refreshPlayers, 15000);
</script>
</body>
</html>
"""
