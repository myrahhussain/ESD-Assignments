# Assignment 3: Load Balancing and Observability

Enterprise Software Development, Fall 2026. Myrah Hussain.
This builds on Assignment 2 (HTTP API + gRPC service for the invoice job queue). The service is now
run as **three replicas (A, B, C)** behind **Envoy**, and every step is measured with Prometheus, Grafana,
Filebeat, Elasticsearch and Kibana.

> Everything for this assignment lives in this folder. The Assignment 2 folder (`job-queue-app`) is untouched.

## 1. The picture

```mermaid
flowchart LR
  C["Test client<br/>loadtest.py / Postman"] -- "HTTP :8080" --> E
  C -- "gRPC :8081" --> E
  subgraph Envoy
    E["Envoy<br/>HTTP listener + gRPC listener (HTTP/2)<br/>health checks, JSON access log"]
  end
  E -- "Part A: only A" --> A["Replica A<br/>a3-app-1"]
  E -. "Parts C/D" .-> B["Replica B<br/>a3-app-2"]
  E -. "Parts C/D" .-> R["Replica C<br/>a3-app-3"]
  A & B & R --> DB[("Shared volume<br/>jobs.db: jobs, idempotency keys, rate-limit hits")]
  P["Prometheus"] -- "scrapes directly" --> A & B & R & E
  P --> G["Grafana"]
  A & B & R -- "app-A/B/C.log" --> F["Filebeat"]
  E -- "access.log" --> F
  F --> ES["Elasticsearch"] --> K["Kibana"]
```

Each replica container runs the HTTP app (port 5000, with `/metrics`) **and** the gRPC server (port 50051,
metrics on 8001), just like the two terminals of Assignment 2. Envoy has two listeners, 8080 (HTTP) and
8081 (gRPC). Prometheus does **not** go through Envoy: it scrapes `a3-app-1/2/3` and `envoy:9901` by name.

## 2. Links to open

See [LINKS.md](LINKS.md). The ones you will use most:

| What | Address |
|---|---|
| Grafana dashboard | http://localhost:3000/d/a3-load-balancing |
| Prometheus targets | http://localhost:9090/targets |
| Kibana (log search) | http://localhost:5601/app/discover |
| Envoy admin | http://localhost:9901 |
| App through Envoy | http://localhost:8080 (HTTP), `localhost:8081` (gRPC) |

## 3. Setup (once)

Requirements: Docker Desktop, Python with the Assignment 2 virtual environment.

```powershell
# 1. Free the ports. The Assignment 2 monitoring containers use 3000, 9090, 9200, 5601.
docker stop grafana filebeat friendly_ishizaka wizardly_noyce thirsty_moser practical_perlman

# 2. Open PowerShell IN this folder and make a small virtual environment for the test scripts
cd "D:\Habib\Sem 5\ESD\Assignment\ESD-Assignment-1\assignment-3"
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # if PowerShell refuses: Set-ExecutionPolicy -Scope Process Bypass, then run it again
pip install grpcio protobuf aiohttp pyyaml requests python-docx

# 3. Choose the first Envoy config (Part A: only replica A) and start everything
python envoy/make_envoy.py --policy a_only
docker compose up -d --build --scale app=3

# 4. Wait about a minute (Elasticsearch is slow), then check
docker compose ps                       # 9 containers: 3 x app + envoy, prometheus, grafana, elasticsearch, kibana, filebeat
python scripts/setup_kibana.py          # one-time: creates the Kibana data view "a3-logs"
```

Check the replica names are what the commands below assume:

```powershell
docker ps --format "{{.Names}}"         # expect a3-app-1, a3-app-2, a3-app-3, a3-envoy-1, ...
```

Stop everything (and get your Assignment 2 setup back for the A2 video):

```powershell
docker compose down                     # add -v to also delete all stored data
docker start grafana filebeat friendly_ishizaka wizardly_noyce thirsty_moser practical_perlman
```

## 4. Smoke test

```powershell
curl.exe -i http://localhost:8080/healthz          # 200; header X-Replica-Id says which replica answered
curl.exe -s http://localhost:9901/clusters | Select-String health_flags
python consistency_check.py --check-worker         # needs a policy with all three replicas (see Part C)
```

## 5. The experiments

The Envoy config is **generated** so that only the thing under test changes:

```powershell
python envoy/make_envoy.py --policy <a_only|round_robin|weighted|least_request> [--grpc-mode tcp]
docker compose restart envoy
```

The load test is **fixed rate and non-blocking** (open loop): request *i* is sent at `i / rate` seconds
whether or not earlier requests have finished. No retries, no client-side circuit breaker.

```powershell
python loadtest.py --interface http --rate 50 --duration 30 --label mytest
python loadtest.py --interface grpc --rate 50 --duration 30 --label mytest
```

It prints: rate, requests sent, successes, failures, client p50/p95/p99 and which replica answered.
Results are saved in `results/<label>_<interface>.json`.

Test operations (read-only in effect): HTTP `GET /jobs/<id>` for one job; gRPC `SubmitJob` with one fixed
idempotency key (after the first call every call is a replay: it reads and writes nothing).

### Run them automatically

```powershell
python experiments.py list
python experiments.py run all           # about 12 minutes; or one at a time: python experiments.py run rr
python experiments.py summary           # the results table (also saved as results/summary.md)
```

| Scenario | Part | What changes | Expect |
|---|---|---|---|
| `baseline_a` | A | Envoy -> replica A only; B and C run but are not destinations | 100 / 0 / 0 |
| `rr` | C | A, B, C, equal weight, round robin | ~33 / 33 / 33 for HTTP **and** gRPC |
| `grpc_trap` | C | gRPC listener as a plain TCP proxy (L4) | 100% of one connection's calls to ONE replica |
| `weighted` | D | weights 2:1:1 | ~50 / 25 / 25 |
| `rr_delay` | D | round robin, replica B +100 ms | 33% still go to slow B; p95 ~ 100 ms |
| `lr_delay` | D | least request, replica B +100 ms | B gets much less than 33%; mean latency falls |
| `failure` | D | stop B at t=15 s, start it at t=40 s (70 s run) | a few seconds of errors, then 2 replicas only, then 3 again |

### Doing the failure experiment by hand

```powershell
python envoy/make_envoy.py --policy round_robin ; docker compose restart envoy
# in window 1:
python loadtest.py --interface http --rate 50 --duration 70 --label failure_by_hand
# in window 2, about 15 s after window 1 starts:
docker stop a3-app-2          # B is stopped
# ... about 25 s later:
docker start a3-app-2         # B is back
# watch: Grafana "Envoy healthy endpoints per cluster" and http://localhost:9901/clusters
```

Health-check settings (also in `envoy/make_envoy.py`, flags `--hc-*`; HTTP cluster = `GET /healthz`, gRPC cluster = the
standard gRPC health protocol): every **2 s**,
timeout **1 s**, **unhealthy after 2** consecutive failures, **healthy after 2** consecutive successes.
So a dead replica is removed about 2 x 2 s = 4 s after it stops answering; it returns about 4 s after it
answers again. Client retries and circuit breakers are **off** (no retry policy; breaker limits are set so high they
cannot trigger).

### Delay on one replica

```powershell
docker exec a3-app-1 python set_delay.py B 100     # B waits 100 ms before answering test calls
docker exec a3-app-1 python set_delay.py clear
```

## 6. Evidence to collect (screenshots for the report)

Save them in `screenshots/` with these names and `python build_report.py` will place them in the report.

| File | What to capture | When |
|---|---|---|
| `01_targets.png` | http://localhost:9090/targets, all rows UP (3 app_http, 3 app_grpc, 1 envoy) | any time |
| `02_grafana_rr.png` | Grafana dashboard while `rr` runs (HTTP + gRPC rows) | during `rr` |
| `03_grafana_weighted.png` | Grafana during `weighted` | during `weighted` |
| `04_grafana_delay.png` | Grafana during `lr_delay` (B's latency and share) | during `lr_delay` |
| `05_grafana_failure.png` | Grafana during `failure`: healthy endpoints dropping to 2 and back | during `failure` |
| `06_kibana_http.png` | Kibana Discover, search `trace_id : "<id>"` for an HTTP call (2 events) | after `rr` |
| `07_kibana_grpc.png` | the same for a gRPC call | after `rr` |
| `08_envoy_clusters.png` | http://localhost:9901/clusters during the failure (B unhealthy) | during `failure` |

Log searches without clicking around:

```powershell
python scripts/log_search.py trace --interface http      # Envoy event + replica event for one request
python scripts/log_search.py trace --interface grpc
```

The distribution check ("one distribution checked against the Envoy access logs"): run a short round-robin test,
wait for Filebeat, then compare what the client saw with what Envoy logged. Nothing else may send traffic in between,
because `distribution` counts every Envoy event of the last 2 minutes. The output goes to `results/distribution.txt`,
which the report prints.

```powershell
python envoy/make_envoy.py --policy round_robin; docker compose restart envoy; Start-Sleep 15
$o = "results\distribution.txt"
"Client side (loadtest.py, who answered):" | Out-File $o -Encoding utf8
python loadtest.py --interface http --rate 20 --duration 15 --label dist_check --out-dir $env:TEMP | Select-String "served by" | Out-File $o -Append -Encoding utf8
python loadtest.py --interface grpc --rate 20 --duration 15 --label dist_check --out-dir $env:TEMP | Select-String "served by" | Out-File $o -Append -Encoding utf8
Start-Sleep 30
"Envoy access log in Elasticsearch (log_search.py distribution):" | Out-File $o -Append -Encoding utf8
python scripts/log_search.py distribution --minutes 2 | Out-File $o -Append -Encoding utf8
Get-Content $o
```

## 7. What is shared and what is not

| State | Shared across replicas? | How | What breaks if it were per replica |
|---|---|---|---|
| Jobs | **Shared** | one SQLite file on a Docker volume (`/data/jobs.db`) | a job created on A could not be read from B (404 depending on the route) |
| Idempotency keys | **Shared** | same database, checked again inside a write transaction | the same key sent to A and then B would create two jobs: duplicates |
| Rate-limit counters | **Shared** (changed from A2) | rows in the same database | each replica would allow 5 per minute, so the real limit would be up to 15 and a client would see random 429s |
| Background worker queue | **Shared**, with an atomic claim | `UPDATE ... WHERE status='pending'` succeeds for one replica only | every replica would process every job: three invoices per job |
| Invoice PDFs | **Shared** volume | `/data/invoices` | a PDF made on A could not be found via B |
| Prometheus metrics | **Per replica** (on purpose) | each replica counts its own traffic; Prometheus adds the `replica` label | n/a: this is what makes per-replica graphs possible |
| Chaos switches (`/chaos`) | Per replica | in-memory | only affect the replica that received the call |
| Logs | Per replica file, one search | `app-A.log` ... shipped to one index | n/a |

Limits of this design (worth saying out loud): SQLite on one volume is fine for this course, but a real system
would use a network database (e.g. PostgreSQL) and a shared rate-limit store (e.g. Redis). The rate limiter
keys on the last `X-Forwarded-For` entry, because every request reaches the replicas from Envoy's address.

## 8. How the trace is followed

Envoy creates `x-request-id` for every request. The replica writes it as `trace_id` in its own log line, and Envoy
writes it in its access log together with `replica` (the replica sets a response header `X-Replica-ID` that
Envoy logs). So `trace_id : "<id>"` in Kibana returns the Envoy event **and** the replica's event.
Metrics never contain ids: the only labels are `replica` (3 values), HTTP method, route template, status, gRPC method and code.

## 9. Files

| Path | What it is |
|---|---|
| `docker-compose.yml`, `Dockerfile` | the stack (3 replicas + Envoy + Prometheus + Grafana + Elasticsearch + Kibana + Filebeat) |
| `app/` | the A2 service with the A3 changes (`obs.py` = replica id + logging + trace id; `job_store.py` = shared state) |
| `envoy/make_envoy.py`, `envoy/envoy.yaml` | Envoy config generator and the currently selected config |
| `prometheus/prometheus.yml` | scrape A, B, C and Envoy directly |
| `grafana/` | provisioning, `make_dashboard.py`, `dashboards/a3-load-balancing.json` (the exported dashboard) |
| `filebeat/filebeat.yml` | ships app logs and Envoy access logs to Elasticsearch |
| `loadtest.py` | fixed-rate, non-blocking test client |
| `experiments.py` | runs all scenarios and builds the summary table |
| `consistency_check.py` | proves idempotency, rate limit, visibility and single worker across replicas |
| `scripts/` | `setup_kibana.py`, `log_search.py` |
| `build_report.py` | builds the report (Word) from `results/` and `screenshots/` |
| `docs/` | the architecture figure and the script that draws it |

## 10. Troubleshooting

* **`port is already allocated`**: an Assignment 2 container still runs. Run the `docker stop ...` line from section 3.
* **Elasticsearch keeps restarting**: Docker Desktop needs more memory (Settings > Resources > 4 GB or more).
* **Grafana panels empty**: send traffic first; rates need a minute of data. Check http://localhost:9090/targets.
* **`loadtest.py` says 503 / UNAVAILABLE for everything**: no healthy endpoints. Check `docker compose ps` and
  `curl.exe -s http://localhost:9901/clusters`. After `docker compose restart envoy` wait ~10 s.
* **Kibana shows nothing**: run `python scripts/setup_kibana.py`, set the time range to "Last 15 minutes", and make sure
  Filebeat runs: `docker compose logs filebeat --tail 20`.
* **Replica IDs show container ids instead of A/B/C**: the replica could not match its IP to `a3-app-1..3`.
  Check names with `docker ps --format "{{.Names}}"`; they must be exactly `a3-app-1`, `a3-app-2`, `a3-app-3`.
* **Kibana shows only replica events, no Envoy events**: Elasticsearch rejects an Envoy event that has a field
  Filebeat's template already maps differently (`docker logs a3-filebeat-1` shows `Cannot index event (status=400)`).
  The Envoy log therefore calls the HTTP/gRPC field `iface`, not `interface` (which Filebeat maps as an object).
