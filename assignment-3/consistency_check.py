#!/usr/bin/env python3
"""
Proves that three replicas behave like ONE service (Part A: "business rules and
data are consistent across replicas, and duplicate prevention still works").

    python consistency_check.py                       # Envoy on localhost:8080 / :8081
    python consistency_check.py --check-worker        # also prove a job is processed exactly once

Needs the stack running with the round_robin (or weighted) Envoy config, so
requests really are spread over A, B and C.

Checks
  1. Idempotency across replicas : 30 concurrent POSTs with the SAME Idempotency-Key
                                   -> exactly ONE job id, one 201, the rest 200 replays
  2. Same for gRPC               : 30 concurrent SubmitJob calls, same key -> one job id
  3. Cross-replica visibility    : a job created via one replica is found by all three
  4. Shared rate limit           : 8 POSTs from one client -> 5 accepted, 3 get 429,
                                   whichever replica receives them
  5. (--check-worker) Worker claim: one new job is picked up by exactly one replica
"""
import argparse
import os
import subprocess
import sys
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import grpc
import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "app"))
import job_service_pb2 as pb            # noqa: E402
import job_service_pb2_grpc as pb_grpc  # noqa: E402

ITEMS = [{"name": "Consistency Item", "qty": 1, "price": 2}]
results = []


def check(name, ok, detail):
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--http-url", default="http://localhost:8080")
    ap.add_argument("--grpc-target", default="localhost:8081")
    ap.add_argument("--check-worker", action="store_true")
    ap.add_argument("--worker-container", default="a3-app-1", help="a container that mounts the shared /logs volume")
    ap.add_argument("--log-glob", help="local-run only: glob of the replicas' log files instead of docker exec")
    args = ap.parse_args()
    http = args.http_url.rstrip("/")
    skip = {"X-Skip-Rate-Limit": "true"}
    body = {"customer": "Consistency Test", "items": ITEMS}

    # 1. idempotency over HTTP
    key = f"a3-consistency-{uuid.uuid4()}"
    def post(_):
        r = requests.post(f"{http}/jobs", json=body, headers={**skip, "Idempotency-Key": key}, timeout=10)
        return r.status_code, r.json().get("job_id"), r.headers.get("X-Replica-ID")
    with ThreadPoolExecutor(30) as pool:
        out = list(pool.map(post, range(30)))
    ids = {o[1] for o in out}
    codes = Counter(o[0] for o in out)
    check("HTTP idempotency", len(ids) == 1 and codes.get(201) == 1,
          f"{len(ids)} distinct job id(s); status codes {dict(codes)}; answered by {dict(Counter(o[2] for o in out))}")
    job_id = out[0][1]

    # 2. idempotency over gRPC
    stub = pb_grpc.JobServiceStub(grpc.insecure_channel(args.grpc_target))
    gkey = f"a3-consistency-grpc-{uuid.uuid4()}"
    req = pb.SubmitJobRequest(customer="Consistency Test", idempotency_key=gkey,
                              items=[pb.JobItem(name="Consistency Item", qty=1, price=2)])
    def call(_):
        resp, c = stub.SubmitJob.with_call(req, timeout=10)
        return resp.job_id, resp.idempotent_replayed, dict(c.initial_metadata()).get("x-replica-id")
    with ThreadPoolExecutor(30) as pool:
        gout = list(pool.map(call, range(30)))
    check("gRPC idempotency", len({o[0] for o in gout}) == 1 and sum(1 for o in gout if not o[1]) == 1,
          f"{len({o[0] for o in gout})} distinct job id(s); {sum(1 for o in gout if not o[1])} creation(s), "
          f"{sum(1 for o in gout if o[1])} replay(s); answered by {dict(Counter(o[2] for o in gout))}")

    # 3. a job created through one replica is visible through all
    seen = Counter()
    found = 0
    for _ in range(30):
        r = requests.get(f"{http}/jobs/{job_id}", timeout=10)
        seen[r.headers.get("X-Replica-ID")] += 1
        found += r.status_code == 200
    check("cross-replica visibility", found == 30 and len(seen) >= 2,
          f"30/30 reads found the job; served by {dict(seen)}")

    # 4. rate limit is global, not per replica
    statuses, who = [], []
    for _ in range(8):
        r = requests.post(f"{http}/jobs", json={"customer": "Rate", "items": []}, timeout=10)  # invalid body: 400 if allowed
        statuses.append(r.status_code)
        who.append(r.headers.get("X-Replica-ID"))
    allowed = sum(1 for s in statuses if s != 429)
    check("shared rate limit", allowed == 5 and statuses.count(429) == 3,
          f"statuses {statuses} from replicas {who} (limit is 5 per 60 s in TOTAL; "
          f"if you re-run within 60 s the earlier calls still count)")

    # 5. a job is processed by exactly one worker
    if args.check_worker:
        r = requests.post(f"{http}/jobs", json=body, headers=skip, timeout=10)
        wid = r.json()["job_id"]
        print("waiting 14 s for a worker to start the job ...")
        time.sleep(14)
        if args.log_glob:
            cmd = f"grep -h {wid} {args.log_glob} || true"
        else:
            cmd = f'docker exec {args.worker_container} sh -c "grep -h {wid} /logs/app-*.log || true"'
        text = subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout
        started = [l for l in text.splitlines() if '"job_started"' in l]
        replicas = {l.split('"replica": "')[1].split('"')[0] for l in started if '"replica": "' in l}
        check("worker claim", len(started) == 1,
              f"'job_started' logged {len(started)} time(s), by replica(s) {sorted(replicas)}")

    print("\nALL CHECKS PASSED" if all(results) else "\nSOME CHECKS FAILED")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
