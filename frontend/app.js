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
  tab: "dashboard", cameras: [], alerts: [], charts: {}, map: null, markers: {}, pickMarker: null,
  editing: null, seenAlerts: new Set(), alertsReady: false, sound: true, eventsMode: "all", fitted: false,
};
const STATE_COLORS = { running: "#2fbf71", error: "#ef5350", stopped: "#7a8592", starting: "#f0a030" };

/* ================================================================ tabs */
function showTab(tab) {
  state.tab = tab;
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".page").forEach((p) => p.classList.toggle("active", p.id === `page-${tab}`));
  if (tab === "cameras") setTimeout(() => state.map && state.map.invalidateSize(), 50);
  if (tab === "dashboard") loadDashboard();
  if (tab === "events") loadEvents();
}
$$("#tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));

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
  } catch (e) {
    ["#h-ai", "#h-queue", "#h-store"].forEach((id) => setPill(id, false, "App not reachable"));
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
    if (fresh.length > 3) toast(`${fresh.length} new alerts`, "Open the alerts list to review them.", () => { setEventsMode("open"); showTab("events"); });
    else fresh.forEach((a) => toast(`${a.risk_level === "high" ? "High risk" : "Alert"} · ${a.camera_name}`, a.summary || (a.anomalies || []).join(", "), () => openEvent(a.id)));
    if (state.sound) beep(fresh.some((a) => a.risk_level === "high"));
  }
  state.alertsReady = true;
  renderMarkers();
}
$("#alert-btn").addEventListener("click", () => { setEventsMode("open"); showTab("events"); });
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
async function loadCameras() {
  try {
    state.cameras = await api("/api/cameras");
  } catch (_) { return; }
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
      <div class="name"><span class="dot ${esc(st.state || "stopped")}"></span>${esc(c.name)}</div>
      <div class="meta">${TYPE_LABEL[c.source_type]} · every ${fmtNum(c.interval_sec)}s · ${esc(src)}<br>
        ${esc(st.state || "stopped")} · ${fmtNum(st.snapshots || 0)} snapshots · last ${ago(st.last_snapshot_at)}${st.resolution ? " · " + esc(st.resolution) : ""}</div>
      ${st.last_error ? `<div class="err">${esc(st.last_error)}</div>` : ""}
      <div class="actions">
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
    if (act === "start") await api(`/api/cameras/${id}/start`, { method: "POST" });
    if (act === "stop") await api(`/api/cameras/${id}/stop`, { method: "POST" });
    if (act === "events") { $("#e-camera").value = id; setEventsMode("all"); showTab("events"); }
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
  L.tileLayer(m.tile_url, { maxZoom: 19, attribution: m.attribution }).addTo(state.map);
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
      m.bindPopup("", { minWidth: 270 });
      m.on("popupopen", () => fillPopup(cam.id));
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
  let html = `<div class="popup"><b>${esc(cam.name)}</b> <span class="muted small">${esc(st.state || "stopped")} · last ${ago(st.last_snapshot_at)}</span>`;
  if (st.last_snapshot_url) html += `<img src="${esc(st.last_snapshot_url)}" alt="latest snapshot">`;
  m.setPopupContent(html + '<div class="sum muted">Loading latest analysis…</div></div>');
  try {
    const [ev] = await api(`/api/events?camera_id=${encodeURIComponent(camId)}&limit=1`);
    const sum = ev ? `<div class="sum">${esc(ev.summary || ev.error || "")}</div><div class="chips" style="margin-top:6px">${riskChip(ev)}${countChips(ev)}</div>
      <button class="btn small" style="margin-top:8px" onclick="openEvent('${esc(ev.id)}')">Details</button>` : '<div class="sum muted">No analysis yet.</div>';
    m.setPopupContent(html + sum + "</div>");
  } catch (_) {
    m.setPopupContent(html + "</div>");
  }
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

function editCamera(cam) {
  state.editing = cam.id;
  $("#form-title").textContent = `Edit · ${cam.name}`;
  $("#f-submit").textContent = "Save changes";
  $("#f-cancel").hidden = false;
  $("#f-new").hidden = false;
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
  $("#f-error").textContent = "";
  $("#f-upload-status").textContent = "";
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
    prompt: $("#f-prompt").value.trim() || null, enabled: $("#f-enabled").checked };
  $("#f-submit").disabled = true;
  try {
    if (state.editing) {
      await api(`/api/cameras/${state.editing}`, { method: "PATCH", body: JSON.stringify(body) });
      toast("Camera updated", body.name, null, "info");
    } else {
      await api("/api/cameras", { method: "POST", body: JSON.stringify(body) });
      toast("Camera added", `${body.name} · snapshot every ${interval}s`, null, "info");
    }
    resetForm();
    await loadCameras();
  } catch (ex) { err(ex.message); }
  $("#f-submit").disabled = false;
});

/* ================================================================ event cards + modal */
function riskChip(ev) {
  if (!ev.analysis_ok) return '<span class="chip risk-high">analysis failed</span>';
  return `<span class="chip risk-${esc(ev.risk_level)}">${esc(ev.risk_level)} risk</span>`;
}
function countChips(ev) {
  if (!ev.analysis_ok) return "";
  return `<span class="chip">👤 ${fmtNum(ev.people_count)}</span><span class="chip">🚗 ${fmtNum(ev.vehicle_count)}</span>` +
    (ev.scene_type ? `<span class="chip">${esc(ev.scene_type)}</span>` : "");
}
const STATUS_LABEL = { open: "open alert", acknowledged: "acknowledged", false_alarm: "false alarm" };

function eventCard(ev) {
  const cls = !ev.analysis_ok ? "failed" : ev.risk_level;
  return `<div class="ev ${esc(cls)}">
    ${ev.snapshot_url ? `<img loading="lazy" src="${esc(ev.snapshot_url)}" onclick="openEvent('${esc(ev.id)}')" alt="">` : ""}
    <div class="body">
      <div class="head"><b>${esc(ev.camera_name)}</b><span title="${esc(fmtTime(ev.timestamp))}">${ago(ev.timestamp)}</span></div>
      <div class="summary">${esc(ev.analysis_ok ? ev.summary : ev.error)}</div>
      <div class="chips">${riskChip(ev)}${countChips(ev)}
        ${(ev.anomalies || []).map((a) => `<span class="chip anom">⚠ ${esc(a)}</span>`).join("")}
        ${STATUS_LABEL[ev.status] ? `<span class="chip st-${esc(ev.status)}">${STATUS_LABEL[ev.status]}</span>` : ""}
        ${ev.score ? `<span class="chip">match ${Number(ev.score).toFixed(2)}</span>` : ""}</div>
      <div class="foot">
        <button class="btn small" onclick="openEvent('${esc(ev.id)}')">Details</button>
        ${ev.status === "open" ? `<button class="btn small good" onclick="ackEvent('${esc(ev.id)}','acknowledged')">Acknowledge</button>
          <button class="btn small" onclick="ackEvent('${esc(ev.id)}','false_alarm')">False alarm</button>` : ""}
      </div>
    </div></div>`;
}

async function ackEvent(id, status, note) {
  try {
    await api(`/api/events/${id}/ack`, { method: "POST", body: JSON.stringify({ status, note: note || null }) });
    toast(status === "false_alarm" ? "Marked as false alarm" : status === "open" ? "Re-opened" : "Acknowledged", "", null, "info");
    loadAlerts();
    if (state.tab === "events") loadEvents();
    if (state.tab === "dashboard") loadDashboard();
    if (!$("#modal").hidden) openEvent(id);
  } catch (e) { toast("Could not update event", e.message, null, "info"); }
}

async function openEvent(id) {
  let ev;
  try { ev = await api(`/api/events/${id}`); } catch (e) { return toast("Could not load event", e.message, null, "info"); }
  const list = (arr) => (arr && arr.length ? arr.map(esc).join(", ") : "—");
  $("#modal-body").innerHTML = `
    <h3 style="margin-top:0">${esc(ev.camera_name)} <span class="muted small">${esc(fmtTime(ev.timestamp))}</span></h3>
    <div class="detail">
      <div>${ev.snapshot_url ? `<a href="${esc(ev.snapshot_url)}" target="_blank"><img src="${esc(ev.snapshot_url)}" alt=""></a>` : ""}
        <p>${esc(ev.analysis_ok ? ev.summary : ev.error)}</p>
        <div class="chips">${riskChip(ev)}${countChips(ev)}</div></div>
      <div>
        <dl>
          <dt>Status</dt><dd>${esc(STATUS_LABEL[ev.status] || "no alert")}${ev.ack_at ? ` · ${esc(fmtTime(ev.ack_at))} (after ${fmtDur(ev.ack_delay_sec)})` : ""}</dd>
          ${ev.ack_note ? `<dt>Operator note</dt><dd>${esc(ev.ack_note)}</dd>` : ""}
          <dt>Anomalies</dt><dd>${list(ev.anomalies)}</dd>
          <dt>Objects</dt><dd>${list(ev.objects)}</dd>
          <dt>Activities</dt><dd>${list(ev.activities)}</dd>
          <dt>Tags</dt><dd>${list(ev.tags)}</dd>
          <dt>Location</dt><dd>${ev.location ? `${ev.location.lat.toFixed(5)}, ${ev.location.lon.toFixed(5)}` : "—"}</dd>
          ${ev.video_position_sec != null ? `<dt>Video position</dt><dd>${fmtNum(ev.video_position_sec, 1)}s</dd>` : ""}
          <dt>Model</dt><dd>${esc(ev.model)} · ${fmtNum(ev.latency_ms)} ms</dd>
          <dt>Event ID</dt><dd class="small">${esc(ev.id)}</dd>
        </dl>
        ${ev.analysis_ok && (ev.status === "open" || ev.status === "acknowledged" || ev.status === "false_alarm") ? `
          <textarea id="ack-note" rows="2" placeholder="Operator note (optional)"></textarea>
          <div class="row-between" style="justify-content:flex-start;gap:6px">
            ${ev.status === "open" ? `<button class="btn primary small" onclick="ackEvent('${esc(ev.id)}','acknowledged', $('#ack-note').value)">Acknowledge</button>
            <button class="btn small" onclick="ackEvent('${esc(ev.id)}','false_alarm', $('#ack-note').value)">False alarm</button>`
              : `<button class="btn small" onclick="ackEvent('${esc(ev.id)}','open')">Re-open alert</button>`}
          </div>` : ""}
        <details style="margin-top:10px"><summary class="muted small">Raw model response</summary><pre>${esc(ev.raw_response || ev.error || "")}</pre></details>
      </div>
    </div>`;
  $("#modal").hidden = false;
}
window.openEvent = openEvent;
window.ackEvent = ackEvent;
$("#modal-close").addEventListener("click", () => ($("#modal").hidden = true));
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") $("#modal").hidden = true; });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("#modal").hidden = true; });

/* ================================================================ live events */
function setEventsMode(mode) {
  state.eventsMode = mode;
  $$("#e-mode button").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
}
$$("#e-mode button").forEach((b) => b.addEventListener("click", () => { setEventsMode(b.dataset.mode); loadEvents(); }));
["#e-camera", "#e-risk"].forEach((s) => $(s).addEventListener("change", loadEvents));

async function loadEvents() {
  const p = new URLSearchParams({ limit: 60 });
  if ($("#e-camera").value) p.set("camera_id", $("#e-camera").value);
  if ($("#e-risk").value) p.set("risk_level", $("#e-risk").value);
  const mode = state.eventsMode;
  if (mode === "anomaly") p.set("anomaly_only", "true");
  if (mode === "open") p.set("status", "open");
  p.set("include_failed", mode === "all" || mode === "failed" ? "true" : "false");
  if (mode === "failed") p.set("limit", 200);
  try {
    let evs = await api(`/api/events?${p}`);
    if (mode === "failed") evs = evs.filter((e) => !e.analysis_ok);
    $("#e-list").innerHTML = evs.length ? evs.map(eventCard).join("") : '<div class="empty">No events yet.</div>';
  } catch (e) {
    $("#e-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  }
}

/* ================================================================ search */
$("#s-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const p = new URLSearchParams({ q: $("#s-q").value.trim(), limit: 40 });
  if ($("#s-range").value) p.set("range", $("#s-range").value);
  if ($("#s-camera").value) p.set("camera_id", $("#s-camera").value);
  if ($("#s-risk").value) p.set("risk_level", $("#s-risk").value);
  $("#s-info").textContent = "Searching…";
  try {
    const r = await api(`/api/search?${p}`);
    $("#s-info").textContent = `${r.results.length} result(s) · ${r.semantic ? "semantic (vector) + keyword search" : "keyword search only (embedding model not reachable)"}`;
    $("#s-list").innerHTML = r.results.length ? r.results.map(eventCard).join("") : '<div class="empty">Nothing found. Try other words.</div>';
  } catch (ex) {
    $("#s-info").textContent = ex.message;
    $("#s-list").innerHTML = "";
  }
});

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
    kpiCard({ label: "Events analysed", value: fmtNum(t.events), sub: `${fmtNum(t.failed)} failed analyses`, onClick: "gotoEvents('all')" }),
    kpiCard({ label: "Anomalies detected", value: fmtNum(t.anomalies), sub: `${fmtNum(t.anomaly_rate, 1)}% of events`, cls: t.anomalies ? "warn" : "", onClick: "gotoEvents('anomaly')" }),
    kpiCard({ label: "High-risk events", value: fmtNum(t.high_risk), sub: "risk level = high", cls: t.high_risk ? "bad" : "", onClick: "gotoEvents('all','high')" }),
    kpiCard({ label: "Open alerts", value: fmtNum(t.open_alerts), sub: `${fmtNum(t.acknowledged)} acknowledged · ${fmtNum(t.false_alarms)} false alarms`, cls: t.open_alerts ? "bad" : "good", onClick: "gotoEvents('open')" }),
    kpiCard({ label: "Mean time to acknowledge", value: fmtDur(t.mtta_sec), sub: "from detection to operator action" }),
    kpiCard({ label: "Cameras online", value: `${fmtNum(cams.cameras_online)} / ${fmtNum(cams.cameras_total)}`, sub: `${fmtNum(cams.cameras_error)} with errors`, cls: cams.cameras_error ? "bad" : "good", onClick: "gotoCameras()" }),
    kpiCard({ label: "People per snapshot", value: fmtNum(t.avg_people, 1), sub: `peak ${fmtNum(t.peak_people)}` }),
    kpiCard({ label: "Vehicles per snapshot", value: fmtNum(t.avg_vehicles, 1), sub: `peak ${fmtNum(t.peak_vehicles)}` }),
    kpiCard({ label: "AI response time", value: t.avg_latency_ms != null ? `${fmtNum(t.avg_latency_ms / 1000, 1)}s` : "—", sub: "average per snapshot" }),
  ].join("");

  const tl = k.timeline || [];
  const labels = tl.map((b) => timeLabel(b.t, k.range));
  chart("#c-timeline", { type: "bar", data: { labels, datasets: [
    { type: "bar", label: "Events", data: tl.map((b) => b.events), backgroundColor: C.blue + "99", borderRadius: 3, order: 2 },
    { type: "line", label: "Anomalies", data: tl.map((b) => b.anomalies), borderColor: C.red, backgroundColor: C.red, tension: 0.3, pointRadius: 2, order: 1 },
  ] }, options: { scales: { y: { beginAtZero: true, ticks: { precision: 0 } } } } });

  chart("#c-occupancy", { type: "line", data: { labels, datasets: [
    { label: "Avg people", data: tl.map((b) => b.avg_people), borderColor: C.purple, backgroundColor: C.purple + "33", fill: true, tension: 0.3, pointRadius: 0 },
    { label: "Avg vehicles", data: tl.map((b) => b.avg_vehicles), borderColor: C.amber, backgroundColor: C.amber + "22", fill: true, tension: 0.3, pointRadius: 0 },
  ] }, options: { scales: { y: { beginAtZero: true } } } });

  const r = k.risk || {};
  chart("#c-risk", { type: "doughnut", data: { labels: ["Low", "Medium", "High"], datasets: [
    { data: [r.low || 0, r.medium || 0, r.high || 0], backgroundColor: [C.green, C.amber, C.red], borderWidth: 0 }] },
    options: { cutout: "62%", plugins: { legend: { position: "bottom" } },
      onClick: (_e, els) => { if (els.length) gotoEvents("all", ["low", "medium", "high"][els[0].index]); } } });

  const bc = k.by_camera || [];
  chart("#c-camera", { type: "bar", data: { labels: bc.map((c) => c.camera_name), datasets: [
    { label: "Normal", data: bc.map((c) => c.events - c.anomalies), backgroundColor: C.blue + "99", stack: "s", borderRadius: 3 },
    { label: "Anomalies", data: bc.map((c) => c.anomalies), backgroundColor: C.red + "cc", stack: "s", borderRadius: 3 },
  ] }, options: { indexAxis: "y", scales: { x: { stacked: true, beginAtZero: true, ticks: { precision: 0 } }, y: { stacked: true } },
    onClick: (_e, els) => { if (els.length) { $("#e-camera").value = bc[els[0].index].camera_id; setEventsMode("all"); $("#e-risk").value = ""; showTab("events"); } } } });

  const hbar = (id, items, color) => chart(id, { type: "bar", data: { labels: items.map((i) => i.key), datasets: [
    { label: "Count", data: items.map((i) => i.count), backgroundColor: color, borderRadius: 3 }] },
    options: { indexAxis: "y", plugins: { legend: { display: false } }, scales: { x: { beginAtZero: true, ticks: { precision: 0 } } } } });
  const et = (k.event_types || []).filter((x) => x.key !== "normal");
  chart("#c-anomalies", { type: "bar", data: { labels: et.map((x) => TYPE_LABELS[x.key] || x.key), datasets: [
    { label: "Events", data: et.map((x) => x.count), backgroundColor: et.map((x) => (TYPE_COLORS[x.key] || C.gray) + "cc"), borderRadius: 3 }] },
    options: { indexAxis: "y", plugins: { legend: { display: false } }, scales: { x: { beginAtZero: true, ticks: { precision: 0 } } },
      onClick: (_e, els) => {
        if (!els.length) return;
        const phrase = { "1h": "in the last hour", "6h": "in the last 24 hours", "24h": "in the last 24 hours", "7d": "in the last 7 days", "30d": "in the last 30 days" }[$("#d-range").value];
        showTab("ask");
        askQuestion(`Show ${TYPE_LABELS[et[els[0].index].key]} events ${phrase}`);
      } } });
  hbar("#c-tags", k.top_tags || [], C.purple + "cc");

  const open = state.alerts.slice(0, 8);
  $("#d-alerts").innerHTML = open.length ? open.map((a) => `<div class="mini" onclick="openEvent('${esc(a.id)}')">
      ${a.snapshot_url ? `<img src="${esc(a.snapshot_url)}" alt="">` : ""}
      <div><div class="t"><b>${esc(a.camera_name)}</b> · <span class="muted">${ago(a.timestamp)}</span></div>
      <div class="t muted">${esc((a.anomalies || []).join(", ") || a.summary)}</div></div></div>`).join("")
    : '<div class="empty">No open alerts 🎉</div>';
  $("#d-updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;
}


/* ================================================================ Ask AI */
const TYPE_LABELS = { normal: "Normal", intrusion: "Intrusion", fire_smoke: "Fire / smoke", crowding: "Crowding", fall: "Person fall",
  fight: "Fight", abandoned_object: "Abandoned object", ppe_violation: "PPE violation", vehicle_violation: "Vehicle violation",
  loitering: "Loitering", traffic: "Traffic", other: "Other" };
const TYPE_COLORS = { normal: "#7a8592", intrusion: "#ef5350", fire_smoke: "#ff7a45", crowding: "#f0a030", fall: "#e36bb0",
  fight: "#c2185b", abandoned_object: "#a78bfa", ppe_violation: "#3fa7ff", vehicle_violation: "#26c6da", loitering: "#9ccc65",
  traffic: "#5c6bc0", other: "#b0a48a" };
const PERIOD_PHRASE = { today: "today", yesterday: "yesterday", last_hour: "in the last hour", last_24h: "in the last 24 hours",
  this_week: "this week", last_week: "last week", last_7_days: "in the last 7 days", this_month: "this month",
  last_month: "last month", last_30_days: "in the last 30 days", all: "of all time" };
state.ask = { lastPlan: null, n: 0, busy: false };

function renderSuggestions() {
  const qs = ["Show me all the events today", "Events report last week", "High-risk alerts yesterday",
    "How many intrusions per camera in the last 7 days?", "People count by hour today",
    "Show fire or smoke events this week", "Daily report of anomalies this month"];
  if (state.cameras[0]) qs.push(`Open alerts at ${state.cameras[0].name}`);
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
  const types = (ev.event_types || []).filter((t) => t !== "normal").map((t) => TYPE_LABELS[t] || t).join(", ");
  return `<div class="a-ev ${esc(ev.risk_level)}" onclick="openEvent('${esc(ev.id)}')">
    ${ev.snapshot_url ? `<img loading="lazy" src="${esc(ev.snapshot_url)}" alt="">` : ""}
    <div class="b"><b>${esc(ev.camera_name)}</b> <span class="chip risk-${esc(ev.risk_level)}">${esc(ev.risk_level)}</span>
      <div class="t">${esc(fmtTime(ev.timestamp))}</div>
      <div>${esc(types || ev.scene_type || "")}</div></div></div>`;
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
  if (r.kind === "report" && t.events) {
    const mini = (v, l) => `<div class="kpi-mini"><b>${v}</b><span>${l}</span></div>`;
    h += `<div class="kpi-row">${mini(fmtNum(t.events), "events")}${mini(fmtNum(t.anomalies), "with anomalies")}${mini(fmtNum(t.high_risk), "high risk")}
      ${mini(fmtNum(t.cameras), "cameras")}${mini(fmtNum(t.avg_people, 1), "avg people")}${mini(fmtNum(t.peak_people), "peak people")}</div>`;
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
    h += `<div>${r.kind === "report" ? '<div class="a-sub" style="margin-bottom:6px">Latest alerts in this period</div>' : ""}
      <div class="a-grid">${r.events.map(askEventCard).join("")}</div></div>`;
  }
  card.innerHTML = h;
  (t.events ? r.charts || [] : []).forEach((c, i) => drawAskChart(`#ask-${id}-${i}`, c, r));
}

function drawAskChart(sel, c, r) {
  const palette = [C.blue, C.amber, C.red, C.purple, C.green, "#26c6da", C.gray];
  const typeColors = c.group_by === "event_type" ? (c.keys || []).map((k) => (TYPE_COLORS[k] || C.blue) + "cc") : null;
  const datasets = c.datasets.map((d, i) => ({
    label: d.label, data: d.data, borderRadius: 3, stack: c.stacked ? "s" : undefined,
    backgroundColor: i === 0 && typeColors ? typeColors : (d.color || palette[i % palette.length]) + "cc",
  }));
  const valueAxis = { beginAtZero: true, stacked: !!c.stacked, ticks: { precision: 0 } };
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
          : c.group_by === "risk_level" ? `Show ${label} risk events ${when}` : `Show events tagged ${label} ${when}`;
        askQuestion(q.trim());
      } } });
}
window.askQuestion = askQuestion;

/* ================================================================ boot + polling */
api("/api/config").catch(() => null).then((cfg) => {
  initMap(cfg);
  if (cfg) $(".brand .muted").textContent = "· " + cfg.ai_model.split("/").pop();
  renderMarkers();
});
onTypeChange();
loadVideos();
loadHealth();
loadCameras().then(renderSuggestions);
loadAlerts().then(loadDashboard);
setInterval(loadHealth, 10000);
setInterval(loadCameras, 4000);
setInterval(loadAlerts, 4000);
setInterval(() => { if (state.tab === "dashboard") loadDashboard(); }, 10000);
setInterval(() => { if (state.tab === "events" && $("#e-live").checked) loadEvents(); }, 3000);
