/* Video Analytics Demo - GUI (plain JS, Leaflet, Chart.js) */
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (ts) => (ts ? new Date(ts).toLocaleString() : "—");
const ago = (ts) => {
  if (!ts) return "never";
  const s = Math.round((Date.now() - new Date(ts)) / 1000);
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
};
const fmtNum = (v, d = 0) => (v === null || v === undefined ? "—" : Number(v).toLocaleString(undefined, { maximumFractionDigits: d }));
const fmtDur = (sec) => {
  if (sec === null || sec === undefined) return "—";
  if (sec < 60) return `${Math.round(sec)}s`;
  if (sec < 3600) return `${Math.round(sec / 60)}m`;
  return `${(sec / 3600).toFixed(1)}h`;
};

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: opts.body instanceof FormData ? {} : { "content-type": "application/json" }, ...opts });
  if (!r.ok) {
    let msg = r.statusText;
    try {
      const j = await r.json();
      msg = typeof j.detail === "string" ? j.detail : (j.detail || []).map((d) => `${(d.loc || []).slice(-1)[0]}: ${d.msg}`).join("; ") || msg;
    } catch (_) { /* ignore */ }
    throw new Error(msg);
  }
  return r.status === 204 ? null : r.json();
}

const state = {
  tab: "live", cameras: [], alerts: [], charts: {}, map: null, markers: {}, pickMarker: null,
  editing: null, seenAlerts: new Set(), alertsReady: false, sound: true, eventsMode: "all", fitted: false,
};
const STATE_COLORS = { running: "#2fbf71", error: "#ef5350", stopped: "#7a8592", starting: "#f0a030" };

/* ================================================================ navigation (section > tab) */
const ICON = {
  bell: '<svg viewBox="0 0 24 24"><path d="M6 16V11a6 6 0 0 1 12 0v5l1.5 2h-15z"/><path d="M10 20.5a2 2 0 0 0 4 0"/></svg>',
  cam: '<svg viewBox="0 0 24 24"><rect x="3" y="7" width="13" height="10" rx="1.5"/><path d="M16 11l5-3v8l-5-3"/></svg>',
  spark: '<svg viewBox="0 0 24 24"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8z"/></svg>',
  search: '<svg viewBox="0 0 24 24"><circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5L21 21"/></svg>',
  list: '<svg viewBox="0 0 24 24"><path d="M8 6h13M8 12h13M8 18h13"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/></svg>',
  chart: '<svg viewBox="0 0 24 24"><path d="M3 4v16h18"/><path d="M7 16v-5M12 16V8M17 16v-8"/></svg>',
  lib: '<svg viewBox="0 0 24 24"><rect x="4" y="4" width="6" height="16" rx="1"/><rect x="14" y="4" width="6" height="16" rx="1"/><path d="M7 8h0M17 8h0"/></svg>',
};
const NAV = {
  live: { title: "LIVE", tabs: [["live", "Events", ICON.bell], ["cameras", "Cameras", ICON.cam]] },
  investigation: { title: "INVESTIGATION", tabs: [["ask", "Ask AI", ICON.spark], ["search", "Search", ICON.search], ["events", "Snapshot history", ICON.list]] },
  reports: { title: "REPORTS", tabs: [["dashboard", "Dashboard", ICON.chart], ["usecases", "Use cases", ICON.lib]] },
};
const TAB_SECTION = Object.fromEntries(Object.entries(NAV).flatMap(([sec, v]) => v.tabs.map(([t]) => [t, sec])));
const lastTab = { live: "live", investigation: "ask", reports: "dashboard" };

function showTab(tab) {
  const sec = TAB_SECTION[tab] || "live";
  state.tab = tab;
  lastTab[sec] = tab;
  $$("#topnav button").forEach((b) => b.classList.toggle("active", b.dataset.section === sec));
  $("#section-title").textContent = NAV[sec].title;
  $("#subtabs").innerHTML = NAV[sec].tabs.map(([t, label, icon]) =>
    `<button data-tab="${t}" class="${t === tab ? "active" : ""}">${icon}${label}</button>`).join("");
  $$(".page").forEach((p) => p.classList.toggle("active", p.id === `page-${tab}`));
  if (tab === "cameras") setTimeout(() => {
    if (!state.map) return;
    state.map.invalidateSize();
    if (!state.camsFitted && state.cameras.length) {  // fit once the map is visible (hidden maps measure 0x0)
      state.camsFitted = true;
      state.map.fitBounds(L.latLngBounds(state.cameras.map((c) => [c.lat, c.lng])).pad(0.3), { maxZoom: 16 });
    }
  }, 60);
  if (tab === "live") setTimeout(() => { live.map && live.map.invalidateSize(); loadLive(); }, 50);
  if (tab === "dashboard") loadDashboard();
  if (tab === "events") loadEvents();
  if (tab === "usecases") renderLibrary();
}
$$("#topnav button").forEach((b) => b.addEventListener("click", () => showTab(lastTab[b.dataset.section])));
$("#subtabs").addEventListener("click", (e) => { const b = e.target.closest("button[data-tab]"); if (b) showTab(b.dataset.tab); });

/* ================================================================ health + alerts */
async function loadHealth() {
  try {
    const h = await api("/api/health");
    setPill("#h-ai", h.ai.ok, `AI server ${h.ai.url}\nModel: ${h.ai.model}${h.ai.error ? "\n" + h.ai.error : ""}`);
    const q = h.queue;
    setPill("#h-queue", q.ok, `${q.backend === "rabbitmq" ? "RabbitMQ " + (q.url || "") : "Local queue"}\nQueue: ${q.queue}\nWaiting: ${q.depth ?? "?"}\nProcessed: ${q.processed}  Failed: ${q.failed}${q.error ? "\n" + q.error : ""}`,
      `Queue ${q.depth ?? ""}`.trim());
    const s = h.store;
    setPill("#h-store", s.ok, `${s.backend}${s.url ? " " + s.url : ""}\nDocuments: ${s.documents ?? "?"}${s.error ? "\n" + s.error : ""}${s.note ? "\n" + s.note : ""}`,
      s.backend === "memory" ? "Store (memory)" : "Elasticsearch");
    const cap = h.capture || {};
    $("#h-capture").hidden = cap.mode !== "remote";
    if (cap.mode === "remote") {
      const on = (cap.agents || []).filter((a) => a.online);
      setPill("#h-capture", on.length > 0, (cap.agents || []).length
        ? cap.agents.map((a) => `${a.agent_id} (${a.host || "?"}): ${a.online ? "online" : "OFFLINE " + a.last_seen_sec + " s"} · ${a.cameras} cameras${a.groups.length ? " · groups " + a.groups.join(", ") : ""}${a.queue_ok === false ? " · RabbitMQ not connected" : ""}`).join("\n")
        : "No capture agent has connected. Start the capture container.", `Capture ${on.length}/${(cap.agents || []).length}`);
    }
  } catch (e) {
    ["#h-ai", "#h-queue", "#h-store", "#h-capture"].forEach((id) => setPill(id, false, "App not reachable"));
  }
}
function setPill(sel, ok, title, text) {
  const el = $(sel);
  el.classList.toggle("ok", !!ok);
  el.classList.toggle("bad", !ok);
  el.title = title;
  if (text) el.textContent = text;
}

async function loadAlerts() {
  try {
    state.alerts = await api("/api/alerts?limit=50");
  } catch (_) { return; }
  const n = state.alerts.length;
  $("#alert-count").textContent = n >= 50 ? "50+" : n;
  $("#alert-count").classList.toggle("hot", n > 0);
  const fresh = state.alerts.filter((a) => !state.seenAlerts.has(a.id));
  fresh.forEach((a) => state.seenAlerts.add(a.id));
  if (state.alertsReady && fresh.length) {
    if (fresh.length > 3) toast(`${fresh.length} new alerts`, "Open Live › Events to review them.", () => goLiveNew());
    else fresh.forEach((a) => toast(`${a.use_case_name || "Event"} · ${a.camera_name}`, a.reason || a.summary || "", () => openEvent(a.id)));
    if (state.sound) beep(fresh.some((a) => a.risk_level === "high"));
  }
  state.alertsReady = true;
  renderMarkers();
}
$("#alert-btn").addEventListener("click", () => goLiveNew());
$("#sound-btn").addEventListener("click", () => {
  state.sound = !state.sound;
  $("#sound-btn").classList.toggle("off", !state.sound);
  $("#sound-btn").title = state.sound ? "Alert sound on" : "Alert sound off";
});

function beep(urgent) {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    [0, 0.25, ...(urgent ? [0.5] : [])].forEach((t) => {
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.frequency.value = urgent ? 880 : 660;
      g.gain.setValueAtTime(0.15, ctx.currentTime + t);
      g.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + t + 0.2);
      o.connect(g).connect(ctx.destination);
      o.start(ctx.currentTime + t);
      o.stop(ctx.currentTime + t + 0.2);
    });
  } catch (_) { /* audio blocked until user interacts */ }
}

function toast(title, text, onClick, kind = "") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.innerHTML = `<b>${esc(title)}</b><div class="small">${esc(text || "")}</div>`;
  el.addEventListener("click", () => { el.remove(); onClick && onClick(); });
  $("#toasts").prepend(el);
  [...$("#toasts").children].slice(3).forEach((old) => old.remove()); // max 3 on screen
  setTimeout(() => el.remove(), 9000);
}

/* ================================================================ cameras */
state.sgKnown = null;
async function loadCameras() {
  try {
    state.cameras = await api("/api/cameras");
  } catch (_) { return; }
  const now = Object.fromEntries(state.cameras.map((c) => [c.id, c.pending_suggestions || 0]));
  if (state.sgKnown) state.cameras.forEach((c) => {
    if (now[c.id] && !state.sgKnown[c.id]) toast(`✦ Qwen suggested use cases for ${c.name}`, "Click to review and approve them.", () => { showTab("cameras"); openSuggestions(c.id); }, "info");
  });
  state.sgKnown = now;
  renderCamList();
  renderMarkers();
  fillCameraSelects();
}

function fillCameraSelects() {
  $$(".camera-select").forEach((sel) => {
    const cur = sel.value;
    const opts = ['<option value="">All cameras</option>', ...state.cameras.map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`)];
    if (sel.dataset.sig !== opts.join("")) {
      sel.innerHTML = opts.join("");
      sel.dataset.sig = opts.join("");
      sel.value = cur;
    }
  });
}

const TYPE_LABEL = { file: "Video file", rtsp: "RTSP", http: "HTTP stream", webcam: "Webcam" };

function renderCamList() {
  $("#cam-count").textContent = state.cameras.length ? `(${state.cameras.length})` : "";
  if (!state.cameras.length) {
    $("#cam-list").innerHTML = '<div class="empty">No cameras yet. Add one above and click the map to place it.</div>';
    return;
  }
  $("#cam-list").innerHTML = state.cameras.map((c) => {
    const st = c.status || {};
    const src = c.source_type === "file" ? c.source.split(/[\\/]/).pop() : c.source.replace(/\/\/[^@/]*@/, "//***@");
    return `<div class="cam ${state.editing === c.id ? "selected" : ""}" data-id="${esc(c.id)}">
      <div class="name"><span class="dot ${esc(st.state || "stopped")}"></span>${esc(c.name)}${c.group_name ? `<span class="grp">${esc(c.group_name)}</span>` : ""}
        ${c.vertical_id ? `<span class="vbadge">${esc(lib.verticals.find((v) => v.id === c.vertical_id)?.name || c.vertical_id)}</span>` : ""}</div>
      <div class="meta" style="margin-bottom:4px">${(c.use_case_ids || []).length ? (c.use_case_ids || []).map((u) => esc(ucName(u))).join(" · ") : '<span style="color:var(--warn)">No use cases yet</span>'}</div>
      <div class="meta">${TYPE_LABEL[c.source_type]} · every ${fmtNum(c.interval_sec)}s · ${esc(src)}<br>
        ${esc(st.state || "stopped")} · ${fmtNum(st.snapshots || 0)} snapshots · last ${ago(st.last_snapshot_at)}${st.resolution ? " · " + esc(st.resolution) : ""}${st.agent_id ? " · via " + esc(st.agent_id) : ""}</div>
      ${st.last_error ? `<div class="err">${esc(st.last_error)}</div>` : ""}
      <div class="actions">
        ${c.pending_suggestions ? `<button class="btn small sug-btn" data-act="suggest">✦ Review ${c.pending_suggestions} AI suggestion${c.pending_suggestions > 1 ? "s" : ""}</button>` : ""}
        <button class="btn small" data-act="live">▶ Live</button>
        <button class="btn small" data-act="locate">Locate</button>
        <button class="btn small" data-act="edit">Edit</button>
        ${c.enabled ? '<button class="btn small" data-act="stop">Stop</button>' : '<button class="btn small good" data-act="start">Start</button>'}
        <button class="btn small" data-act="events">Events</button>
        <button class="btn small danger" data-act="delete">Delete</button>
      </div></div>`;
  }).join("");
}

$("#cam-list").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.closest(".cam").dataset.id;
  const cam = state.cameras.find((c) => c.id === id);
  const act = btn.dataset.act;
  try {
    if (act === "locate") { state.map.setView([cam.lat, cam.lng], 16); state.markers[id]?.openPopup(); }
    if (act === "edit") editCamera(cam);
    if (act === "suggest") return openSuggestions(id);
    if (act === "live") return openLive(id);
    if (act === "start") await api(`/api/cameras/${id}/start`, { method: "POST" });
    if (act === "stop") await api(`/api/cameras/${id}/stop`, { method: "POST" });
    if (act === "events") { liveShowCamera(id); }
    if (act === "delete" && confirm(`Delete camera "${cam.name}"? Its past events stay in the database.`)) {
      await api(`/api/cameras/${id}`, { method: "DELETE" });
      if (state.editing === id) resetForm();
    }
    loadCameras();
  } catch (err) { toast("Action failed", err.message, null, "info"); }
});

/* ================================================================ map */
function initMap(cfg) {
  const m = (cfg && cfg.map) || { tile_url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png", attribution: "&copy; OpenStreetMap contributors", center: [25.2048, 55.2708], zoom: 11 };
  state.map = L.map("map", { zoomControl: true }).setView(m.center, m.zoom);
  const street = L.tileLayer(m.tile_url, { maxZoom: 19, attribution: m.attribution });
  const layers = { Street: street };
  if (m.satellite_url) layers.Satellite = L.tileLayer(m.satellite_url, { maxZoom: 19, attribution: m.satellite_attribution });
  (layers.Satellite || street).addTo(state.map);
  if (layers.Satellite) L.control.layers(layers, null, { position: "topright" }).addTo(state.map);
  state.map.on("click", (e) => setFormLocation(e.latlng.lat, e.latlng.lng));
}

function setFormLocation(lat, lng) {
  $("#f-lat").value = lat.toFixed(6);
  $("#f-lng").value = lng.toFixed(6);
  if (!state.pickMarker) {
    state.pickMarker = L.circleMarker([lat, lng], { radius: 9, color: "#3fa7ff", weight: 3, fillOpacity: 0.3 }).addTo(state.map);
  } else state.pickMarker.setLatLng([lat, lng]);
  $("#f-error").textContent = "";
}
["#f-lat", "#f-lng"].forEach((s) => $(s).addEventListener("change", () => {
  const lat = parseFloat($("#f-lat").value), lng = parseFloat($("#f-lng").value);
  if (!isNaN(lat) && !isNaN(lng)) setFormLocation(lat, lng);
}));

/* ---------------------------------------------------------------- live view + map labels */
const liveUrl = (id) => `/api/cameras/${encodeURIComponent(id)}/live.mjpg?t=${Date.now()}`;
function stopStreams(root) {  // an MJPEG <img> keeps downloading until its src is cleared
  if (!root) return;
  (root.matches?.("img.live-stream") ? [root] : [...(root.querySelectorAll?.("img.live-stream") || [])])
    .forEach((i) => { i.removeAttribute("src"); i.src = "data:,"; });
}
function liveImg(id, cls = "") {
  return `<div class="live-wrap ${cls}"><img class="live-stream" src="${liveUrl(id)}" alt="live video"
    onerror="this.closest('.live-wrap').classList.add('failed')"><span class="live-badge">● LIVE</span>
    <div class="live-fail">Live video unavailable (camera stopped, unreachable, or too many viewers).</div></div>`;
}
function openLive(id) {
  const cam = state.cameras.find((c) => c.id === id);
  if (!cam) return;
  const st = cam.status || {};
  $("#modal-body").innerHTML = `<h3 style="margin-top:0">${esc(cam.name)} <span class="muted small">${esc(TYPE_LABEL[cam.source_type] || "")} · ${esc(st.state || "stopped")}${st.resolution ? " · " + esc(st.resolution) : ""}</span></h3>
    ${liveImg(id, "big")}
    <div class="muted small" style="margin-top:8px">${(cam.use_case_ids || []).map((u) => esc(ucName(u))).join(" · ") || "No use cases"} · snapshot every ${fmtNum(cam.interval_sec)} s · last ${ago(st.last_snapshot_at)}</div>
    <div class="acts" style="margin-top:10px;display:flex;gap:6px"><button class="btn small" onclick="liveShowCamera('${esc(id)}');$('#modal').hidden=true">Events</button>
    ${st.last_snapshot_url ? `<a class="btn small ghost" href="${esc(st.last_snapshot_url)}" target="_blank">Last snapshot</a>` : ""}</div>`;
  $("#modal").hidden = false;
}
window.openLive = openLive;
new MutationObserver(() => { if ($("#modal").hidden) stopStreams($("#modal-body")); }).observe($("#modal"), { attributes: true, attributeFilter: ["hidden"] });
new MutationObserver((ms) => ms.forEach((m) => m.removedNodes.forEach(stopStreams))).observe($("#modal-body"), { childList: true, subtree: true });
function labelMarker(m, cam) {  // camera name shown permanently above the pin
  if (!m.getTooltip()) m.bindTooltip(esc(cam.name), { permanent: true, direction: "top", offset: [0, -14], className: "cam-label" });
  else if (m._label !== cam.name) m.setTooltipContent(esc(cam.name));
  m._label = cam.name;
}

function pinIcon(cam, hasAlert) {
  const color = STATE_COLORS[cam.status?.state] || STATE_COLORS.stopped;
  return L.divIcon({ className: "", iconSize: [22, 22], iconAnchor: [11, 11],
    html: `<div class="cam-pin ${hasAlert ? "alert" : ""}" style="background:${color}" title="${esc(cam.name)}"></div>` });
}

function renderMarkers() {
  if (!state.map) return;
  const alertCams = new Set(state.alerts.map((a) => a.camera_id));
  const ids = new Set(state.cameras.map((c) => c.id));
  Object.keys(state.markers).forEach((id) => { if (!ids.has(id)) { state.markers[id].remove(); delete state.markers[id]; } });
  state.cameras.forEach((cam) => {
    let m = state.markers[cam.id];
    if (!m) {
      m = L.marker([cam.lat, cam.lng], { draggable: true, icon: pinIcon(cam, alertCams.has(cam.id)) }).addTo(state.map);
      m.bindPopup("", { minWidth: 320, maxWidth: 340 });
      m.on("popupopen", () => fillPopup(cam.id));
      m.on("popupclose", (e) => stopStreams(e.popup.getElement()));
      m.on("dragstart", () => (m._dragging = true));
      m.on("dragend", async () => {
        m._dragging = false;
        const p = m.getLatLng();
        try {
          await api(`/api/cameras/${cam.id}`, { method: "PATCH", body: JSON.stringify({ lat: p.lat, lng: p.lng }) });
          toast("Location updated", state.cameras.find((c) => c.id === cam.id)?.name || "", null, "info");
          loadCameras();
        } catch (err) { toast("Could not move camera", err.message, null, "info"); }
      });
      state.markers[cam.id] = m;
    } else if (!m._dragging) {
      const cur = m.getLatLng();
      if (cur.lat !== cam.lat || cur.lng !== cam.lng) m.setLatLng([cam.lat, cam.lng]);
    }
    const sig = `${cam.status?.state}|${alertCams.has(cam.id)}|${cam.name}`;
    if (m._sig !== sig) { m._sig = sig; m.setIcon(pinIcon(cam, alertCams.has(cam.id))); }
    labelMarker(m, cam);
  });
  if (!state.fitted && state.cameras.length) {
    state.fitted = true;
    state.map.fitBounds(L.latLngBounds(state.cameras.map((c) => [c.lat, c.lng])).pad(0.3), { maxZoom: 15 });
  }
}

async function fillPopup(camId) {
  const cam = state.cameras.find((c) => c.id === camId);
  const m = state.markers[camId];
  if (!cam || !m) return;
  const st = cam.status || {};
  // built once: replacing the popup content would restart the live stream
  m.setPopupContent(`<div class="popup"><div class="ptitle"><b>${esc(cam.name)}</b> <span class="muted small">${esc(st.state || "stopped")} · last ${ago(st.last_snapshot_at)}</span></div>
    ${liveImg(camId)}<div class="pbody"><div class="sum muted">Loading latest analysis…</div></div>
    <div class="acts"><button class="btn small" onclick="openLive('${esc(camId)}')">⛶ Bigger</button></div></div>`);
  const body = () => m.getPopup()?.getElement()?.querySelector(".pbody");
  try {
    const [snap] = await api(`/api/snapshots?camera_id=${encodeURIComponent(camId)}&limit=1`);
    const b = body();
    if (b) b.innerHTML = snap ? `<div class="sum">${esc(snap.summary || snap.error || "")}</div><div class="chips" style="margin-top:6px">${countChips(snap)}</div>
      <button class="btn small ghost" style="margin-top:6px" onclick="openSnapshot('${esc(snap.id)}')">Latest analysis</button>` : '<div class="sum muted">No analysis yet.</div>';
  } catch (_) { const b = body(); if (b) b.innerHTML = ""; }
}

/* ================================================================ camera form */
const PLACEHOLDER = { rtsp: "rtsp://user:pass@192.168.1.10:554/stream1", http: "http://192.168.1.20/video.mjpg", webcam: "0" };
function onTypeChange() {
  const t = $("#f-type").value;
  $("#f-file-box").hidden = t !== "file";
  $("#f-source-box").hidden = t === "file";
  $("#f-source").placeholder = PLACEHOLDER[t] || "";
}
$("#f-type").addEventListener("change", onTypeChange);

async function loadVideos(select) {
  const vids = await api("/api/videos").catch(() => []);
  const cur = select || $("#f-video").value;
  $("#f-video").innerHTML = '<option value="">Choose an uploaded video…</option>' +
    vids.map((v) => `<option value="${esc(v.path)}">${esc(v.name)} (${(v.size / 1e6).toFixed(1)} MB)</option>`).join("");
  $("#f-video").value = cur;
}

$("#f-upload").addEventListener("change", async () => {
  const file = $("#f-upload").files[0];
  if (!file) return;
  $("#f-upload-status").textContent = `Uploading ${file.name}…`;
  const fd = new FormData();
  fd.append("file", file);
  try {
    const r = await api("/api/uploads", { method: "POST", body: fd });
    await loadVideos(r.path);
    $("#f-upload-status").textContent = `Uploaded ${r.name}`;
    if (!$("#f-name").value) $("#f-name").value = r.name.replace(/\.[^.]+$/, "");
  } catch (e) {
    $("#f-upload-status").textContent = `Upload failed: ${e.message}`;
  }
  $("#f-upload").value = "";
});

/* ================================================================ use case library (shared) */
const lib = { verticals: [], useCases: [], byId: {} };
const ucName = (id) => lib.byId[id]?.name || TYPE_LABELS[id] || id;
async function loadLibrary() {
  try {
    const [v, u] = await Promise.all([api("/api/verticals"), api("/api/use-cases")]);
    lib.verticals = v;
    lib.useCases = u;
    lib.byId = Object.fromEntries(u.map((x) => [x.id, x]));
    u.forEach((x) => { TYPE_LABELS[x.id] = x.name; });
  } catch (_) { return; }
  const vsel = $("#f-vertical"), cur = vsel.value;
  vsel.innerHTML = '<option value="">Not set (AI will suggest)</option>' + lib.verticals.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("");
  vsel.value = cur;
  const esel = $("#e-uc"), ecur = esel.value;
  esel.innerHTML = '<option value="">Any</option>' + lib.useCases.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("");
  esel.value = ecur;
  renderUcPicker();
  if (state.tab === "usecases") renderLibrary();
}
function ruleText(u) {
  if (u.kind === "event") return `detected, confidence ≥ ${Math.round((u.min_confidence ?? 0.6) * 100)}%`;
  const unit = u.unit ? ` ${u.unit}` : "";
  if (u.alert_threshold == null) return `rating ${u.scale_min}–${u.scale_max}${unit}, saved in metadata only`;
  return `alert when ${u.higher_is_better ? "<" : ">"} ${u.alert_threshold}${unit} (scale ${u.scale_min}–${u.scale_max})`;
}
const everyText = (s) => (!s ? "every snapshot" : s < 60 ? `${s}s` : s % 3600 === 0 ? `${s / 3600} h` : `${Math.round(s / 60)} min`);

/* ---------- camera form: vertical + use case picker */
state.ucSelected = new Set();
const KIND_LABEL = { event: "event", kpi: "rating" };
const kindBadge = (k) => `<span class="kind ${k}">${KIND_LABEL[k] || k || ""}</span>`;
function renderUcPicker() {
  const box = $("#f-uc-list");
  if (!box) return;
  const vert = $("#f-vertical").value, all = $("#f-uc-all").checked;
  const groups = {};
  lib.useCases.forEach((u) => {
    const show = all || !vert || u.vertical_id === vert || u.vertical_id === "general" || state.ucSelected.has(u.id);
    if (show) (groups[u.vertical_id || ""] = groups[u.vertical_id || ""] || []).push(u);
  });
  const vname = (id) => lib.verticals.find((v) => v.id === id)?.name || "Other";
  const rank = (id) => (id === vert ? 0 : id === "general" ? 1 : 2);
  const order = Object.keys(groups).sort((a, b) => rank(a) - rank(b) || vname(a).localeCompare(vname(b)));
  box.innerHTML = order.map((vid) => `<div class="vh">${esc(vname(vid))}</div>` + groups[vid].map((u) =>
    `<label title="${esc(u.question)}"><input type="checkbox" value="${esc(u.id)}" ${state.ucSelected.has(u.id) ? "checked" : ""}>
      ${esc(u.name)} ${kindBadge(u.kind)}${u.enabled ? "" : ' <span class="muted small">(disabled)</span>'}</label>`).join("")).join("")
    || '<div class="muted small">No use cases in the library yet.</div>';
  $("#f-uc-count").textContent = state.ucSelected.size ? `(${state.ucSelected.size} selected)` : "";
}
$("#f-uc-list").addEventListener("change", (e) => {
  if (e.target.type !== "checkbox") return;
  e.target.checked ? state.ucSelected.add(e.target.value) : state.ucSelected.delete(e.target.value);
  $("#f-uc-count").textContent = state.ucSelected.size ? `(${state.ucSelected.size} selected)` : "";
});
$("#f-vertical").addEventListener("change", renderUcPicker);
$("#f-uc-all").addEventListener("change", renderUcPicker);
$("#f-suggest").addEventListener("click", async () => {
  const id = state.editing;
  $("#f-suggest").disabled = true;
  $("#f-suggest").textContent = "✦ Asking Qwen…";
  try {
    await api(`/api/cameras/${id}/suggest`, { method: "POST" });
    await loadCameras();
    openSuggestions(id);
  } catch (e) { toast("Could not get suggestions", e.message, null, "info"); }
  $("#f-suggest").disabled = false;
  $("#f-suggest").textContent = "✦ Suggest with AI";
});

function editCamera(cam) {
  state.editing = cam.id;
  $("#form-title").textContent = `Edit · ${cam.name}`;
  $("#f-submit").textContent = "Save changes";
  $("#f-cancel").hidden = false;
  $("#f-new").hidden = false;
  $("#f-suggest").hidden = false;
  $("#f-name").value = cam.name;
  $("#f-type").value = cam.source_type;
  onTypeChange();
  if (cam.source_type === "file") {
    loadVideos(cam.source).then(() => {
      if ($("#f-video").value !== cam.source) {
        $("#f-video").insertAdjacentHTML("beforeend", `<option value="${esc(cam.source)}">${esc(cam.source)}</option>`);
        $("#f-video").value = cam.source;
      }
    });
  } else $("#f-source").value = cam.source;
  $("#f-interval").value = cam.interval_sec;
  $("#f-prompt").value = cam.prompt || "";
  $("#f-group").value = cam.group_name || "";
  $("#f-vertical").value = cam.vertical_id || "";
  state.ucSelected = new Set(cam.use_case_ids || []);
  renderUcPicker();
  $("#f-enabled").checked = cam.enabled;
  setFormLocation(cam.lat, cam.lng);
  renderCamList();
  $(".side").scrollTop = 0;
}

function resetForm() {
  state.editing = null;
  $("#cam-form").reset();
  $("#form-title").textContent = "Add camera";
  $("#f-submit").textContent = "Add camera";
  $("#f-cancel").hidden = true;
  $("#f-new").hidden = true;
  $("#f-suggest").hidden = true;
  $("#f-error").textContent = "";
  $("#f-upload-status").textContent = "";
  state.ucSelected = new Set();
  renderUcPicker();
  onTypeChange();
  if (state.pickMarker) { state.pickMarker.remove(); state.pickMarker = null; }
  renderCamList();
}
$("#f-cancel").addEventListener("click", resetForm);
$("#f-new").addEventListener("click", resetForm);

$("#cam-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const t = $("#f-type").value;
  const source = t === "file" ? $("#f-video").value : $("#f-source").value.trim();
  const lat = parseFloat($("#f-lat").value), lng = parseFloat($("#f-lng").value);
  const err = (m) => ($("#f-error").textContent = m);
  if (!$("#f-name").value.trim()) return err("Enter a camera name.");
  if (!source) return err(t === "file" ? "Choose or upload a video file." : "Enter the stream address.");
  if (isNaN(lat) || isNaN(lng)) return err("Click the map to set the camera location.");
  const interval = parseFloat($("#f-interval").value);
  if (!(interval >= 1)) return err("Snapshot interval must be at least 1 second.");
  const body = { name: $("#f-name").value.trim(), source_type: t, source, lat, lng, interval_sec: interval,
    prompt: $("#f-prompt").value.trim() || null, group_name: $("#f-group").value.trim() || null,
    vertical_id: $("#f-vertical").value || null, use_case_ids: [...state.ucSelected], enabled: $("#f-enabled").checked };
  $("#f-submit").disabled = true;
  try {
    if (state.editing) {
      await api(`/api/cameras/${state.editing}`, { method: "PATCH", body: JSON.stringify(body) });
      toast("Camera updated", `${body.name} · ${body.use_case_ids.length} use cases`, null, "info");
    } else {
      await api("/api/cameras", { method: "POST", body: JSON.stringify(body) });
      toast("Camera added", body.use_case_ids.length ? `${body.name} · ${body.use_case_ids.length} use cases`
        : `${body.name} · Qwen will suggest use cases after the first snapshot`, null, "info");
    }
    resetForm();
    await loadCameras();
    loadGroups();
    loadLibrary();
  } catch (ex) { err(ex.message); }
  $("#f-submit").disabled = false;
});

/* ---------- AI suggestions review (operator approves) */
async function openSuggestions(camId) {
  const cam = state.cameras.find((c) => c.id === camId);
  let list;
  try { list = await api(`/api/suggestions?camera_id=${encodeURIComponent(camId)}`); } catch (e) { return toast("Could not load suggestions", e.message, null, "info"); }
  const item = (s) => {
    let title, body = "";
    if (s.kind === "vertical") title = `Vertical: ${s.vertical_name}`;
    else if (s.kind === "use_case") {
      const u = s.use_case || {};
      title = `${u.name || s.value} ${kindBadge(u.kind)}`;
      body = `<div class="q">${esc(u.question || "")}</div><div class="muted small">${esc(u.id ? ruleText(u) + " · " + everyText(u.interval_sec) : "")}</div>`;
    } else {
      const p = s.value;
      title = `New: ${esc(p.name)} ${kindBadge(p.kind)}`;
      body = `<div class="q">${esc(p.question)}</div>`;
    }
    return `<div class="sug" data-id="${esc(s.id)}"><div><div class="t">${title}</div>${body}
      ${s.reason ? `<div class="r">Qwen: ${esc(s.reason)}</div>` : ""}</div>
      <div class="acts"><button class="btn small primary" data-sg="accept">Accept</button><button class="btn small" data-sg="reject">Reject</button></div></div>`;
  };
  $("#modal-body").innerHTML = `<h3 style="margin-top:0">✦ Qwen's suggestions for ${esc(cam?.name || "camera")}</h3>
    <p class="muted small" style="margin-top:-6px">Qwen looked at the latest snapshot. Nothing changes until you accept.</p>
    <div id="sug-list">${list.length ? list.map(item).join("") : '<div class="empty">No pending suggestions.</div>'}</div>
    ${list.length ? `<div class="row-between" style="justify-content:flex-end;gap:8px"><button class="btn" id="sug-none">Reject all</button><button class="btn primary" id="sug-all">Accept all</button></div>` : ""}`;
  $("#modal").hidden = false;
  const act = async (id, what) => { await api(`/api/suggestions/${id}/${what}`, { method: "POST" }); };
  $("#sug-list").onclick = async (e) => {
    const b = e.target.closest("button[data-sg]");
    if (!b) return;
    const row = b.closest(".sug");
    try { await act(row.dataset.id, b.dataset.sg); row.remove(); } catch (ex) { toast("Failed", ex.message, null, "info"); }
    await Promise.all([loadCameras(), loadLibrary()]);
    if (state.editing === camId) editCamera(state.cameras.find((c) => c.id === camId));
    if (!$("#sug-list .sug")) { $("#modal").hidden = true; toast("Suggestions handled", cam?.name || "", null, "info"); }
  };
  const bulk = async (what) => {
    for (const s of list) { try { await act(s.id, what); } catch (_) { /* already handled */ } }
    $("#modal").hidden = true;
    await Promise.all([loadCameras(), loadLibrary()]);
    if (state.editing === camId) editCamera(state.cameras.find((c) => c.id === camId));
    toast(what === "accept" ? "All suggestions accepted" : "All suggestions rejected", cam?.name || "", null, "info");
  };
  if (list.length) { $("#sug-all").onclick = () => bulk("accept"); $("#sug-none").onclick = () => bulk("reject"); }
}
window.openSuggestions = openSuggestions;

/* ================================================================ event + snapshot cards and modals */
function riskChip(ev) {
  if (!ev.analysis_ok) return '<span class="chip risk-high">analysis failed</span>';
  return `<span class="chip risk-${esc(ev.risk_level)}">${esc(ev.risk_level)}${ev.use_case_id ? " severity" : " risk"}</span>`;
}
function countChips(ev) {
  if (!ev.analysis_ok) return "";
  return `<span class="chip">👤 ${fmtNum(ev.people_count)}</span><span class="chip">🚗 ${fmtNum(ev.vehicle_count)}</span>` +
    (ev.scene_type ? `<span class="chip">${esc(ev.scene_type)}</span>` : "");
}
const STATUS_LABEL = { open: "New", acknowledged: "True", false_alarm: "False", ignored: "Ignored" };
const STATUS_TOAST = { open: "Moved back to New", acknowledged: "Marked as True (real incident)", false_alarm: "Marked as False alarm", ignored: "Ignored" };
function statusButtons(id, withNote) {
  const note = withNote ? ", $('#ack-note').value" : "";
  return `<button class="btn small primary" onclick="ackEvent('${esc(id)}','acknowledged'${note})">True</button>
    <button class="btn small" onclick="ackEvent('${esc(id)}','false_alarm'${note})">False</button>
    <button class="btn small" onclick="ackEvent('${esc(id)}','ignored'${note})">Ignore</button>`;
}
function ucValue(id, r) {
  const u = lib.byId[id];
  if (!r) return "—";
  if (r.kind === "event" || r.detected !== undefined) return r.detected ? `detected (${Math.round((r.confidence || 0) * 100)}%)` : `no (${Math.round((r.confidence || 0) * 100)}%)`;
  return `${r.score}${u?.unit ? " " + u.unit : u ? "/" + u.scale_max : ""}`;
}
function ucChips(md) {
  return Object.entries(md.uc || {}).map(([id, r]) =>
    `<span class="chip ${r.alert ? "risk-high" : ""}" title="${esc(r.reason || "")}">${esc(ucName(id))}: ${esc(ucValue(id, r))}</span>`).join("");
}
function ucTable(uc) {
  const rows = Object.entries(uc || {});
  if (!rows.length) return '<div class="muted small">No use cases were asked on this snapshot.</div>';
  return `<table class="ucres">${rows.map(([id, r]) => `<tr class="${r.alert ? "hit" : ""}"><td><b>${esc(ucName(id))}</b>${r.alert ? ' <span class="chip risk-high">event raised</span>' : ""}</td>
    <td>${esc(ucValue(id, r))}</td><td class="muted">${esc(r.reason || "")}</td></tr>`).join("")}</table>`;
}

function eventCard(ev) {
  if (!ev.use_case_id) return snapshotCard(ev);
  return `<div class="ev ${esc(ev.risk_level)}">
    ${ev.snapshot_url ? `<img loading="lazy" src="${esc(ev.snapshot_url)}" onclick="openEvent('${esc(ev.id)}')" alt="">` : ""}
    <div class="body">
      <div class="head"><b>${esc(ev.use_case_name)} · ${esc(ev.camera_name)}</b><span title="${esc(fmtTime(ev.timestamp))}">${ago(ev.timestamp)}</span></div>
      <div class="summary">${esc(ev.summary)}</div>
      <div class="chips">${riskChip(ev)}
        ${STATUS_LABEL[ev.status] ? `<span class="chip st-${esc(ev.status)}">${STATUS_LABEL[ev.status]}</span>` : ""}</div>
      <div class="foot"><button class="btn small" onclick="openEvent('${esc(ev.id)}')">Details</button>
        ${ev.status === "open" ? statusButtons(ev.id, false) : ""}</div>
    </div></div>`;
}
function snapshotCard(md) {
  const n = (md.event_ids || []).length || (md.event_types || []).length;
  return `<div class="ev ${!md.analysis_ok ? "failed" : n ? "high" : ""}">
    ${md.snapshot_url ? `<img loading="lazy" src="${esc(md.snapshot_url)}" onclick="openSnapshot('${esc(md.id)}')" alt="">` : ""}
    <div class="body">
      <div class="head"><b>${esc(md.camera_name)}</b><span title="${esc(fmtTime(md.timestamp))}">${ago(md.timestamp)}</span></div>
      <div class="summary">${esc(md.analysis_ok ? md.summary : md.error)}</div>
      <div class="chips">${countChips(md)}${n ? `<span class="chip risk-high">${n} event${n > 1 ? "s" : ""}</span>` : ""}
        ${md.score ? `<span class="chip">match ${Number(md.score).toFixed(2)}</span>` : ""}</div>
      <div class="chips">${ucChips(md)}</div>
      <div class="foot"><button class="btn small" onclick="openSnapshot('${esc(md.id)}')">Details</button></div>
    </div></div>`;
}

async function ackEvent(id, status, note) {
  try {
    await api(`/api/events/${id}/ack`, { method: "POST", body: JSON.stringify({ status, note: note || null }) });
    toast(STATUS_TOAST[status] || "Updated", "", null, "info");
    loadAlerts();
    if (state.tab === "live") loadLive();
    if (state.tab === "dashboard") loadDashboard();
    if (!$("#modal").hidden) openEvent(id);
  } catch (e) { toast("Could not update event", e.message, null, "info"); }
}

function metaList(md) {
  const list = (arr) => (arr && arr.length ? arr.map(esc).join(", ") : "—");
  return `<dt>Scene</dt><dd>${esc(md.summary || "—")}</dd>
    <dt>People / vehicles</dt><dd>${fmtNum(md.people_count)} / ${fmtNum(md.vehicle_count)}</dd>
    <dt>Objects</dt><dd>${list(md.objects)}</dd><dt>Activities</dt><dd>${list(md.activities)}</dd><dt>Tags</dt><dd>${list(md.tags)}</dd>`;
}

async function openEvent(id) {
  let ev;
  try { ev = await api(`/api/events/${id}`); } catch (e) { return toast("Could not load event", e.message, null, "info"); }
  const md = ev.metadata || {};
  const val = ev.use_case_kind === "kpi" ? `${ev.score}${lib.byId[ev.use_case_id]?.unit ? " " + lib.byId[ev.use_case_id].unit : ""}` : `${Math.round((ev.confidence || 0) * 100)}% confidence`;
  $("#modal-body").innerHTML = `
    <h3 style="margin-top:0">${esc(ev.use_case_name)} <span class="muted small">${esc(ev.camera_name)} · ${esc(fmtTime(ev.timestamp))}</span></h3>
    <div class="detail">
      <div>${ev.snapshot_url ? `<a href="${esc(ev.snapshot_url)}" target="_blank"><img src="${esc(ev.snapshot_url)}" alt=""></a>` : ""}
        <p>${esc(ev.summary)}</p><div class="chips">${riskChip(ev)}<span class="chip">${esc(val)}</span></div>
        <h4 style="margin:14px 0 4px">All use-case answers on this snapshot</h4>${ucTable(md.uc)}</div>
      <div>
        <dl>
          <dt>Status</dt><dd>${esc(STATUS_LABEL[ev.status] || "—")}${ev.ack_at ? ` · ${esc(fmtTime(ev.ack_at))} (after ${fmtDur(ev.ack_delay_sec)})` : ""}</dd>
          ${ev.ack_note ? `<dt>Operator note</dt><dd>${esc(ev.ack_note)}</dd>` : ""}
          <dt>Use case</dt><dd>${esc(ev.use_case_name)} <span class="kind ${esc(ev.use_case_kind)}">${esc(ev.use_case_kind)}</span><br><span class="muted small">${esc(lib.byId[ev.use_case_id]?.question || "")}</span></dd>
          <dt>Qwen's reason</dt><dd>${esc(ev.reason || "—")}</dd>
          ${metaList(md)}
          <dt>Location</dt><dd>${ev.location ? `${ev.location.lat.toFixed(5)}, ${ev.location.lon.toFixed(5)}` : "—"}</dd>
          <dt>Indices</dt><dd class="small">event ${esc(ev.id)} (va-events)<br>snapshot <a href="#" onclick="openSnapshot('${esc(ev.metadata_id)}');return false">${esc(ev.metadata_id || "—")}</a> (va-metadata)</dd>
        </dl>
        <textarea id="ack-note" rows="2" placeholder="Operator note (optional)"></textarea>
        <div class="row-between" style="justify-content:flex-start;gap:6px">
          ${ev.status === "open" ? statusButtons(ev.id, true) : `<button class="btn small" onclick="ackEvent('${esc(ev.id)}','open')">Move back to New</button>`}
        </div>
        <details style="margin-top:10px"><summary class="muted small">Raw model response</summary><pre>${esc(md.raw_response || "")}</pre></details>
      </div>
    </div>`;
  $("#modal").hidden = false;
}

async function openSnapshot(id) {
  let md;
  try { md = await api(`/api/snapshots/${id}`); } catch (e) { return toast("Could not load snapshot", e.message, null, "info"); }
  const evs = md.events || [];
  $("#modal-body").innerHTML = `
    <h3 style="margin-top:0">Snapshot · ${esc(md.camera_name)} <span class="muted small">${esc(fmtTime(md.timestamp))}</span></h3>
    <div class="detail">
      <div>${md.snapshot_url ? `<a href="${esc(md.snapshot_url)}" target="_blank"><img src="${esc(md.snapshot_url)}" alt=""></a>` : ""}
        <p>${esc(md.analysis_ok ? md.summary : md.error)}</p><div class="chips">${countChips(md)}</div>
        <h4 style="margin:14px 0 4px">Use-case answers</h4>${ucTable(md.uc)}</div>
      <div>
        <dl>${metaList(md)}
          <dt>Vertical / group</dt><dd>${esc(lib.verticals.find((v) => v.id === md.vertical_id)?.name || "—")} / ${esc(md.group || "—")}</dd>
          <dt>Events raised</dt><dd>${evs.length ? evs.map((e) => `<a href="#" onclick="openEvent('${esc(e.id)}');return false">${esc(e.use_case_name)}</a> <span class="chip st-${esc(e.status)}">${STATUS_LABEL[e.status] || ""}</span>`).join("<br>") : "none"}</dd>
          <dt>Model</dt><dd>${esc(md.model)} · ${fmtNum(md.latency_ms)} ms</dd>
          <dt>Index</dt><dd class="small">${esc(md.id)} (va-metadata)</dd>
        </dl>
        <details style="margin-top:10px"><summary class="muted small">Raw model response</summary><pre>${esc(md.raw_response || md.error || "")}</pre></details>
      </div>
    </div>`;
  $("#modal").hidden = false;
}
window.openEvent = openEvent;
window.openSnapshot = openSnapshot;
window.ackEvent = ackEvent;
$("#modal-close").addEventListener("click", () => ($("#modal").hidden = true));
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") $("#modal").hidden = true; });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#modal").hidden = true; });

/* ================================================================ snapshot history (metadata index) */
function setEventsMode(mode) {
  state.eventsMode = ["all", "events", "failed"].includes(mode) ? mode : "all";
  $$("#e-mode button").forEach((b) => b.classList.toggle("active", b.dataset.mode === state.eventsMode));
}
$$("#e-mode button").forEach((b) => b.addEventListener("click", () => { setEventsMode(b.dataset.mode); loadEvents(); }));
["#e-camera", "#e-uc"].forEach((s) => $(s).addEventListener("change", loadEvents));

async function loadEvents() {
  const p = new URLSearchParams({ limit: 60 });
  if ($("#e-camera").value) p.set("camera_id", $("#e-camera").value);
  if ($("#e-uc").value) p.set("use_case", $("#e-uc").value);
  if (state.eventsMode === "events") p.set("with_events", "true");
  if (state.eventsMode === "failed") p.set("failed_only", "true");
  try {
    const rows = await api(`/api/snapshots?${p}`);
    $("#e-list").innerHTML = rows.length ? rows.map(snapshotCard).join("") : '<div class="empty">No snapshots yet.</div>';
  } catch (e) {
    $("#e-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}

/* ================================================================ search (metadata index) */
$("#s-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const p = new URLSearchParams({ q: $("#s-q").value.trim(), limit: 40 });
  if ($("#s-range").value) p.set("range", $("#s-range").value);
  if ($("#s-camera").value) p.set("camera_id", $("#s-camera").value);
  if ($("#s-risk").value) p.set("risk_level", $("#s-risk").value);
  $("#s-info").textContent = "Searching…";
  try {
    const r = await api(`/api/search?${p}`);
    $("#s-info").textContent = `${r.results.length} snapshot(s) · ${r.semantic ? "semantic (vector) + keyword search" : "keyword search only (embedding model not reachable)"} over every analysed snapshot`;
    $("#s-list").innerHTML = r.results.length ? r.results.map(snapshotCard).join("") : '<div class="empty">Nothing found. Try other words.</div>';
  } catch (ex) {
    $("#s-info").textContent = ex.message;
    $("#s-list").innerHTML = "";
  }
});

/* ================================================================ REPORTS · Use cases library */
state.libVertical = "__all";
function renderLibrary() {
  const counts = {};
  lib.useCases.forEach((u) => { counts[u.vertical_id || "__none"] = (counts[u.vertical_id || "__none"] || 0) + 1; });
  const items = [["__all", "All use cases", lib.useCases.length], ...lib.verticals.map((v) => [v.id, v.name, counts[v.id] || 0])];
  if (counts.__none) items.push(["__none", "No vertical", counts.__none]);
  $("#vert-list").innerHTML = items.map(([id, name, n]) => `<button data-v="${esc(id)}" class="${state.libVertical === id ? "active" : ""}">${esc(name)}<span>${n}
    ${!id.startsWith("__") ? `<i title="Delete vertical" data-del="${esc(id)}" style="margin-left:8px;cursor:pointer">✕</i>` : ""}</span></button>`).join("");
  const sel = state.libVertical;
  const rows = lib.useCases.filter((u) => sel === "__all" || (sel === "__none" ? !u.vertical_id : u.vertical_id === sel));
  $("#uc-title").textContent = sel === "__all" ? "All use cases" : sel === "__none" ? "Use cases without a vertical" : `${lib.verticals.find((v) => v.id === sel)?.name || sel} use cases`;
  $("#uc-rows").innerHTML = rows.length ? rows.map((u) => `<tr class="${u.enabled ? "" : "off"}">
      <td><b>${esc(u.name)}</b> ${u.source === "ai" ? '<span class="chip">✦ AI</span>' : ""}<div class="q">${esc(u.question)}</div></td>
      <td>${kindBadge(u.kind)}<div class="muted small">${esc(u.severity)} severity</div></td>
      <td class="small">${esc(ruleText(u))}</td>
      <td class="small">${esc(everyText(u.interval_sec))}</td>
      <td class="small">${u.camera_count || 0}</td>
      <td class="acts"><button class="btn small" data-uc="test" data-id="${esc(u.id)}">Test</button>
        <button class="btn small" data-uc="edit" data-id="${esc(u.id)}">Edit</button>
        <button class="btn small" data-uc="toggle" data-id="${esc(u.id)}">${u.enabled ? "Disable" : "Enable"}</button>
        <button class="btn small danger" data-uc="delete" data-id="${esc(u.id)}">Delete</button></td></tr>`).join("")
    : '<tr><td colspan="6" class="empty">No use cases here yet. Add one, or let Qwen suggest them for a camera.</td></tr>';
}
$("#vert-list").addEventListener("click", async (e) => {
  const del = e.target.closest("[data-del]");
  if (del) {
    e.stopPropagation();
    const v = lib.verticals.find((x) => x.id === del.dataset.del);
    if (!confirm(`Delete the vertical "${v?.name}"? Its use cases are kept (without a vertical).`)) return;
    try { await api(`/api/verticals/${del.dataset.del}`, { method: "DELETE" }); } catch (ex) { return toast("Failed", ex.message, null, "info"); }
    state.libVertical = "__all";
    return loadLibrary();
  }
  const b = e.target.closest("button[data-v]");
  if (b) { state.libVertical = b.dataset.v; renderLibrary(); }
});
$("#vert-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const v = await api("/api/verticals", { method: "POST", body: JSON.stringify({ name: $("#vert-name").value.trim() }) });
    $("#vert-name").value = "";
    state.libVertical = v.id;
    await loadLibrary();
    toast("Vertical added", `${v.name}: now add its use cases`, null, "info");
  } catch (ex) { toast("Could not add vertical", ex.message, null, "info"); }
});
$("#uc-add").addEventListener("click", () => openUseCaseForm(null));
$("#uc-rows").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-uc]");
  if (!b) return;
  const u = lib.byId[b.dataset.id];
  try {
    if (b.dataset.uc === "edit") return openUseCaseForm(u);
    if (b.dataset.uc === "test") return openUseCaseTest(u);
    if (b.dataset.uc === "toggle") await api(`/api/use-cases/${u.id}`, { method: "PATCH", body: JSON.stringify({ enabled: !u.enabled }) });
    if (b.dataset.uc === "delete") {
      if (!confirm(`Delete "${u.name}"? It is removed from ${u.camera_count || 0} camera(s). Stored results stay in Elasticsearch.`)) return;
      await api(`/api/use-cases/${u.id}`, { method: "DELETE" });
    }
    await loadLibrary();
  } catch (ex) { toast("Failed", ex.message, null, "info"); }
});

function openUseCaseForm(u) {
  const v = u || { kind: "event", severity: "medium", min_confidence: 0.6, scale_min: 0, scale_max: 10, higher_is_better: true, interval_sec: 0, enabled: true,
    vertical_id: state.libVertical.startsWith("__") ? "" : state.libVertical };
  const opt = (val, label, cur) => `<option value="${esc(val)}" ${String(cur) === String(val) ? "selected" : ""}>${esc(label)}</option>`;
  $("#modal-body").innerHTML = `<h3 style="margin-top:0">${u ? "Edit use case" : "New use case"}</h3>
    <form id="ucf" class="form-grid" autocomplete="off">
      <label>Name<input id="ucf-name" required maxlength="80" value="${esc(v.name || "")}" placeholder="e.g. Park cleanliness"></label>
      <label>Vertical<select id="ucf-vertical">${opt("", "None", v.vertical_id || "")}${lib.verticals.map((x) => opt(x.id, x.name, v.vertical_id || "")).join("")}</select></label>
      <label class="full">Prompt: the question Qwen answers about this camera view<textarea id="ucf-q" rows="3" required minlength="5" placeholder="e.g. How clean is the park? 10 = spotless, 0 = very dirty.">${esc(v.question || "")}</textarea></label>
      <label>Type<select id="ucf-kind">${opt("event", "Event · yes/no question, raises an event when detected", v.kind)}${opt("kpi", "Rating · score saved in metadata for KPIs (optional alert threshold)", v.kind)}</select></label>
      <label>Severity of the event<select id="ucf-sev">${["low", "medium", "high"].map((x) => opt(x, x, v.severity)).join("")}</select></label>
      <label class="ev-only">Minimum confidence to raise an event (0–1)<input id="ucf-conf" type="number" min="0" max="1" step="0.05" value="${v.min_confidence ?? 0.6}"></label>
      <label class="kpi-only">Scale from<input id="ucf-min" type="number" step="any" value="${v.scale_min ?? 0}"></label>
      <label class="kpi-only">Scale to<input id="ucf-max" type="number" step="any" value="${v.scale_max ?? 10}"></label>
      <label class="kpi-only">Unit (optional)<input id="ucf-unit" maxlength="20" value="${esc(v.unit || "")}" placeholder="e.g. people, %"></label>
      <label class="kpi-only">Better is<select id="ucf-hib">${opt("1", "Higher (e.g. cleanliness)", v.higher_is_better ? 1 : 0)}${opt("0", "Lower (e.g. queue length)", v.higher_is_better ? 1 : 0)}</select></label>
      <label class="kpi-only">Raise an event when worse than (optional)<input id="ucf-thr" type="number" step="any" value="${v.alert_threshold ?? ""}" placeholder="e.g. 4"></label>
      <label>Ask every<select id="ucf-int">${[[0, "snapshot"], [60, "1 minute"], [300, "5 minutes"], [600, "10 minutes"], [900, "15 minutes"], [1800, "30 minutes"], [3600, "1 hour"]]
        .map(([s2, l]) => opt(s2, l, v.interval_sec)).join("")}${[0, 60, 300, 600, 900, 1800, 3600].includes(Number(v.interval_sec)) ? "" : opt(v.interval_sec, everyText(v.interval_sec), v.interval_sec)}</select></label>
      <label class="check full"><input type="checkbox" id="ucf-en" ${v.enabled ? "checked" : ""}> Enabled</label>
      <div class="form-error full" id="ucf-err"></div>
      <div class="row-between full"><button type="button" class="btn ghost" onclick="document.getElementById('modal').hidden=true">Cancel</button>
        <button class="btn primary">${u ? "Save" : "Add use case"}</button></div>
    </form>`;
  const sync = () => {
    const kpi = $("#ucf-kind").value === "kpi";
    $$("#ucf .kpi-only").forEach((x) => (x.hidden = !kpi));
    $$("#ucf .ev-only").forEach((x) => (x.hidden = kpi));
  };
  $("#ucf-kind").onchange = sync;
  sync();
  $("#modal").hidden = false;
  $("#ucf").onsubmit = async (e) => {
    e.preventDefault();
    const kind = $("#ucf-kind").value, thr = $("#ucf-thr").value;
    const body = { name: $("#ucf-name").value.trim(), vertical_id: $("#ucf-vertical").value || null, question: $("#ucf-q").value.trim(),
      kind, severity: $("#ucf-sev").value, interval_sec: Number($("#ucf-int").value), enabled: $("#ucf-en").checked };
    if (kind === "event") body.min_confidence = Number($("#ucf-conf").value);
    else Object.assign(body, { scale_min: Number($("#ucf-min").value), scale_max: Number($("#ucf-max").value), unit: $("#ucf-unit").value.trim() || null,
      higher_is_better: $("#ucf-hib").value === "1", alert_threshold: thr === "" ? null : Number(thr) });
    try {
      await api(u ? `/api/use-cases/${u.id}` : "/api/use-cases", { method: u ? "PATCH" : "POST", body: JSON.stringify(body) });
      $("#modal").hidden = true;
      await loadLibrary();
      toast(u ? "Use case saved" : "Use case added", body.name, null, "info");
    } catch (ex) { $("#ucf-err").textContent = ex.message; }
  };
}

function openUseCaseTest(u) {
  const cams = state.cameras;
  $("#modal-body").innerHTML = `<h3 style="margin-top:0">Test “${esc(u.name)}”</h3>
    <p class="muted small" style="margin-top:-6px">Asks Qwen this use case on a camera's latest snapshot. Nothing is stored. Use it to tune the question.</p>
    <div class="q" style="margin-bottom:10px">${esc(u.question)}</div>
    <div class="row-between" style="justify-content:flex-start;gap:8px"><select id="uct-cam">${cams.map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join("")}</select>
      <button class="btn primary" id="uct-run">Run test</button></div>
    <div id="uct-out" style="margin-top:12px"></div>`;
  $("#modal").hidden = false;
  $("#uct-run").onclick = async () => {
    $("#uct-out").innerHTML = '<div class="thinking">Asking Qwen…</div>';
    try {
      const r = await api(`/api/use-cases/${u.id}/test?camera_id=${encodeURIComponent($("#uct-cam").value)}`, { method: "POST" });
      $("#uct-out").innerHTML = `<div class="detail"><div><img src="${esc(r.snapshot_url)}" alt=""></div><div>
        <dl><dt>Answer</dt><dd><b>${r.answered ? esc(ucValue(u.id, r.result)) : "Qwen did not answer this use case"}</b></dd>
        <dt>Reason</dt><dd>${esc(r.result?.reason || "—")}</dd>
        <dt>Would raise an event</dt><dd>${r.would_raise_event ? '<span class="chip risk-high">yes</span>' : "no"}</dd></dl>
        <details style="margin-top:8px"><summary class="muted small">Raw model response</summary><pre>${esc(r.raw_response)}</pre></details></div></div>`;
    } catch (ex) { $("#uct-out").innerHTML = `<div class="form-error">${esc(ex.message)}</div>`; }
  };
}

/* ================================================================ dashboard */
Chart.defaults.color = "#8b98a7";
Chart.defaults.borderColor = "#2a3542";
Chart.defaults.font.family = getComputedStyle(document.documentElement).fontFamily;
const C = { blue: "#3fa7ff", red: "#ef5350", amber: "#f0a030", green: "#2fbf71", purple: "#a78bfa", gray: "#7a8592" };

function dashParams() {
  const p = new URLSearchParams({ range: $("#d-range").value });
  if ($("#d-camera").value) p.set("camera_id", $("#d-camera").value);
  if ($("#d-risk").value) p.set("risk_level", $("#d-risk").value);
  if ($("#d-anomaly").checked) p.set("anomaly_only", "true");
  return p;
}
["#d-range", "#d-camera", "#d-risk", "#d-anomaly"].forEach((s) => $(s).addEventListener("change", loadDashboard));
$("#d-export").addEventListener("click", () => { window.location = `/api/events/export.csv?${dashParams()}`; });

function kpiCard({ label, value, sub, cls = "", onClick }) {
  return `<div class="kpi ${cls} ${onClick ? "click" : ""}" ${onClick ? `onclick="${onClick}"` : ""}>
    <div class="label">${esc(label)}</div><div class="value">${value}</div><div class="sub">${sub || "&nbsp;"}</div></div>`;
}
window.gotoEvents = (mode, risk) => { setEventsMode(mode); $("#e-risk").value = risk || ""; $("#e-camera").value = $("#d-camera").value; showTab("events"); };
window.gotoCameras = () => showTab("cameras");

function chart(id, config) {
  const existing = state.charts[id];
  if (existing && existing.config.type === config.type) {
    existing.data.labels = config.data.labels;
    config.data.datasets.forEach((ds, i) => {
      if (existing.data.datasets[i]) Object.assign(existing.data.datasets[i], ds);
      else existing.data.datasets.push(ds);
    });
    existing.update("none");
    return;
  }
  if (existing) existing.destroy();
  config.options = Object.assign({ responsive: true, maintainAspectRatio: false, animation: { duration: 300 },
    plugins: { legend: { labels: { boxWidth: 12 } } } }, config.options || {});
  state.charts[id] = new Chart($(id), config);
}

function timeLabel(ms, range) {
  const d = new Date(ms);
  if (range === "7d" || range === "30d") return d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + (range === "7d" ? " " + d.getHours().toString().padStart(2, "0") + ":00" : "");
  return d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

async function loadDashboard() {
  let k;
  try { k = await api(`/api/kpis?${dashParams()}`); } catch (e) {
    $("#kpis").innerHTML = `<div class="card">${esc(e.message)}</div>`;
    return;
  }
  const t = k.totals || {}, cams = k.cameras || {};
  $("#kpis").innerHTML = [
    kpiCard({ label: "Snapshots analysed", value: fmtNum(t.snapshots), sub: `${fmtNum(t.failed)} failed · va-metadata`, onClick: "gotoEvents('all')" }),
    kpiCard({ label: "Events raised", value: fmtNum(t.events), sub: `${fmtNum(t.event_rate, 1)}% of snapshots · va-events`, cls: t.events ? "warn" : "", onClick: "gotoEvents('events')" }),
    kpiCard({ label: "High-severity events", value: fmtNum(t.high_risk), sub: "use cases with severity high", cls: t.high_risk ? "bad" : "" }),
    kpiCard({ label: "New alerts", value: fmtNum(t.open_alerts), sub: `${fmtNum(t.acknowledged)} true · ${fmtNum(t.false_alarms)} false · ${fmtNum(t.ignored)} ignored`, cls: t.open_alerts ? "bad" : "good", onClick: "goLiveNew()" }),
    kpiCard({ label: "Operator response time", value: fmtDur(t.mtta_sec), sub: "average, detection to True / False / Ignore" }),
    kpiCard({ label: "Cameras online", value: `${fmtNum(cams.cameras_online)} / ${fmtNum(cams.cameras_total)}`, sub: `${fmtNum(cams.cameras_error)} with errors`, cls: cams.cameras_error ? "bad" : "good", onClick: "gotoCameras()" }),
    kpiCard({ label: "People per snapshot", value: fmtNum(t.avg_people, 1), sub: `peak ${fmtNum(t.peak_people)}` }),
    kpiCard({ label: "Vehicles per snapshot", value: fmtNum(t.avg_vehicles, 1), sub: `peak ${fmtNum(t.peak_vehicles)}` }),
    kpiCard({ label: "AI response time", value: t.avg_latency_ms != null ? `${fmtNum(t.avg_latency_ms / 1000, 1)}s` : "—", sub: "average per snapshot" }),
  ].join("");

  const tl = k.timeline || [];
  const labels = tl.map((b) => timeLabel(b.t, k.range));
  chart("#c-timeline", { type: "bar", data: { labels, datasets: [
    { type: "bar", label: "Snapshots", data: tl.map((b) => b.events), backgroundColor: C.blue + "99", borderRadius: 3, order: 2 },
    { type: "line", label: "Events", data: tl.map((b) => b.anomalies), borderColor: C.red, backgroundColor: C.red, tension: 0.3, pointRadius: 2, order: 1 },
  ] }, options: { scales: { y: { beginAtZero: true, ticks: { precision: 0 } } } } });

  chart("#c-occupancy", { type: "line", data: { labels, datasets: [
    { label: "Avg people", data: tl.map((b) => b.avg_people), borderColor: C.purple, backgroundColor: C.purple + "33", fill: true, tension: 0.3, pointRadius: 0 },
    { label: "Avg vehicles", data: tl.map((b) => b.avg_vehicles), borderColor: C.amber, backgroundColor: C.amber + "22", fill: true, tension: 0.3, pointRadius: 0 },
  ] }, options: { scales: { y: { beginAtZero: true } } } });

  const r = k.risk || {};
  chart("#c-risk", { type: "doughnut", data: { labels: ["Low", "Medium", "High"], datasets: [
    { data: [r.low || 0, r.medium || 0, r.high || 0], backgroundColor: [C.green, C.amber, C.red], borderWidth: 0 }] },
    options: { cutout: "62%", plugins: { legend: { position: "bottom" } },
      onClick: (_e, els) => { if (els.length) { showTab("ask"); askQuestion(`Show ${["low", "medium", "high"][els[0].index]} severity events ${({ "1h": "in the last hour", "6h": "in the last 24 hours", "24h": "in the last 24 hours", "7d": "in the last 7 days", "30d": "in the last 30 days" })[$("#d-range").value]}`); } } } });

  const bc = k.by_camera || [];
  chart("#c-camera", { type: "bar", data: { labels: bc.map((c) => c.camera_name), datasets: [
    { label: "No events", data: bc.map((c) => c.events - c.anomalies), backgroundColor: C.blue + "99", stack: "s", borderRadius: 3 },
    { label: "With events", data: bc.map((c) => c.anomalies), backgroundColor: C.red + "cc", stack: "s", borderRadius: 3 },
  ] }, options: { indexAxis: "y", scales: { x: { stacked: true, beginAtZero: true, ticks: { precision: 0 } }, y: { stacked: true } },
    onClick: (_e, els) => { if (els.length) { $("#e-camera").value = bc[els[0].index].camera_id; setEventsMode("all"); showTab("events"); } } } });

  const hbar = (id, items, color) => chart(id, { type: "bar", data: { labels: items.map((i) => i.key), datasets: [
    { label: "Count", data: items.map((i) => i.count), backgroundColor: color, borderRadius: 3 }] },
    options: { indexAxis: "y", plugins: { legend: { display: false } }, scales: { x: { beginAtZero: true, ticks: { precision: 0 } } } } });
  const et = k.event_types || [];
  Object.assign(TYPE_LABELS, k.use_case_names || {});
  chart("#c-anomalies", { type: "bar", data: { labels: et.map((x) => ucName(x.key)), datasets: [
    { label: "Events", data: et.map((x) => x.count), backgroundColor: et.map((x, i) => typeColor(x.key, i) + "cc"), borderRadius: 3 }] },
    options: { indexAxis: "y", plugins: { legend: { display: false } }, scales: { x: { beginAtZero: true, ticks: { precision: 0 } } },
      onClick: (_e, els) => {
        if (!els.length) return;
        const phrase = { "1h": "in the last hour", "6h": "in the last 24 hours", "24h": "in the last 24 hours", "7d": "in the last 7 days", "30d": "in the last 30 days" }[$("#d-range").value];
        showTab("ask");
        askQuestion(`Show ${ucName(et[els[0].index].key)} events ${phrase}`);
      } } });
  hbar("#c-tags", k.top_tags || [], C.purple + "cc");

  const open = state.alerts.slice(0, 8);
  $("#d-alerts").innerHTML = open.length ? open.map((a) => `<div class="mini" onclick="openEvent('${esc(a.id)}')">
      ${a.snapshot_url ? `<img src="${esc(a.snapshot_url)}" alt="">` : ""}
      <div><div class="t"><b>${esc(a.camera_name)}</b> · <span class="muted">${ago(a.timestamp)}</span></div>
      <div class="t muted">${esc(a.summary || (a.anomalies || []).join(", "))}</div></div></div>`).join("")
    : '<div class="empty">No new alerts</div>';
  $("#d-updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;
  loadUcKpis();
}

/* ---------- use case KPI cards (va-metadata) */
async function loadUcKpis() {
  let d;
  const p = new URLSearchParams({ range: $("#d-range").value });
  if ($("#d-camera").value) p.set("camera_id", $("#d-camera").value);
  try { d = await api(`/api/kpi-scores?${p}`); } catch (e) { $("#uckpis").innerHTML = `<div class="card">${esc(e.message)}</div>`; return; }
  const kpis = d.kpis || [];
  $("#uckpi-head").hidden = !kpis.length;
  if (!kpis.length) { $("#uckpis").innerHTML = ""; return; }
  const fmtV = (k, v) => (v == null ? "—" : `${Number(v).toLocaleString(undefined, { maximumFractionDigits: k.scale_max - k.scale_min <= 10 ? 1 : 0 })}`);
  const worse = (k, v) => k.alert_threshold != null && v != null && (k.higher_is_better ? v < k.alert_threshold : v > k.alert_threshold);
  $("#uckpis").innerHTML = kpis.map((k, i) => {
    const latest = k.latest?.score;
    const unit = k.unit ? ` ${k.unit}` : `/${k.scale_max}`;
    const cls = latest == null ? "" : worse(k, latest) ? "bad" : k.alert_threshold != null ? "ok" : "";
    const cams = (k.cameras || []).slice(0, 5).map((c) => {
      const pct = Math.max(2, Math.min(100, ((c.avg - k.scale_min) / (k.scale_max - k.scale_min)) * 100));
      const color = worse(k, c.avg) ? C.red : k.alert_threshold != null ? C.green : C.blue;
      return `<div class="cam-row"><span>${esc(c.camera_name)}</span><div class="bar"><span style="width:${pct}%;background:${color}"></span></div><b>${fmtV(k, c.avg)}</b></div>`;
    }).join("");
    return `<div class="ukpi ${cls}">
      <div class="top"><span class="name">${esc(k.name)}</span><span class="muted small">every ${esc(everyText(k.interval_sec))}</span></div>
      <div class="val">${fmtV(k, latest)}<small>${esc(unit)} latest</small></div>
      <div class="meta">avg ${fmtV(k, k.avg)} · ${k.higher_is_better ? "lowest" : "highest"} ${fmtV(k, k.higher_is_better ? k.min : k.max)} · ${fmtNum(k.count)} readings${k.alert_threshold != null ? ` · <b style="color:${k.breaches ? "#ff8a80" : "inherit"}">${fmtNum(k.breaches)} breaches</b> (threshold ${k.alert_threshold})` : ""}</div>
      <div class="spark"><canvas id="uk-${i}"></canvas></div>
      <div class="cams">${cams || '<div class="muted small">No readings in this period.</div>'}</div>
      ${k.latest?.reason ? `<div class="reason">“${esc(k.latest.reason)}” <span class="muted">— ${esc(k.latest.camera_name || "")}, ${ago(k.latest.timestamp)}</span></div>` : ""}
    </div>`;
  }).join("");
  kpis.forEach((k, i) => {
    const tl = k.timeline || [];
    const ds = [{ type: "line", label: "Average", data: tl.map((b) => b.avg), borderColor: C.blue, backgroundColor: C.blue + "22", fill: true, tension: 0.35, pointRadius: 0, spanGaps: true }];
    if (k.alert_threshold != null) ds.push({ type: "line", label: "Threshold", data: tl.map(() => k.alert_threshold), borderColor: C.red, borderDash: [4, 4], pointRadius: 0, borderWidth: 1.2, fill: false });
    if (state.charts[`#uk-${i}`]) { state.charts[`#uk-${i}`].destroy(); delete state.charts[`#uk-${i}`]; }
    state.charts[`#uk-${i}`] = new Chart($(`#uk-${i}`), { type: "line", data: { labels: tl.map((b) => timeLabel(b.t, d.range)), datasets: ds },
      options: { responsive: true, maintainAspectRatio: false, animation: false, plugins: { legend: { display: false } },
        scales: { x: { display: false }, y: (k.unit && k.alert_threshold == null) || k.scale_max - k.scale_min > 100
          ? { beginAtZero: true, ticks: { maxTicksLimit: 3 } } : { min: k.scale_min, max: k.scale_max, ticks: { maxTicksLimit: 3 } } } } });
  });
}


/* ================================================================ Ask AI */
const TYPE_LABELS = {};  // use case id -> name (filled from the library)
const PALETTE = ["#ef5350", "#f0a030", "#3fa7ff", "#a78bfa", "#2fbf71", "#ff7a45", "#26c6da", "#e36bb0", "#9ccc65", "#b0a48a"];
const typeColor = (id, i = 0) => PALETTE[(Object.keys(lib.byId).indexOf(id) + 1 || i) % PALETTE.length];
const PERIOD_PHRASE = { today: "today", yesterday: "yesterday", last_hour: "in the last hour", last_24h: "in the last 24 hours",
  this_week: "this week", last_week: "last week", last_7_days: "in the last 7 days", this_month: "this month",
  last_month: "last month", last_30_days: "in the last 30 days", all: "of all time" };
state.ask = { lastPlan: null, n: 0, busy: false };

function renderSuggestions() {
  const used = new Set(state.cameras.flatMap((c) => c.use_case_ids || []));
  const kpi = lib.useCases.find((u) => u.kind === "kpi" && used.has(u.id));
  const ev = lib.useCases.find((u) => u.kind === "event" && used.has(u.id));
  const qs = ["Show me all the events today", "Events report last week", "High severity events yesterday", "People count by hour today"];
  if (kpi) qs.splice(1, 0, `How was ${kpi.name.toLowerCase()} this week?`, `${kpi.name} by camera today`);
  if (ev) qs.push(`Show ${ev.name.toLowerCase()} events in the last 7 days`);
  if (state.cameras[0]) qs.push(`New events at ${state.cameras[0].name}`);
  qs.push("Person with a backpack near the entrance");
  $("#ask-suggest").innerHTML = qs.map((q) => `<button type="button">${esc(q)}</button>`).join("");
}
$("#ask-suggest").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) askQuestion(b.textContent); });
$("#ask-form").addEventListener("submit", (e) => { e.preventDefault(); const q = $("#ask-q").value.trim(); if (q) askQuestion(q); });
$("#ask-clear").addEventListener("click", () => {
  state.ask.lastPlan = null;
  Object.keys(state.charts).filter((k) => k.startsWith("#ask-")).forEach((k) => { state.charts[k].destroy(); delete state.charts[k]; });
  $$("#ask-thread > :not(#ask-welcome)").forEach((el) => el.remove());
  $("#ask-welcome").hidden = false;
  $("#ask-q").focus();
});

async function askQuestion(q) {
  if (state.ask.busy) return;
  state.ask.busy = true;
  $("#ask-send").disabled = true;
  $("#ask-welcome").hidden = true;
  $("#ask-q").value = "";
  const th = $("#ask-thread");
  th.insertAdjacentHTML("beforeend", `<div class="q-bubble">${esc(q)}</div>`);
  const card = document.createElement("div");
  card.className = "a-card";
  card.innerHTML = '<div class="thinking">Thinking…</div>';
  th.appendChild(card);
  card.scrollIntoView({ behavior: "smooth", block: "end" });
  try {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const r = await api("/api/assistant", { method: "POST", body: JSON.stringify({ question: q, tz, previous_plan: state.ask.lastPlan }) });
    state.ask.lastPlan = r.plan;
    renderAnswer(card, r);
  } catch (e) {
    card.innerHTML = `<div class="answer">Sorry, I couldn't answer that: ${esc(e.message)}</div>`;
  }
  state.ask.busy = false;
  $("#ask-send").disabled = false;
  $("#ask-q").focus();
  card.previousElementSibling.scrollIntoView({ behavior: "smooth", block: "start" });
}

function askEventCard(ev) {
  const isEvent = !!ev.use_case_id;
  return `<div class="a-ev ${esc(isEvent ? ev.risk_level : "")}" onclick="${isEvent ? "openEvent" : "openSnapshot"}('${esc(ev.id)}')">
    ${ev.snapshot_url ? `<img loading="lazy" src="${esc(ev.snapshot_url)}" alt="">` : ""}
    <div class="b"><b>${esc(isEvent ? ev.use_case_name : ev.camera_name)}</b>
      ${isEvent ? `<span class="chip st-${esc(ev.status)}">${STATUS_LABEL[ev.status] || ""}</span>` : ""}
      <div class="t">${esc(isEvent ? ev.camera_name + " · " : "")}${esc(fmtTime(ev.timestamp))}</div>
      <div>${esc(isEvent ? ev.reason || "" : ev.summary || "")}</div></div></div>`;
}

function groupName(groupBy, key) {
  if (groupBy === "event_type") return TYPE_LABELS[key] || key;
  if (groupBy === "risk_level" || groupBy === "status") return String(key).replace("_", " ");
  return key;
}

function renderAnswer(card, r) {
  const id = ++state.ask.n;
  const t = r.totals || {};
  let h = `<div class="answer">${esc(r.answer)}</div>`;
  if (r.insight) h += `<div class="insight">✦ ${esc(r.insight)}</div>`;
  h += `<div class="meta">${(r.chips || []).map((c) => `<span class="chip">${esc(c)}</span>`).join("")}
    <span class="via" title="${esc(JSON.stringify(r.plan))}">${r.source === "llm" ? "Understood by Qwen" : "Understood by keyword rules (AI server unreachable)"}</span></div>`;
  if (r.kind === "report" && t.events && (r.minis || []).length) {
    const mini = (v, l) => (l ? `<div class="kpi-mini"><b>${esc(v ?? "—")}</b><span>${esc(l)}</span></div>` : "");
    h += `<div class="kpi-row">${r.minis.map(([v, l]) => mini(v, l)).join("")}</div>`;
  }
  if (r.charts && r.charts.length && t.events) {
    h += `<div class="a-charts">${r.charts.map((c, i) => `<div class="a-chart"><h4>${esc(c.title)}</h4>
      <div class="box"><canvas id="ask-${id}-${i}"></canvas></div></div>`).join("")}</div>`;
  }
  if (r.kind === "report" && r.table_group_by && (r.groups || []).length) {
    const g = r.groups.slice(0, 12);
    h += `<details><summary class="muted small">Table (${g.length} rows)</summary><table class="a-table"><tr><th>${esc(r.table_group_by.replace("_", " "))}</th>
      <th>Events</th><th>Avg people</th><th>Peak people</th><th>Avg vehicles</th></tr>
      ${g.map((x) => `<tr><td>${esc(groupName(r.table_group_by, x.key))}</td><td>${fmtNum(x.count)}</td><td>${fmtNum(x.avg_people, 1)}</td>
        <td>${fmtNum(x.peak_people)}</td><td>${fmtNum(x.avg_vehicles, 1)}</td></tr>`).join("")}</table></details>`;
  }
  if ((r.events || []).length) {
    h += `<div>${r.kind === "report" ? `<div class="a-sub" style="margin-bottom:6px">${esc(r.events_title || "Latest events in this period")}</div>` : ""}
      <div class="a-grid">${r.events.map(askEventCard).join("")}</div></div>`;
  }
  card.innerHTML = h;
  (t.events ? r.charts || [] : []).forEach((c, i) => drawAskChart(`#ask-${id}-${i}`, c, r));
}

function drawAskChart(sel, c, r) {
  const palette = [C.blue, C.amber, C.red, C.purple, C.green, "#26c6da", C.gray];
  const typeColors = c.group_by === "event_type" ? (c.keys || []).map((k, j) => typeColor(k, j) + "cc") : null;
  const datasets = c.datasets.map((d, i) => (d.line
    ? { type: "line", label: d.label, data: d.data, borderColor: C.red, borderDash: [5, 4], pointRadius: 0, borderWidth: 1.5, fill: false, order: 0 }
    : { label: d.label, data: d.data, borderRadius: 3, stack: c.stacked ? "s" : undefined, order: 1,
        backgroundColor: i === 0 && typeColors ? typeColors : (d.color || palette[i % palette.length]) + "cc" }));
  const valueAxis = { beginAtZero: true, stacked: !!c.stacked, ticks: { precision: 0 }, ...(c.max != null ? { max: c.max } : {}) };
  const catAxis = { stacked: !!c.stacked, ticks: { autoSkip: true, maxRotation: 0 } };
  chart(sel, { type: "bar", data: { labels: c.labels.map((l) => groupName(c.group_by, l)), datasets },
    options: { indexAxis: c.horizontal ? "y" : "x",
      plugins: { legend: { display: datasets.length > 1, position: "bottom", labels: { boxWidth: 10 } } },
      scales: c.horizontal ? { x: valueAxis, y: catAxis } : { x: catAxis, y: valueAxis },
      onClick: (_e, els) => {
        if (!els.length || !c.keys) return;
        const label = groupName(c.group_by, c.keys[els[0].index]);
        const when = PERIOD_PHRASE[r.plan.period] || "";
        const q = c.group_by === "camera" ? `Show events at ${label} ${when}`
          : c.group_by === "event_type" ? `Show ${label} events ${when}`
          : c.group_by === "risk_level" ? `Show ${label} severity events ${when}` : `Show events tagged ${label} ${when}`;
        askQuestion(q.trim());
      } } });
}
window.askQuestion = askQuestion;


/* ================================================================ LIVE · events panel + satellite map */
const TIME_OPTS = [["30m", "30 Mins"], ["1h", "1 Hour"], ["6h", "6 Hours"], ["24h", "24 Hours"], ["7d", "7 Days"], ["30d", "30 Days"]];
const RISK_BARS = { low: 1, medium: 2, high: 3 };
const ICON2 = {
  person: '<svg viewBox="0 0 24 24"><circle cx="12" cy="7.5" r="3.5"/><path d="M5 20a7 7 0 0 1 14 0"/></svg>',
  car: '<svg viewBox="0 0 24 24"><path d="M4 16v-4l2-5h12l2 5v4z"/><circle cx="7.5" cy="16.5" r="1.8"/><circle cx="16.5" cy="16.5" r="1.8"/></svg>',
  alarm: '<svg viewBox="0 0 24 24"><path d="M7 18v-5a5 5 0 0 1 10 0v5"/><path d="M5 18h14M12 4v2M5.5 7.5l1.4 1.4M18.5 7.5l-1.4 1.4"/></svg>',
};
const live = {
  map: null, base: {}, onSat: true, markers: {}, statuses: new Set(["open"]), cams: new Set(), types: new Set(),
  groups: new Set(), groupList: [], range: "30m", adv: { risk: "", minPeople: "", text: "", normal: false },
  events: [], counts: {}, selected: new Set(), focus: null, fitted: false, busy: false,
};

function initLiveMap(cfg) {
  const m = (cfg && cfg.map) || { tile_url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png", attribution: "&copy; OpenStreetMap contributors", center: [25.2048, 55.2708], zoom: 11 };
  live.map = L.map("live-map", { zoomControl: false, worldCopyJump: true }).setView(m.center, m.zoom);
  live.map.on("popupclose", (e) => stopStreams(e.popup.getElement()));
  live.base.street = L.tileLayer(m.tile_url, { maxZoom: 19, attribution: m.attribution });
  if (m.satellite_url) live.base.sat = L.tileLayer(m.satellite_url, { maxZoom: 19, attribution: m.satellite_attribution });
  live.onSat = !!live.base.sat;
  (live.base.sat || live.base.street).addTo(live.map);
}
$("#lm-layers").addEventListener("click", () => {
  if (!live.base.sat) return;
  live.map.removeLayer(live.onSat ? live.base.sat : live.base.street);
  live.onSat = !live.onSat;
  (live.onSat ? live.base.sat : live.base.street).addTo(live.map);
  $("#lm-layers").title = live.onSat ? "Switch to street map" : "Switch to satellite";
});
$("#lm-in").addEventListener("click", () => live.map.zoomIn());
$("#lm-out").addEventListener("click", () => live.map.zoomOut());
$("#lm-fit").addEventListener("click", () => fitLiveCameras(true));
function fitLiveCameras(force) {
  if (!live.map || !state.cameras.length || (live.fitted && !force)) return;
  live.fitted = true;
  live.map.fitBounds(L.latLngBounds(state.cameras.map((c) => [c.lat, c.lng])).pad(0.4), { maxZoom: 16 });
}

/* ---------- filters */
function liveParams(withStatus = true) {
  const p = new URLSearchParams({ range: live.range, include_failed: "false" });
  if (live.cams.size) p.set("camera_id", [...live.cams].join(","));
  if (live.types.size) p.set("event_type", [...live.types].join(","));
  if (live.groups.size) p.set("group", [...live.groups].join(","));
  if (live.adv.risk) p.set("risk_level", live.adv.risk);
  if (live.adv.minPeople) p.set("min_people", live.adv.minPeople);
  if (live.adv.text) p.set("q", live.adv.text);
  if (withStatus) {
    p.set("status", live.statuses.size ? [...live.statuses].join(",") : "alerts");
  }
  return p;
}

function closeDropdowns(except) { $$(".dd.open").forEach((d) => { if (d !== except) d.classList.remove("open"); }); }
document.addEventListener("click", (e) => { if (!e.target.closest(".dd")) closeDropdowns(); });
$$(".dd > .dd-btn").forEach((btn) => btn.addEventListener("click", (e) => {
  const dd = btn.parentElement;
  closeDropdowns(dd);
  if (!dd.classList.contains("open")) buildMenu(dd.id);
  dd.classList.toggle("open");
  e.stopPropagation();
}));

function multiMenu(options, set) {
  return options.map(([v, label]) => `<label><input type="checkbox" value="${esc(v)}" ${set.has(v) ? "checked" : ""}> ${esc(label)}</label>`).join("")
    + '<div class="dd-actions"><button type="button" data-act="all">Select all</button><button type="button" data-act="clear">Clear</button></div>';
}
const MULTI = {
  "dd-cameras": () => [state.cameras.map((c) => [c.id, c.name]), live.cams],
  "dd-titles": () => {
    const used = new Set(state.cameras.flatMap((c) => c.use_case_ids || []));
    const list = lib.useCases.filter((u) => used.has(u.id) || live.types.has(u.id));
    return [(list.length ? list : lib.useCases).map((u) => [u.id, `${u.name}${u.kind === "kpi" ? " (rating)" : ""}`]), live.types];
  },
  "dd-groups": () => [live.groupList.map((g) => [g, g]), live.groups],
};
function buildMenu(id) {
  const menu = $(`#${id} .dd-menu`);
  if (MULTI[id]) {
    const [opts, set] = MULTI[id]();
    menu.innerHTML = opts.length ? multiMenu(opts, set) : '<div class="muted small" style="padding:8px">Nothing to choose yet</div>';
  } else if (id === "dd-time") {
    menu.innerHTML = TIME_OPTS.map(([v, l]) => `<button type="button" class="opt ${v === live.range ? "sel" : ""}" data-v="${v}">${l}</button>`).join("");
  } else if (id === "dd-adv") {
    const a = live.adv;
    menu.innerHTML = `<div class="adv">
      <label>Risk level<select id="adv-risk"><option value="">Any</option>${["high", "medium", "low"].map((r) => `<option value="${r}" ${a.risk === r ? "selected" : ""}>${r[0].toUpperCase() + r.slice(1)}</option>`).join("")}</select></label>
      <label>At least this many people<input id="adv-people" type="number" min="0" value="${esc(a.minPeople)}"></label>
      <label>Description contains<input id="adv-text" placeholder="e.g. red car, backpack" value="${esc(a.text)}"></label>
      <div class="row-between"><button type="button" class="btn small ghost" id="adv-reset">Reset</button><button type="button" class="btn small primary" id="adv-apply">Apply</button></div></div>`;
  }
}
$$(".dd-menu").forEach((menu) => menu.addEventListener("click", (e) => e.stopPropagation()));
$$(".dd-menu").forEach((menu) => menu.addEventListener("change", (e) => {
  const id = menu.parentElement.id;
  if (!MULTI[id] || e.target.type !== "checkbox") return;
  const set = MULTI[id]()[1];
  e.target.checked ? set.add(e.target.value) : set.delete(e.target.value);
  liveFiltersChanged();
}));
$$(".dd-menu").forEach((menu) => menu.addEventListener("click", (e) => {
  const id = menu.parentElement.id;
  const act = e.target.closest("[data-act]");
  if (act && MULTI[id]) {
    const [opts, set] = MULTI[id]();
    set.clear();
    if (act.dataset.act === "all") opts.forEach(([v]) => set.add(v));
    buildMenu(id);
    liveFiltersChanged();
  }
  const opt = e.target.closest(".opt[data-v]");
  if (opt && id === "dd-time") { live.range = opt.dataset.v; closeDropdowns(); liveFiltersChanged(); }
  if (id === "dd-adv" && e.target.id === "adv-apply") {
    live.adv = { risk: $("#adv-risk").value, minPeople: $("#adv-people").value, text: $("#adv-text").value.trim(), normal: false };
    closeDropdowns(); liveFiltersChanged();
  }
  if (id === "dd-adv" && e.target.id === "adv-reset") {
    live.adv = { risk: "", minPeople: "", text: "", normal: false };
    buildMenu(id); liveFiltersChanged();
  }
}));

function updateFilterLabels() {
  [["dd-cameras", live.cams], ["dd-titles", live.types], ["dd-groups", live.groups]].forEach(([id, set]) => {
    const dd = $(`#${id}`);
    dd.querySelector("b").textContent = set.size ? `${dd.dataset.label} (${set.size})` : dd.dataset.label;
    dd.classList.toggle("on", set.size > 0);
  });
  $("#dd-time b").textContent = TIME_OPTS.find(([v]) => v === live.range)[1];
  const advOn = Object.values(live.adv).some(Boolean);
  $("#dd-adv").classList.toggle("on", advOn);
  $("#dd-adv b").textContent = advOn ? "Advanced Filters •" : "Advanced Filters";
}
function liveFiltersChanged() {
  live.selected.clear();
  updateFilterLabels();
  loadLive();
}

$$("#lv-status button").forEach((b) => b.addEventListener("click", () => {
  const st = b.dataset.st;
  live.statuses.has(st) ? live.statuses.delete(st) : live.statuses.add(st);
  b.classList.toggle("active", live.statuses.has(st));
  liveFiltersChanged();
}));
function setLiveStatuses(list) {
  live.statuses = new Set(list);
  $$("#lv-status button").forEach((b) => b.classList.toggle("active", live.statuses.has(b.dataset.st)));
}
function goLiveNew() { setLiveStatuses(["open"]); live.selected.clear(); updateFilterLabels(); showTab("live"); }
function liveShowCamera(id) { live.cams = new Set([id]); setLiveStatuses([]); updateFilterLabels(); showTab("live"); }
window.goLiveNew = goLiveNew;
window.liveShowCamera = liveShowCamera;

/* ---------- data + rendering */
async function loadLive() {
  if (!live.map || live.busy) return;
  live.busy = true;
  try {
    const p = liveParams();
    p.set("limit", "200");
    const [evs, counts] = await Promise.all([api(`/api/events?${p}`), api(`/api/events/status-counts?${liveParams(false)}`)]);
    live.events = evs;
    live.counts = counts;
    const ids = new Set(evs.map((e) => e.id));
    live.selected.forEach((id) => { if (!ids.has(id)) live.selected.delete(id); });
    renderLiveStatus();
    renderLiveList();
    renderLiveMarkers();
  } catch (e) {
    $("#lv-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
  live.busy = false;
}

function renderLiveStatus() {
  $$("#lv-status button").forEach((b) => {
    const n = live.counts[b.dataset.st] || 0;
    b.querySelector("span").textContent = b.dataset.st === "open" || n ? `(${n})` : "";
  });
  const n = live.events.length;
  $("#lv-count").textContent = `${n >= 200 ? "200+" : n} Event${n === 1 ? "" : "s"}`;
}

function evTitle(ev) {
  if (ev.use_case_name) return ev.use_case_name;
  const t = (ev.event_types || []).filter((x) => x !== "normal").map((x) => TYPE_LABELS[x] || x);
  return t.length ? t.join(", ") : ev.scene_type ? ev.scene_type.replace(/^./, (c) => c.toUpperCase()) : "Normal activity";
}
function evTime(ts) {
  const d = new Date(ts);
  const time = d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  return d.toDateString() === new Date().toDateString() ? time : `${d.toLocaleDateString(undefined, { day: "numeric", month: "short" })} ${time}`;
}

function renderLiveList() {
  const list = $("#lv-list");
  const top = list.scrollTop;
  if (!live.events.length) {
    list.innerHTML = `<div class="empty">No events in the last ${esc(TIME_OPTS.find(([v]) => v === live.range)[1].toLowerCase())} for these filters.</div>`;
  } else {
    list.innerHTML = live.events.map((ev) => {
      const st = ev.status && ev.status !== "none" ? `<span class="st-badge ${esc(ev.status)}">${STATUS_LABEL[ev.status]}</span>` : "";
      return `<div class="lv-ev ${live.focus === ev.id ? "selected" : ""}" data-id="${esc(ev.id)}">
        <div class="thumb">${ev.snapshot_url ? `<img loading="lazy" src="${esc(ev.snapshot_url)}" alt="">` : ""}
          <input type="checkbox" class="cb" ${live.selected.has(ev.id) ? "checked" : ""} title="Select"></div>
        <div class="info">
          <div class="time">${esc(evTime(ev.timestamp))}</div>
          <div class="title" title="${esc(ev.reason || ev.summary || "")}">${esc(evTitle(ev))}</div>
          <div class="line">${ICON.cam}${esc(ev.camera_name)}</div>
          <div class="line">${ev.use_case_kind === "kpi" ? `<b style="color:#ffc6a3">${esc(ucValue(ev.use_case_id, { kind: "kpi", score: ev.score }))}</b> &nbsp;` : ev.confidence != null ? `<b>${Math.round(ev.confidence * 100)}%</b> &nbsp;` : ""}${ICON2.person}${fmtNum(ev.people_count)} &nbsp; ${ICON2.car}${fmtNum(ev.vehicle_count)}</div>
          <div class="line">${ICON2.alarm}<div class="bars r${RISK_BARS[ev.risk_level] || 1}" title="${esc(ev.risk_level)} risk"><span></span><span></span><span></span></div></div>
        </div>${st}</div>`;
    }).join("");
  }
  list.scrollTop = top;
  updateBulk();
}

function updateBulk() {
  const n = live.selected.size;
  $("#lv-list").classList.toggle("selecting", n > 0);
  $("#lv-bulk").hidden = n === 0;
  $("#lv-selcount").textContent = `${n} selected`;
}
$("#lv-list").addEventListener("click", (e) => {
  const card = e.target.closest(".lv-ev");
  if (!card) return;
  const id = card.dataset.id;
  if (e.target.classList.contains("cb")) {
    e.target.checked ? live.selected.add(id) : live.selected.delete(id);
    updateBulk();
    return;
  }
  focusLiveEvent(id);
});
$("#lv-list").addEventListener("dblclick", (e) => { const card = e.target.closest(".lv-ev"); if (card) openEvent(card.dataset.id); });
$("#lv-all").addEventListener("click", () => { live.events.forEach((ev) => live.selected.add(ev.id)); renderLiveList(); });
$("#lv-none").addEventListener("click", () => { live.selected.clear(); renderLiveList(); });
$$("#lv-bulk button[data-bulk]").forEach((b) => b.addEventListener("click", async () => {
  const ids = [...live.selected];
  try {
    const r = await api("/api/events/bulk-ack", { method: "POST", body: JSON.stringify({ ids, status: b.dataset.bulk }) });
    toast(`${r.updated} event${r.updated === 1 ? "" : "s"} marked ${STATUS_LABEL[b.dataset.bulk]}`, "", null, "info");
    live.selected.clear();
    loadLive();
    loadAlerts();
  } catch (e) { toast("Could not update events", e.message, null, "info"); }
}));

function focusLiveEvent(id) {
  const ev = live.events.find((e) => e.id === id);
  if (!ev) return;
  live.focus = id;
  $$("#lv-list .lv-ev").forEach((c) => c.classList.toggle("selected", c.dataset.id === id));
  const ll = ev.location ? [ev.location.lat, ev.location.lon] : null;
  if (!ll) return openEvent(id);
  live.map.flyTo(ll, Math.max(live.map.getZoom(), 17), { duration: 0.8 });
  const html = `<div class="popup"><b>${esc(evTitle(ev))}</b> <span class="muted small">${esc(evTime(ev.timestamp))} · ${esc(ev.camera_name)}</span>
    ${ev.snapshot_url ? `<img src="${esc(ev.snapshot_url)}" alt="">` : ""}
    <div class="sum">${esc(ev.reason || ev.summary || "")}</div>
    <div class="chips" style="margin-top:6px">${riskChip(ev)}${countChips(ev)}${STATUS_LABEL[ev.status] ? `<span class="chip st-${esc(ev.status)}">${STATUS_LABEL[ev.status]}</span>` : ""}</div>
    <div class="acts">${ev.status === "open" ? statusButtons(ev.id, false) : ""}<button class="btn small ghost" onclick="openEvent('${esc(ev.id)}')">Details</button><button class="btn small ghost" onclick="openLive('${esc(ev.camera_id)}')">▶ Live</button></div></div>`;
  L.popup({ maxWidth: 340, offset: [0, -10], autoPanPadding: [40, 40] }).setLatLng(ll).setContent(html).openOn(live.map);
}

function livePin(cam, count, alert, focus) {
  const color = STATE_COLORS[cam.status?.state] || STATE_COLORS.stopped;
  return L.divIcon({ className: "", iconSize: [24, 24], iconAnchor: [12, 12],
    html: `<div class="cam-pin ${alert ? "alert" : ""} ${focus ? "focus" : ""}" style="background:${color}" title="${esc(cam.name)}">${count ? `<span class="cnt">${count > 99 ? "99+" : count}</span>` : ""}</div>` });
}
function renderLiveMarkers() {
  if (!live.map) return;
  const per = {};
  live.events.forEach((e) => { per[e.camera_id] = per[e.camera_id] || { n: 0, open: 0 }; per[e.camera_id].n++; if (e.status === "open") per[e.camera_id].open++; });
  const focusCam = live.events.find((e) => e.id === live.focus)?.camera_id;
  const ids = new Set(state.cameras.map((c) => c.id));
  Object.keys(live.markers).forEach((id) => { if (!ids.has(id)) { live.markers[id].remove(); delete live.markers[id]; } });
  state.cameras.forEach((cam) => {
    const info = per[cam.id] || { n: 0, open: 0 };
    let m = live.markers[cam.id];
    if (!m) {
      m = L.marker([cam.lat, cam.lng]).addTo(live.map);
      m.on("click", () => {
        const latest = live.events.find((e) => e.camera_id === cam.id);
        if (latest) focusLiveEvent(latest.id);
        else L.popup({ offset: [0, -10], minWidth: 320, maxWidth: 340 }).setLatLng(m.getLatLng()).setContent(`<div class="popup"><div class="ptitle"><b>${esc(cam.name)}</b></div>
          ${liveImg(cam.id)}<div class="sum muted">No events for these filters.</div>
          <div class="acts"><button class="btn small" onclick="openLive('${esc(cam.id)}')">⛶ Bigger</button><button class="btn small" onclick="liveShowCamera('${esc(cam.id)}')">Show all snapshots</button></div></div>`).openOn(live.map);
      });
      live.markers[cam.id] = m;
    } else {
      const p = m.getLatLng();
      if (p.lat !== cam.lat || p.lng !== cam.lng) m.setLatLng([cam.lat, cam.lng]);
    }
    const sig = `${cam.status?.state}|${info.n}|${info.open > 0}|${focusCam === cam.id}`;
    if (m._sig !== sig) { m._sig = sig; m.setIcon(livePin(cam, info.n, info.open > 0, focusCam === cam.id)); }
    labelMarker(m, cam);
  });
  fitLiveCameras(false);
}

async function loadGroups() {
  live.groupList = await api("/api/camera-groups").catch(() => []);
  $("#group-list").innerHTML = live.groupList.filter((g) => g !== "Ungrouped").map((g) => `<option value="${esc(g)}">`).join("");
}

/* ================================================================ boot + polling */
showTab("live");
updateFilterLabels();
api("/api/config").catch(() => null).then((cfg) => {
  initMap(cfg);
  initLiveMap(cfg);
  if (cfg) $(".brand span").title = "AI model: " + cfg.ai_model;
  renderMarkers();
  loadCameras().then(() => { renderSuggestions(); renderLiveMarkers(); loadLive(); });
});
onTypeChange();
loadVideos();
loadHealth();
loadGroups();
loadLibrary();
loadAlerts();
setInterval(loadLibrary, 30000);
setInterval(loadHealth, 10000);
setInterval(loadCameras, 4000);
setInterval(loadAlerts, 4000);
setInterval(() => { if (state.tab === "dashboard") loadDashboard(); }, 10000);
setInterval(() => { if (state.tab === "live") loadLive(); }, 4000);
setInterval(loadGroups, 30000);
setInterval(() => { if (state.tab === "events" && $("#e-live").checked) loadEvents(); }, 3000);
