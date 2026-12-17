#!/usr/bin/env python3
"""
Builds the Assignment 3 Grafana dashboard (dashboards/a3-load-balancing.json).

    python make_dashboard.py

Why a script: 20 panels of JSON are error-prone by hand, and generating them lets
every panel use the same window and the same replica label.

Every rate and quantile uses a 1 MINUTE window ([1m]) -- stated in each panel title.
Scrape interval is 5 s, so a 1 m window holds 12 samples: smooth enough to read,
short enough to show a failure within a minute.
Metrics carry the `replica` label (A/B/C) that Prometheus attaches per scrape target.
"""
import json
import os

DS = {"type": "prometheus", "uid": "prometheus"}
W = "1m"
_id = [0]
panels = []


def next_id():
    _id[0] += 1
    return _id[0]


def row(title, y):
    panels.append({"id": next_id(), "type": "row", "title": title, "collapsed": False,
                   "gridPos": {"h": 1, "w": 24, "x": 0, "y": y}, "panels": []})


def ts(title, exprs, x, y, unit="short", w=8, h=8, stack=False, desc="", minv=None, maxv=None):
    """exprs: list of (promql, legend)."""
    custom = {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 12 if stack else 0, "showPoints": "never",
              "stacking": {"mode": "normal" if stack else "none", "group": "A"}}
    defaults = {"unit": unit, "custom": custom}
    if minv is not None:
        defaults["min"] = minv
    if maxv is not None:
        defaults["max"] = maxv
    panels.append({
        "id": next_id(), "type": "timeseries", "title": title, "description": desc, "datasource": DS,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {"legend": {"displayMode": "table", "placement": "bottom", "calcs": ["lastNotNull", "max"]},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
        "targets": [{"refId": chr(65 + i), "datasource": DS, "expr": e, "legendFormat": l, "editorMode": "code"}
                    for i, (e, l) in enumerate(exprs)],
    })


def interface_row(name, y, req_total, dur_bucket, inflight, err_selector, err_label):
    row(f"{name}: per replica (A, B, C)", y)
    y += 1
    ts(f"{name} request rate per replica (req/s, {W} rate)",
       [(f"sum by (replica) (rate({req_total}[{W}]))", "{{replica}}")], 0, y, "reqps",
       desc="Requests per second handled by each replica, measured by the replica itself.")
    ts(f"{name} share of total traffic per replica (%, {W} rate)",
       [(f"100 * sum by (replica) (rate({req_total}[{W}])) / scalar(sum(rate({req_total}[{W}])))", "{{replica}}")],
       8, y, "percent", minv=0, maxv=100,
       desc="Each replica's rate divided by the total rate. Round robin -> about 33 % each; weighted 2:1:1 -> 50/25/25.")
    ts(f"{name} active requests per replica (in flight now)",
       [(f"sum by (replica) ({inflight})", "{{replica}}")], 16, y, "short",
       desc="Requests being handled right now (about rate x latency, Little's law). A slow replica shows a higher value.")
    y += 8
    ts(f"{name} latency p50 per replica ({W} window)",
       [(f"histogram_quantile(0.5, sum by (le, replica) (rate({dur_bucket}[{W}])))", "{{replica}}")], 0, y, "s",
       desc="Server-side time inside the replica (excludes Envoy and the network).")
    ts(f"{name} latency p95 per replica ({W} window)",
       [(f"histogram_quantile(0.95, sum by (le, replica) (rate({dur_bucket}[{W}])))", "{{replica}}")], 8, y, "s",
       desc="95th percentile over the last minute, per replica.")
    ts(f"{name} errors by {err_label} per replica (req/s, {W} rate)",
       [(f"sum by (replica, {err_label}) (rate({err_selector}[{W}]))", "{{replica}} {{" + err_label + "}}")],
       16, y, "reqps", stack=True,
       desc="Non-success responses only, split by status. Empty = no errors.")
    return y + 8


row_y = 0
y = interface_row("HTTP", row_y, "http_requests_total", "http_request_duration_seconds_bucket",
                  "http_requests_in_flight", 'http_requests_total{status=~"4..|5.."}', "status")
y = interface_row("gRPC", y, "grpc_requests_total", "grpc_request_duration_seconds_bucket",
                  "grpc_requests_in_flight", 'grpc_requests_total{code!="OK"}', "code")

row("Envoy (scraped directly from Envoy's admin port)", y)
y += 1
CL = 'envoy_cluster_name=~"http_backend|grpc_backend"'
ts(f"Envoy requests sent upstream per cluster (req/s, {W} rate)",
   [(f"sum by (envoy_cluster_name) (rate(envoy_cluster_upstream_rq_total{{{CL}}}[{W}]))", "{{envoy_cluster_name}}")],
   0, y, "reqps", desc="What Envoy forwarded to the replicas, per interface (HTTP cluster / gRPC cluster).")
ts("Envoy healthy endpoints per cluster",
   [(f"envoy_cluster_membership_healthy{{{CL}}}", "{{envoy_cluster_name}} healthy"),
    (f"envoy_cluster_membership_total{{{CL}}}", "{{envoy_cluster_name}} total")],
   8, y, "short", desc="Drops when a replica fails its active health checks (or disappears) and rises again on recovery.")
ts(f"Envoy upstream 5xx and connect failures per cluster (/s, {W} rate)",
   [(f'sum by (envoy_cluster_name) (rate(envoy_cluster_upstream_rq_xx{{envoy_response_code_class="5",{CL}}}[{W}]))', "{{envoy_cluster_name}} 5xx"),
    (f"sum by (envoy_cluster_name) (rate(envoy_cluster_upstream_cx_connect_fail{{{CL}}}[{W}]))", "{{envoy_cluster_name}} connect fail")],
   16, y, "ops", desc="Failed requests during the failure experiment, until health checking removes the dead replica.")
y += 8
ts("Envoy upstream connections opened (total) per cluster",
   [(f"envoy_cluster_upstream_cx_total{{{CL}}}", "{{envoy_cluster_name}} total opened"),
    (f"envoy_cluster_upstream_cx_active{{{CL}}}", "{{envoy_cluster_name}} active")],
   0, y, "short", desc="gRPC trap check: with the L4 (tcp) listener one client connection = one upstream connection, so the gRPC curve stays flat while calls keep arriving.")
ts(f"Envoy health check failures per cluster (count in last {W})",
   [(f"sum by (envoy_cluster_name) (increase(envoy_cluster_health_check_failure{{{CL}}}[{W}]))", "{{envoy_cluster_name}}")],
   8, y, "short", desc="Failed active health checks. Settings: interval 2 s, timeout 1 s, unhealthy after 2 failures, healthy after 2 successes.")
ts(f"Envoy upstream latency p95 per cluster ({W} window)",
   [(f"histogram_quantile(0.95, sum by (le, envoy_cluster_name) (rate(envoy_cluster_upstream_rq_time_bucket{{{CL}}}[{W}])))", "{{envoy_cluster_name}}")],
   16, y, "ms", desc="Upstream request time as Envoy sees it (includes the hop to the replica).")

dashboard = {
    "uid": "a3-load-balancing", "title": "A3 - Load balancing and observability",
    "tags": ["esd", "assignment3"], "timezone": "browser", "schemaVersion": 39, "version": 1,
    "refresh": "5s", "time": {"from": "now-15m", "to": "now"}, "editable": True,
    "panels": panels, "templating": {"list": []}, "annotations": {"list": []},
}

out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboards", "a3-load-balancing.json")
os.makedirs(os.path.dirname(out), exist_ok=True)
with open(out, "w") as f:
    json.dump(dashboard, f, indent=2)
print(f"wrote {out} with {len(panels)} panels")
