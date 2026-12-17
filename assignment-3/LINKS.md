# Links to open (after `docker compose up`)

| What | Address | Use it for |
|---|---|---|
| **Grafana dashboard** | http://localhost:3000/d/a3-load-balancing | The A3 dashboard (no login). Screenshots for the report. |
| **Prometheus targets** | http://localhost:9090/targets | Proves A, B, C and Envoy are scraped directly (all UP). |
| Prometheus graph | http://localhost:9090/graph | Try a query by hand. |
| **Kibana Discover** | http://localhost:5601/app/discover | Log search (data view `a3-logs`). |
| Elasticsearch | http://localhost:9200 | Raw search API (used by `scripts/log_search.py`). |
| **Envoy admin** | http://localhost:9901 | Endpoint health: `/clusters`, `/stats`, `/config_dump`. |
| Envoy metrics | http://localhost:9901/stats/prometheus | What Prometheus scrapes from Envoy. |
| App through Envoy (HTTP) | http://localhost:8080 | Postman / curl. Example: `http://localhost:8080/` |
| App through Envoy (gRPC) | localhost:8081 | `loadtest.py`, `consistency_check.py`. |

The replicas themselves (A = `a3-app-1`, B = `a3-app-2`, C = `a3-app-3`) are **not** published on your computer.
Only Envoy is reachable from outside. Prometheus reaches the replicas inside the Docker network.

Handy one-liners (PowerShell):

```powershell
curl.exe -i http://localhost:8080/healthz                     # which replica answered? see X-Replica-ID
curl.exe -s http://localhost:9901/clusters | Select-String health_flags   # A/B/C health as Envoy sees it
docker compose ps                                              # are all 7 services up?
docker compose logs envoy --tail 20                            # Envoy's own messages
```
