#!/usr/bin/env python3
"""One-time: creates the Kibana data view "a3-logs" (index pattern a3-logs-*) so Discover works.

    python scripts/setup_kibana.py
"""
import json
import sys
import urllib.error
import urllib.request

KIBANA = "http://localhost:5601"
body = {"data_view": {"title": "a3-logs-*", "name": "a3-logs", "timeFieldName": "@timestamp"}}
req = urllib.request.Request(f"{KIBANA}/api/data_views/data_view", data=json.dumps(body).encode(),
                             headers={"Content-Type": "application/json", "kbn-xsrf": "true"}, method="POST")
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        print("created data view:", json.load(r)["data_view"]["id"])
except urllib.error.HTTPError as e:
    text = e.read().decode()
    if e.code == 400 and "Duplicate" in text:
        print("data view already exists - nothing to do")
    else:
        sys.exit(f"Kibana answered {e.code}: {text[:300]}")
except OSError as e:
    sys.exit(f"cannot reach Kibana at {KIBANA} ({e}). It needs about a minute after `docker compose up`.")
print("Open http://localhost:5601/app/discover and pick the data view 'a3-logs'.")
