# Video Analytics Demo: cameras → RabbitMQ → Qwen3-VL → Elasticsearch

Operators add cameras (video files, RTSP, HTTP/MJPEG, webcams) in a web GUI and pin them on a map.
CPU workers take a snapshot of each camera at the configured interval and publish it to **RabbitMQ**.
Inference workers send each snapshot to the central **Qwen3-VL** server. They turn the answer into
structured metadata (summary, people/vehicle counts, objects, anomalies, risk level, tags), embed it with
**Qwen3-Embedding**, and store it in **Elasticsearch** as text, vector, geo and time data.
The GUI shows a KPI dashboard, live events with alerts, a camera map, natural-language search, and an
**Ask AI** chat where operators ask questions like "Show me all the events today" or "Events report last week"
and get back event snapshots or a report with bar charts.

```mermaid
flowchart LR
  GUI[Web GUI<br/>add camera + map pin] --> CFG[(Camera config<br/>SQLite)]
  CFG --> CAP[Capture workers<br/>CPU, 1 thread per camera]
  SRC[Video file / RTSP / HTTP / webcam] --> CAP
  CAP -- JPEG + metadata --> Q[[RabbitMQ<br/>video.snapshots]]
  Q --> W[Inference workers<br/>in app or standalone]
  W -- image + prompt --> AI[Central AI server<br/>Qwen3-VL]
  W -- analysis text --> EMB[Qwen3-Embedding]
  W --> ES[(Elasticsearch<br/>text + dense_vector + geo)]
  W -- event.low/medium/high --> X{{RabbitMQ<br/>video.events}}
  ES --> DASH[Dashboard · KPIs · Live events · Search]
```

### GUI layout

| Section | Tabs | What operators do there |
|---|---|---|
| **Live** | **Events** | Event panel (New / True / False / Ignore, filters for cameras, event types, camera groups, time window, advanced filters, bulk select) beside a satellite map with live camera pins |
| | **Cameras** | Add or edit cameras (source, interval, group, custom instructions) and place them on the map |
| **Investigation** | **Ask AI** · **Search** · **Event history** | Questions in plain language, semantic search, and every analysed snapshot |
| **Reports** | **Dashboard** | KPIs and charts, CSV export |

Alert statuses: **New** (needs review) → the operator marks it **True** (real incident), **False** (false alarm) or **Ignore**.

## 1. Quick start (Docker, no GPU needed)

```bash
cp .env.example .env              # defaults point at the mock AI server
docker compose --profile mock up -d --build
# open http://localhost:8080
```

To get a test video, upload any .mp4 in **Map & cameras**, or generate one:
`docker compose exec app python tools/make_test_video.py data/videos/test_scene.mp4 60`

Then add a camera: pick the video, set an interval (for example 5 s), click the map to set the location, and click **Add camera**.
Events appear within seconds under **Live events**, and the **Dashboard** fills up.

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

> If you change the embedding model later, its vector size may change. Use a new `ES_INDEX` name, or delete the old index.

## 3. How it works

| Step | Component | Notes |
|---|---|---|
| Add camera | GUI → `POST /api/cameras` | Saved in `data/app.db`. Location is set by clicking the map, and pins can be dragged. |
| Capture | `app/capture.py` | One CPU thread per camera. **Files** are played in real time (one frame per interval, looping). **Live streams** are read continuously so the frame is never stale. Broken streams reconnect automatically with back-off. Frames are resized to `MAX_IMAGE_WIDTH` and saved as JPEG. |
| Queue | `app/mq.py` | Snapshot → durable queue `video.snapshots` (JPEG body + metadata header). The queue is capped at `QUEUE_SIZE` with **drop-head**, so the newest frames win, and stale frames expire after `SNAPSHOT_TTL_SEC`. |
| Analyse | `app/processor.py`, `app/inference.py` | Qwen3-VL gets the image and a JSON-schema prompt (plus optional per-camera instructions). The answer is parsed and normalised, and `<think>` blocks and code fences are handled. |
| Embed + store | `app/embeddings.py`, `app/store.py` | The analysis text is embedded and indexed with `dense_vector` (cosine), `geo_point` and the timestamp. The vector size is detected automatically. |
| Publish | exchange `video.events` (topic) | Every result goes out with routing key `event.low / event.medium / event.high`. Other systems (SMS, email, VMS) can subscribe, e.g. bind a queue to `event.high`. |
| Alert | GUI | Events with an anomaly or high risk become **open alerts**, with a pop-up and sound. The operator can **Acknowledge** or mark them as a **False alarm**, with a note. |

Failures (AI server down, bad answer) are stored as **failed events**, so they are counted in the KPIs and never block the queue.

## 4. Dashboard KPIs

Filters for time range (1h / 6h / 24h / 7d / 30d), camera, risk, and anomalies only. All numbers come from Elasticsearch aggregations.

* **Events analysed** and failed analyses
* **Anomalies detected** and anomaly rate %
* **High-risk events**
* **Open alerts**, acknowledged, false alarms
* **Mean time to acknowledge** (detection → operator action)
* **Cameras online / total** and cameras with errors
* **People per snapshot** (average and peak), **vehicles per snapshot** (average and peak)
* **AI response time**
* Charts: events over time with anomalies, risk breakdown, events by camera, occupancy trend, events by type (click to drill down in Ask AI), top tags, latest open alerts
* Clicking a KPI or chart opens the matching events. **Export CSV** downloads the filtered events.

## 5. Ask AI (questions in plain language)

The **Ask AI** tab answers questions about the stored events:

| You ask | You get |
|---|---|
| Show me all the events today | Event snapshots (latest 24) + counts and most common event types |
| Events report last week | Totals, a bar chart of events by type, a stacked chart per day by type, and the latest alert snapshots |
| How many intrusions per camera in the last 7 days? | Bar chart per camera |
| High-risk alerts at Main gate yesterday | Matching snapshots |
| People count by hour today | Average and peak people per hour |
| Person climbing the fence | Semantic (vector) search |

Click a bar in a report chart to drill into those events. Follow-up questions ("only high risk", "and yesterday?") use the previous question as context.

**How it works (and why it is safe):** Qwen only turns the question into a small JSON *query plan*
(period, camera, event type, risk, grouping…). The app checks every value against a fixed list, then runs the query itself
against Elasticsearch. The model never writes database queries, so it can't delete or change data. If the AI server is
unreachable, a keyword parser takes over (the answer then says "Understood by keyword rules").

Every analysed snapshot now also gets a fixed **event type** (normal, intrusion, fire_smoke, crowding, fall, fight,
abandoned_object, ppe_violation, vehicle_violation, loitering, traffic, other), so reports and charts group cleanly.

**Demo history:** to show "last week" reports on a fresh install, seed past events (uses your cameras and their video frames):
```bash
docker compose exec app python tools/seed_history.py --days 14 --per-day 120
docker compose exec app python tools/seed_history.py --clear      # remove seeded events later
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
| `ES_URL`, `ES_INDEX` | set by compose / `video-analytics` | Elasticsearch |
| `STORE_BACKEND` | `elasticsearch` | `memory` = demo without Elasticsearch (single process only) |
| `SNAPSHOT_RETENTION_DAYS` | `7` | Snapshot images are deleted after this (0 = keep) |
| `EVENT_RETENTION_DAYS` | `0` | Elasticsearch events are deleted after this (0 = keep) |
| `MAP_TILE_URL` | OpenStreetMap | Street map tiles; point at a local tile server for offline sites |
| `MAP_SATELLITE_URL` | Esri World Imagery | Satellite tiles for the Live map (empty = street map only) |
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
| POST | `/api/uploads` | Upload a video file |
| GET | `/api/events` | Latest events. Filters: camera_id, event_type, status, group (comma-separated lists; `status=alerts` = every alert status), risk_level, min_people, q, range (30m, 1h, 6h, 24h, 7d, 30d) |
| GET | `/api/events/{id}` | Event detail including the raw model answer |
| POST | `/api/events/{id}/ack` | `{"status": "acknowledged" (True) \| "false_alarm" \| "ignored" \| "open" (New), "note": "..."}` |
| POST | `/api/events/bulk-ack` | Same, for many events: `{"ids": [...], "status": "ignored"}` |
| GET | `/api/events/status-counts` | Counts per status for the Live buttons (same filters as `/api/events`) |
| GET | `/api/camera-groups` | Camera groups |
| GET | `/api/alerts` | Open alerts |
| GET | `/api/search?q=...` | Hybrid semantic (kNN) + keyword search |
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
  processor.py    snapshot → Qwen3-VL → embedding → Elasticsearch → event
  assistant.py    Ask AI: question → Qwen query plan → validated query → answer + charts
  nlq.py          query-plan format, validation, keyword fallback
  inference.py    Qwen3-VL prompt + JSON parsing
  embeddings.py   embedding client
  store.py        Elasticsearch store (+ in-memory demo store), KPI aggregations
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
* The GUI shows the latest snapshot, not a live video stream.
* Webcams inside Docker need the `devices:` line in `docker-compose.yml`.
* The mock AI server answers Ask AI with keyword rules and does not use the previous question for follow-ups; the real Qwen does.
* Possible additions: motion check to skip unchanged frames, alert delivery (email / Telegram / WhatsApp) from the `video.events` exchange, map area filters, per-camera schedules.
