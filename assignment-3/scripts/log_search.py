#!/usr/bin/env python3
"""
Searches the logs in Elasticsearch for the two things Part B asks for.

  python scripts/log_search.py trace --interface http     # one search -> Envoy event + replica event
  python scripts/log_search.py trace --interface grpc
  python scripts/log_search.py trace --trace-id <id>      # same, for a trace id you already have
  python scripts/log_search.py distribution --minutes 10  # Envoy access-log count per replica

`trace` first takes a recent Envoy access-log event for the interface, then runs ONE search on its
trace_id over all indices; the answer contains the Envoy event AND the replica's own event.
That single search is also what you type in Kibana (Discover, data view a3-logs):

      trace_id : "<the id>"
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

ES = "http://localhost:9200"


def es(path, body=None):
    req = urllib.request.Request(f"{ES}{path}", data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{e.code}: {e.read().decode()[:400]}")
    except OSError as e:
        sys.exit(f"cannot reach Elasticsearch at {ES} ({e})")


def match(field, value):
    # match_phrase works whether the field was mapped as keyword or as analysed text
    return {"match_phrase": {field: value}}


def show(hit):
    s = hit["_source"]
    keep = ["log_source", "app_service", "iface", "trace_id", "replica", "method", "path", "endpoint",
            "response_code", "status", "grpc_status", "grpc_code", "duration_ms", "upstream_host", "event_type", "message"]
    return {k: s[k] for k in keep if k in s}


def cmd_trace(a):
    tid = a.trace_id
    if not tid:
        q = {"size": 1, "sort": [{"@timestamp": "desc"}],
             "query": {"bool": {"filter": [match("log_source", "envoy"), match("iface", a.interface),
                                          {"term": {"response_code": 200}}]}}}
        hits = es("/a3-logs-*/_search", q)["hits"]["hits"]
        if not hits:
            sys.exit("no Envoy events found yet - send some traffic and wait ~10 s for Filebeat")
        tid = hits[0]["_source"]["trace_id"]
    result = es("/a3-logs-*/_search", {"size": 10, "sort": [{"@timestamp": "asc"}], "query": match("trace_id", tid)})
    hits = result["hits"]["hits"]
    print(f"search: trace_id : \"{tid}\"   -> {len(hits)} event(s)\n")
    for h in hits:
        print(json.dumps(show(h), indent=2))
    out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "results")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, f"trace_{a.interface}.json"), "w") as f:   # used by build_report.py
        json.dump({"search": f'trace_id : "{tid}"', "events": [show(h) for h in hits]}, f, indent=2)
    sources = {h["_source"].get("log_source") for h in hits}
    print("\nJOINED: both the Envoy event and the replica event were returned." if {"envoy", "app"} <= sources
          else "\nOnly one side found yet - Filebeat ships every few seconds; run again in 10 s.")


def cmd_distribution(a):
    for interface in ("http", "grpc"):
        q = {"size": 0, "query": {"bool": {"filter": [match("log_source", "envoy"), match("iface", interface),
                                                     {"range": {"@timestamp": {"gte": f"now-{a.minutes}m"}}}]}}}
        for field in ("replica", "replica.keyword"):
            q["aggs"] = {"by_replica": {"terms": {"field": field, "size": 10}}}
            try:
                res = es("/a3-logs-*/_search", q)
                break
            except RuntimeError:
                continue
        buckets = res["aggregations"]["by_replica"]["buckets"]
        total = sum(b["doc_count"] for b in buckets) or 1
        print(f"{interface.upper():5s} Envoy access log, last {a.minutes} min: " +
              "   ".join(f"{b['key']}: {b['doc_count']} ({100 * b['doc_count'] / total:.1f}%)" for b in buckets) +
              f"   total {total}")


ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
sub = ap.add_subparsers(dest="cmd", required=True)
t = sub.add_parser("trace")
t.add_argument("--interface", choices=["http", "grpc"], default="http")
t.add_argument("--trace-id")
t.set_defaults(fn=cmd_trace)
d = sub.add_parser("distribution")
d.add_argument("--minutes", type=int, default=10)
d.set_defaults(fn=cmd_distribution)
args = ap.parse_args()
args.fn(args)
