# Video Analytics Demo: cameras → RabbitMQ → Qwen3-VL → Elasticsearch

Operators add cameras (video files, RTSP, HTTP/MJPEG, webcams) in a web GUI, pin them on a map, pick the camera's
**vertical** (road, mall, airport, park, parking, construction site, or one you add) and assign **use cases**:
questions Qwen answers on every snapshot, such as *"Is there fire or smoke?"* or *"How clean is the park, 0–10?"*.
If a camera has no use cases yet, **Qwen looks at the first snapshot and suggests a vertical and use cases**; the
operator accepts or rejects each suggestion.

CPU workers take a snapshot of each camera at its interval and publish it to **RabbitMQ**. Inference workers send it
to the central **Qwen3-VL** server together with the camera's use cases. Every answer is stored, so nothing is lost:

* **`va-metadata`**: one document per snapshot, **always**, even when nothing happened. It holds the scene summary,
  people/vehicle counts, objects, tags, the answer to every use case (`uc.<id>.score / detected / confidence / reason`)
  and a **Qwen3-Embedding** vector. It feeds the KPI dashboard and forensic search.
* **`va-events`**: one document per use case whose rule fires: a detection above its minimum confidence, or a KPI
  score past its alert threshold. Each event links to its snapshot (`metadata_id`) and has an operator status.

The GUI shows live events with alerts on a satellite map, use case KPI cards (for example park cleanliness over the
week), snapshot history, search, and an **Ask AI** chat ("How was park cleanliness this week?", "Events report last week").

```mermaid
flowchart LR
  GUI[Web GUI<br/>camera + map pin + vertical + use cases] --> CFG[(SQLite<br/>cameras · verticals · use cases)]
  CFG --> CAP[Capture workers<br/>CPU, 1 thread per camera]
  SRC[Video file / RTSP / HTTP / webcam] --> CAP
  CAP -- JPEG + due use cases --> Q[[RabbitMQ<br/>video.snapshots]]
  Q --> W[Inference workers]
  W -- image + use case questions --> AI[Central AI server<br/>Qwen3-VL]
  AI -. first snapshot, no use cases .-> SUG[Suggestions<br/>operator approves]
  SUG --> CFG
  W -- summary --> EMB[Qwen3-Embedding]
  W -- every snapshot --> MD[(Elasticsearch<br/>va-metadata)]
  W -- rule fired --> EV[(Elasticsearch<br/>va-events)]
  W -- event.low/medium/high --> X{{RabbitMQ<br/>video.events}}
  MD --> DASH[KPI dashboard · forensics · Ask AI]
  EV --> LIVE[Live events · alerts · reports]
```

### GUI layout

| Section | Tabs | What operators do there |
|---|---|---|
| **Live** | **Events** | Event panel (New / True / False / Ignore, filters for cameras, event types, camera groups, time window, advanced filters, bulk select) beside a satellite map with live camera pins |
| | | Every camera pin shows its name; click it for live video and the latest analysis |
| | **Cameras** | **▶ Live** opens a large live view. Add or edit cameras (source, interval, group, vertical, use cases, extra instructions), place them on the map, review Qwen's suggestions |
| **Investigation** | **Ask AI** · **Search** · **Snapshot history** | Questions in plain language, forensic search over every snapshot, all snapshots (or only those with events / failures) |
| **Reports** | **Dashboard** | Use case KPI cards, event KPIs and charts, CSV export |
| | **Use cases** | Add verticals; add, edit, disable or test use cases |

Alert statuses: **New** (needs review) → the operator marks it **True** (real incident), **False** (false alarm) or **Ignore**.

## 1. Quick start (Docker, no GPU needed)

```bash
cp .env.example .env              # defaults point at the mock AI server
docker compose --profile mock up -d --build
# open http://localhost:8080
```

To get a test video, upload any .mp4 in **Live › Cameras**, or generate one:
`docker compose exec app python tools/make_test_video.py data/videos/test_scene.mp4 60`

Then add a camera: pick the video, set an interval (for example 5 s), click the map to set the location, choose a
vertical and tick use cases (or leave them empty and let Qwen suggest), and click **Add camera**.
Events appear within seconds under **Live › Events**, and **Reports › Dashboard** fills up.

| URL | What |
|---|---|
| http://localhost:8080 | Web GUI |
| http://localhost:8080/docs | REST API (Swagger) |
| http://localhost:15672 | RabbitMQ management (user `va` / `va-secret`) |
| http://localhost:9200 | Elasticsearch |
| http://localhost:5601 | Kibana (`--profile kibana`) |

## 2. Connect your real Qwen server

**Plain Qwen3 is a text-only model and cannot analyse images. Use Qwen3-VL.** Any OpenAI-compatible server works.

**vLLM** (GPU server):
```bash
vllm serve Qwen/Qwen3-VL-8B-Instruct --port 8000 --max-model-len 16384
vllm serve Qwen/Qwen3-Embedding-0.6B --port 8001 --runner pooling     # older vLLM: --task embed
```
```ini
AI_BASE_URL=http://<gpu-server>:8000/v1
AI_MODEL=Qwen/Qwen3-VL-8B-Instruct
EMBED_BASE_URL=http://<gpu-server>:8001/v1
EMBED_MODEL=Qwen/Qwen3-Embedding-0.6B
```

**Ollama**: pull a Qwen3-VL model and a Qwen3 embedding model (check the exact tag names in the Ollama library), then:
```ini
AI_BASE_URL=http://<gpu-server>:11434/v1
AI_MODEL=qwen3-vl:8b
EMBED_BASE_URL=http://<gpu-server>:11434/v1
EMBED_MODEL=qwen3-embedding:0.6b
```

Restart with `docker compose up -d` (drop `--profile mock`). The **AI** pill in the GUI header turns green when the server answers.

> If you change the embedding model later, its vector size may change. Use new `ES_METADATA_INDEX` / `ES_EVENTS_INDEX` names, or delete the old indices.

## Capture agents (snapshot service)

Snapshot taking runs as its **own service and container**, the **capture agent** (`python -m app.capture_agent`,
image `Dockerfile.capture`). The web app keeps the GUI, API, camera configuration and inference; with
`CAPTURE_MODE=remote` (the Docker Compose default) it takes no snapshots itself.

```
GUI / API (app) ──camera config──▶ capture agent ──JPEG + use cases──▶ RabbitMQ ──▶ inference ──▶ Elasticsearch
       ▲            (every 5 s)          │  │
       └────────── status heartbeat ─────┘  └── live view :8090/live/<camera>.mjpg
```

* The agent asks the app every `AGENT_POLL_SEC` which cameras to run (enabled cameras, optionally only `AGENT_GROUPS`),
  runs one CPU thread per camera and publishes every snapshot to RabbitMQ. Add, edit, start or stop cameras in the GUI
  as before; the agent follows within a few seconds. Changing use cases needs no capture restart.
* It reports status back, so the camera list shows running / error / snapshot counts and **via capture-1**.
  The **Capture 1/1** pill at the top shows which agents are online.
* Live video comes from the agent that runs the camera (the app redirects the browser to `AGENT_PUBLIC_URL`),
  so an RTSP camera has one connection only. Leave `AGENT_PUBLIC_URL` empty if browsers can't reach the agent;
  the app then opens the stream itself.
* The agent needs only the app's API and RabbitMQ: no database, Elasticsearch or AI server. The inference side
  saves the snapshot images from the queue messages.
* If the app is down the agent keeps capturing; if an agent goes away its cameras show
  "No capture agent is online" after `AGENT_STALE_SEC` (30 s).

**More agents, e.g. one per site:** run the capture image on a machine near the cameras.

```bash
docker build -f Dockerfile.capture -t video-analytics-capture .
docker run -d --name capture-site-a --restart unless-stopped -p 8090:8090 \
  -e CENTRAL_URL=http://<app-server>:8080 \
  -e RABBITMQ_URL=amqp://va:va-secret@<app-server>:5672/%2F \
  -e AGENT_ID=site-a -e AGENT_GROUPS="Parks" -e AGENT_TOKEN=change-me \
  -e AGENT_PUBLIC_URL=http://<this-machine>:8090 \
  video-analytics-capture
```

Give each agent different `AGENT_GROUPS` (camera groups from the camera form) so a camera is captured once.
Set the same `AGENT_TOKEN` on the app. Video-file cameras need the file on the agent too (`-v /path/videos:/app/data/videos:ro`).

| Agent endpoint | |
|---|---|
| `GET :8090/health` | Agent status, central app / RabbitMQ connection, cameras |
| `GET :8090/live/<camera id>.mjpg` | Live view of a camera this agent runs |

## 3. Verticals and use cases

A **vertical** is the kind of place a camera watches. A **use case** is one question Qwen answers about a snapshot.
The library starts with 7 verticals and 33 use cases (`app/library.py`); everything is editable under **Reports › Use cases**,
and you can add verticals (Hospital, Port, School…) at any time.

Each use case is a **prompt**: a question Qwen answers about the camera's field of view.

| Kind (GUI label) | Qwen answers | Saved | Example prompts |
|---|---|---|---|
| **Event** | `detected` + `confidence` + `reason` | always in `va-metadata`; an event in `va-events` when detected with confidence ≥ `min_confidence` | Is there anything abnormal in the scene (fire, accident…)? · Is there any congestion on the road? · Is any garbage bin full? · Is anyone acting aggressively? · Has anyone tripped or fallen? |
| **Rating** (`kpi` in the API) | `score` on a scale (e.g. 1–10, %, people) + `reason` | always in `va-metadata` for the KPI dashboard; an event only if you set `alert_threshold` | How clean is the park? (1–10) · How many people are queuing? · Parking occupancy % |

The **General (any scene)** vertical holds prompts that fit every camera (abnormal scene, aggression, trip / fall);
they are offered for every camera whatever its vertical. Write your own prompt with **+ Add use case**.

Every snapshot, with or without events, is saved in `va-metadata` with a **detailed scene description** (place and its
condition, people with clothing colours and what they carry, vehicles with colour/make/plate when readable, objects,
lighting) plus its embedding, so you can later search for things like "man in a red jacket with a black backpack".

Each use case also has a severity (low / medium / high) and an **interval**: `0` = every snapshot, or e.g. 600 s so
"park cleanliness" is measured every 10 minutes while fire detection runs on every snapshot.
The **Test** button runs a use case on a camera's current frame and shows Qwen's answer without storing anything.

**AI suggestions:** after the first snapshot of a camera with no use cases, Qwen gets the image and the library and
proposes a vertical, matching library use cases, and up to 3 new ones. They appear as **✦ Review N AI suggestions** on the
camera. Nothing changes until the operator accepts; accepted new use cases are added to the library (marked ✦ AI) and can be
reused by other cameras. **✦ Suggest with AI** in the camera form asks again at any time.

## 4. How it works

| Step | Component | Notes |
|---|---|---|
| Add camera | GUI → `POST /api/cameras` | Saved in `data/app.db` with vertical and use cases. Location is set by clicking the map, and pins can be dragged. |
| Capture | `app/capture.py` in the **capture agent** container (`app/capture_agent.py`) | One CPU thread per camera. **Files** are played in real time (one frame per interval, looping). **Live streams** are read continuously so the frame is never stale. Broken streams reconnect with back-off. Each snapshot carries the use cases due at that moment. |
| Queue | `app/mq.py` | Snapshot → durable queue `video.snapshots`, capped at `QUEUE_SIZE` with **drop-head** (newest frames win); stale frames expire after `SNAPSHOT_TTL_SEC`. |
| Analyse | `app/inference.py` | Qwen3-VL gets the image, a JSON-schema prompt with the scene fields and one line per use case, plus optional camera instructions. Answers are parsed, clamped to the scale, and `<think>` blocks / code fences are handled. |
| Store | `app/processor.py`, `app/store.py` | Every snapshot → `va-metadata` (with vector). Each fired rule → `va-events`, linked both ways (`metadata_id` / `event_ids`). |
| Publish | exchange `video.events` (topic) | Every event goes out with routing key `event.low / event.medium / event.high`. Other systems (SMS, email, VMS) can bind a queue, e.g. to `event.high`. |
| Alert | GUI | New events pop up with sound. Operators mark them **True**, **False** or **Ignore**, with a note. |

Failures (AI server down, bad answer) are stored in `va-metadata` as failed snapshots, so they are counted and never block the queue.

## 5. Dashboard KPIs

Filters: time range (1h / 6h / 24h / 7d / 30d), camera, risk, anomalies only. All numbers are Elasticsearch aggregations.

* **Use case KPI cards** (from `va-metadata`): one per KPI use case: latest value, average, lowest/highest, number of
  readings, threshold breaches, a trend line with the threshold, a bar per camera, and Qwen's latest reason.
* Snapshots analysed and failed · events raised and event rate · high-severity events · new alerts and True / False / Ignore counts
* Operator response time (detection → status) · cameras online · people and vehicles per snapshot · AI response time
* Charts: events vs snapshots over time, severity, snapshots by camera (with / without events), occupancy trend,
  events by use case (click to open them), top tags, latest new alerts. **Export CSV** downloads the filtered events.

## 5. Ask AI (questions in plain language)

The **Ask AI** tab answers questions about both indices:

| You ask | You get |
|---|---|
| Show me all the events today | Event snapshots (latest 24) + counts and most common use cases |
| Events report last week | Totals, a bar chart of events by use case, a stacked chart per day, and the latest alert snapshots |
| How was park cleanliness this week? | Average / lowest / readings / breaches, an hourly chart with the threshold line, a bar per camera, and the snapshots that breached it |
| Unattended bag events per camera this month | Bar chart per camera |
| High-risk alerts at Main gate yesterday | Matching event snapshots |
| People count by hour today | Average and peak people per hour (from every snapshot) |
| Person with a red backpack | Forensic search over every snapshot in `va-metadata`, events or not |

Click a bar in a report chart to drill into those events. Follow-up questions ("only high risk", "and yesterday?") use the previous question as context.

**How it works (and why it is safe):** Qwen only turns the question into a small JSON *query plan*
(period, camera, use case, KPI, risk, grouping, search text…). The app checks every value against fixed lists and the
current use cases, then runs the query itself. The model never writes database queries, so it can't delete or change data.
If the AI server is unreachable, a keyword parser takes over (the answer then says "Understood by keyword rules").

**Demo history:** to show "last week" reports on a fresh install, seed past snapshots and events (uses your cameras, their use cases and their video frames):
```bash
docker compose exec app python tools/seed_history.py --days 14 --per-day 120
docker compose exec app python tools/seed_history.py --clear      # remove seeded data from both indices
```
With `STORE_BACKEND=memory`, stop the app before seeding.

## 6. Scaling

* **More AI throughput:** raise `INFERENCE_WORKERS`, or run standalone workers on other machines:
  `docker compose --profile workers up -d --scale worker=3` or `python -m app.worker`.
  Set `RUN_WORKERS_IN_APP=false` if only standalone workers should consume.
* **Sizing rule of thumb:** cameras ÷ interval = images per second sent to Qwen.
  For example, 20 cameras every 5 s = 4 images/s. Watch the **Queue** pill: a growing number means the AI side can't keep up.
* **CPU per camera:** live RTSP decoding costs CPU even between snapshots. Use the camera's low-resolution **sub-stream** when possible.

## 7. Configuration

All settings are environment variables. See `.env.example` for the full list. Key ones:

| Variable | Default | Meaning |
|---|---|---|
| `AI_BASE_URL`, `AI_MODEL` | mock / `Qwen/Qwen3-VL-8B-Instruct` | Central AI server |
| `EMBED_BASE_URL`, `EMBED_MODEL` | same server / `Qwen/Qwen3-Embedding-0.6B` | Embeddings (`EMBED_PROVIDER=none` disables them) |
| `RABBITMQ_URL` | set by compose | Broker connection |
| `QUEUE_BACKEND` | `rabbitmq` | `local` = in-process queue, no broker |
| `ES_URL` | set by compose | Elasticsearch |
| `ES_METADATA_INDEX`, `ES_EVENTS_INDEX` | `va-metadata`, `va-events` | Index for every snapshot / index for events |
| `STORE_BACKEND` | `elasticsearch` | `memory` = demo without Elasticsearch (single process only) |
| `SNAPSHOT_RETENTION_DAYS` | `7` | Snapshot images are deleted after this (0 = keep) |
| `EVENT_RETENTION_DAYS` | `0` | Metadata and events older than this are deleted (0 = keep) |
| `MAP_TILE_URL` | OpenStreetMap | Street map tiles; point at a local tile server for offline sites |
| `MAP_SATELLITE_URL` | Esri World Imagery | Satellite tiles for the Live map (empty = street map only) |
| `LIVE_FPS`, `LIVE_MAX_WIDTH` | `8`, `960` | Live view frame rate and width |
| `LIVE_MAX_STREAMS`, `LIVE_MAX_SEC` | `8`, `900` | Live views open at once; each closes after this many seconds (reopen to continue) |
| `APP_TIMEZONE` | `Asia/Dubai` | Timezone for "today" / "last week" in Ask AI (the browser's timezone is used when sent) |
| `ASSISTANT_LLM_SUMMARY` | `true` | Qwen adds a short insight under report answers |

## 8. Run without Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# needs RabbitMQ and Elasticsearch running locally, or use:
#   QUEUE_BACKEND=local STORE_BACKEND=memory   (zero dependencies, for a quick look)
python tools/mock_ai_server.py &             # optional mock AI on :8000
python tools/make_test_video.py              # optional test video
uvicorn app.main:app --host 0.0.0.0 --port 8080
```
Tests: `pip install pytest && pytest -q`

## 9. REST API (main endpoints)

| Method | Path | |
|---|---|---|
| GET/POST | `/api/cameras` | List / add cameras |
| PATCH/DELETE | `/api/cameras/{id}` | Edit / delete |
| POST | `/api/cameras/{id}/start`, `/stop` | Control capture |
| GET | `/api/agent/cameras`, POST `/api/agent/heartbeat` | Used by capture agents (header `X-Agent-Token` when `AGENT_TOKEN` is set) |
| GET | `/api/agents` | Capture agents and whether they are online |
| GET | `/api/cameras/{id}/live.mjpg` | Live MJPEG stream (use as `<img src>`). RTSP / HTTP / webcam cameras that are running share the capture connection, so the camera sees no extra session |
| POST | `/api/uploads` | Upload a video file |
| GET/POST | `/api/verticals`, PATCH/DELETE `/api/verticals/{id}` | Verticals |
| GET/POST | `/api/use-cases`, PATCH/DELETE `/api/use-cases/{id}` | Use case library (`?vertical_id=`) |
| POST | `/api/use-cases/{id}/test?camera_id=` | Run one use case on a camera's current frame |
| POST | `/api/cameras/{id}/suggest` | Ask Qwen for vertical / use case suggestions |
| GET | `/api/suggestions?camera_id=` | Pending suggestions |
| POST | `/api/suggestions/{id}/accept`, `/reject` | Approve or reject a suggestion |
| GET | `/api/snapshots`, `/api/snapshots/{id}` | Every analysed snapshot (`with_events`, `failed_only`, `use_case`, `q`) with its use case answers |
| GET | `/api/kpi-scores?range=7d&camera_id=&group=` | Use case KPI cards (aggregated from `va-metadata`) |
| GET | `/api/events` | Latest events. Filters: camera_id, event_type, status, group (comma-separated lists; `status=alerts` = every alert status), risk_level, min_people, q, range (30m, 1h, 6h, 24h, 7d, 30d) |
| GET | `/api/events/{id}` | Event detail including its snapshot metadata and the raw model answer |
| POST | `/api/events/{id}/ack` | `{"status": "acknowledged" (True) \| "false_alarm" \| "ignored" \| "open" (New), "note": "..."}` |
| POST | `/api/events/bulk-ack` | Same, for many events: `{"ids": [...], "status": "ignored"}` |
| GET | `/api/events/status-counts` | Counts per status for the Live buttons (same filters as `/api/events`) |
| GET | `/api/camera-groups` | Camera groups |
| GET | `/api/alerts` | Open alerts |
| GET | `/api/search?q=...` | Hybrid semantic (kNN) + keyword search over every snapshot |
| GET | `/api/kpis?range=24h` | Dashboard KPIs and chart data |
| GET | `/api/events/export.csv` | CSV export |
| POST | `/api/assistant` | Ask AI: `{"question": "Events report last week", "tz": "Asia/Dubai"}` |
| GET | `/api/health` | AI server, queue, store, and camera status |

## 10. Project layout

```
app/
  main.py         REST API + serves the GUI
  capture.py      CPU snapshot workers (file / RTSP / HTTP / webcam)
  mq.py           RabbitMQ publisher/consumers (or local queue)
  library.py      starting verticals and use cases
  profiling.py    Qwen scene profiling → suggestions → accept
  capture_agent.py  capture agent service (separate container): cameras -> RabbitMQ, live view, heartbeat
  processor.py    snapshot → Qwen3-VL → va-metadata → rules → va-events
  assistant.py    Ask AI: question → Qwen query plan → validated query → answer + charts
  nlq.py          query-plan format, validation, keyword fallback
  inference.py    Qwen3-VL prompt + JSON parsing
  embeddings.py   embedding client
  store.py        Elasticsearch stores for both indices (+ in-memory demo store), KPI aggregations
  manager.py      camera workers, consumers, retention
  worker.py       standalone inference worker
  db.py, models.py, config.py
frontend/         GUI (HTML/JS/CSS, Leaflet and Chart.js bundled for offline use)
tools/            mock AI server, test video generator, demo history seeder
tests/            unit tests
```

## 11. Demo limitations / next steps

* No login. Add authentication (for example a reverse proxy with SSO) before exposing it on a network.
* Elasticsearch runs without security in the compose file. Enable `xpack.security` and set `ES_USER` / `ES_PASSWORD` for production.
* The live view is MJPEG at a few frames per second (no audio), meant for checking the scene, not a full VMS player.
* Webcams inside Docker need the `devices:` line in `docker-compose.yml`.
* The mock AI server answers Ask AI with keyword rules and does not use the previous question for follow-ups; the real Qwen does.
* Use case answers are only as good as the model: test new use cases with **Test** on a few cameras before relying on them, and tune `min_confidence` / thresholds.
* Possible additions: motion check to skip unchanged frames, alert delivery (email / Telegram / WhatsApp) from the `video.events` exchange, map area filters, per-camera schedules.
