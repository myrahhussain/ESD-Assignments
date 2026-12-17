#!/usr/bin/env python3
"""
Fixed-rate, NON-BLOCKING (open-loop) load test client for Assignment 3.

    python loadtest.py --interface http --rate 50 --duration 30 --label rr
    python loadtest.py --interface grpc --rate 50 --duration 30 --label rr

Open loop means: request number i is sent at start + i/rate no matter how the
earlier requests are doing. If a replica gets slow, requests pile up (the
latency and in-flight count show it) instead of the client quietly slowing down
to match -- which is what a closed-loop client (send, wait, send...) would do
and would hide exactly the effect we want to measure.

Test operations (both read-only in effect, so the load never changes data):
  HTTP  GET /jobs/<id> for one job that is created once at start-up
  gRPC  SubmitJob with ONE fixed Idempotency-Key -> after the first call every
        call is an idempotent REPLAY: it only looks the key up and writes nothing

For every request it records success/failure, client-side latency and WHICH
replica answered (X-Replica-ID header / x-replica-id metadata), then prints a
summary and saves a JSON file under results/.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from collections import Counter

import aiohttp
import grpc
from grpc import aio as grpc_aio

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "app"))
import job_service_pb2 as pb            # noqa: E402
import job_service_pb2_grpc as pb_grpc  # noqa: E402

JOB_KEY = "a3-loadtest-http-job"
GRPC_KEY = "a3-loadtest-grpc-job"
ITEMS = [{"name": "Load Test Item", "qty": 1, "price": 1}]


def percentile(sorted_values, p):
    if not sorted_values:
        return float("nan")
    k = (len(sorted_values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (k - lo)


class Recorder:
    def __init__(self):
        self.rows = []  # (second, ok, latency_s, replica, failure_kind)

    def add(self, second, ok, latency, replica, kind):
        self.rows.append((second, ok, latency, replica, kind))


async def run_http(args, rec, t0_holder):
    url = args.http_url.rstrip("/")
    timeout = aiohttp.ClientTimeout(total=args.timeout)
    connector = aiohttp.TCPConnector(limit=0)  # never queue requests inside the client
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        # one-time setup: a job to read (idempotent, so repeated runs reuse the same one)
        async with session.post(f"{url}/jobs", json={"customer": "Load Test", "items": ITEMS},
                                headers={"Idempotency-Key": JOB_KEY, "X-Skip-Rate-Limit": "true"}) as r:
            body = await r.json()
            if r.status not in (200, 201):
                sys.exit(f"setup failed: POST /jobs -> {r.status} {body}")
            job_id = body["job_id"]
        print(f"setup: reading job {job_id} via {url}", flush=True)

        async def one(i, scheduled):
            sent = time.perf_counter()
            t0 = t0_holder[0]
            second = int(sent - t0)
            try:
                async with session.get(f"{url}/jobs/{job_id}") as resp:
                    await resp.read()
                    lat = time.perf_counter() - sent
                    replica = resp.headers.get("X-Replica-ID", "?")
                    if resp.status == 200:
                        rec.add(second, True, lat, replica, None)
                    else:
                        rec.add(second, False, lat, replica, f"HTTP {resp.status}")
            except asyncio.TimeoutError:
                rec.add(second, False, time.perf_counter() - sent, "?", "timeout")
            except aiohttp.ClientError as exc:
                rec.add(second, False, time.perf_counter() - sent, "?", type(exc).__name__)
            return sent - scheduled

        return await schedule(args, one, t0_holder)


async def run_grpc(args, rec, t0_holder):
    # use_local_subchannel_pool: without it, gRPC would silently share ONE TCP connection between
    # all channels in this process, and --grpc-channels N would not open N connections.
    options = [("grpc.use_local_subchannel_pool", 1)]
    channels = [grpc_aio.insecure_channel(args.grpc_target, options=options) for _ in range(args.grpc_channels)]
    stubs = [pb_grpc.JobServiceStub(c) for c in channels]
    request = pb.SubmitJobRequest(
        customer="Load Test",
        items=[pb.JobItem(name=i["name"], qty=i["qty"], price=i["price"]) for i in ITEMS],
        idempotency_key=GRPC_KEY,
    )
    try:
        first = await stubs[0].SubmitJob(request, timeout=args.timeout)
    except grpc.RpcError as exc:
        sys.exit(f"setup failed: SubmitJob -> {exc.code().name}: {exc.details()}")
    print(f"setup: replaying key {GRPC_KEY} (job {first.job_id}) via {args.grpc_target}, "
          f"{args.grpc_channels} channel(s)", flush=True)

    async def one(i, scheduled):
        stub = stubs[i % len(stubs)]
        sent = time.perf_counter()
        second = int(sent - t0_holder[0])
        call = stub.SubmitJob(request, timeout=args.timeout)
        try:
            await call
            md = dict(await call.initial_metadata())
            rec.add(second, True, time.perf_counter() - sent, md.get("x-replica-id", "?"), None)
        except grpc.RpcError as exc:
            try:
                md = dict(await call.initial_metadata() or [])
            except Exception:  # noqa: BLE001
                md = {}
            rec.add(second, False, time.perf_counter() - sent, md.get("x-replica-id", "?"), exc.code().name)
        return sent - scheduled

    try:
        return await schedule(args, one, t0_holder)
    finally:
        for c in channels:
            await c.close()


async def schedule(args, one, t0_holder):
    """The open-loop part: fire request i at t0 + i/rate and NEVER await its result here."""
    total = int(args.rate * args.duration)
    loop = asyncio.get_running_loop()
    tasks = []
    t0 = time.perf_counter() + 0.2
    t0_holder[0] = t0
    for i in range(total):
        scheduled = t0 + i / args.rate
        delay = scheduled - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(loop.create_task(one(i, scheduled)))
    lags = await asyncio.gather(*tasks)
    return total, max(lags) if lags else 0.0


def summarise(args, rec, total, max_lag, elapsed):
    ok_rows = [r for r in rec.rows if r[1]]
    fail_rows = [r for r in rec.rows if not r[1]]
    lat_ms = sorted(r[2] * 1000 for r in rec.rows)
    ok_lat_ms = sorted(r[2] * 1000 for r in ok_rows)
    replicas = Counter(r[3] for r in rec.rows if r[1])
    total_ok = sum(replicas.values()) or 1
    timeline = {}
    for sec, ok, *_ in rec.rows:
        t = timeline.setdefault(sec, {"sent": 0, "ok": 0, "failed": 0})
        t["sent"] += 1
        t["ok" if ok else "failed"] += 1

    result = {
        "label": args.label, "interface": args.interface,
        "target_rate_per_s": args.rate, "duration_s": args.duration,
        "requests_sent": len(rec.rows), "successes": len(ok_rows), "failures": len(fail_rows),
        "failure_kinds": dict(Counter(r[4] for r in fail_rows)),
        "achieved_send_rate_per_s": round(len(rec.rows) / elapsed, 2),
        "max_send_lag_ms": round(max_lag * 1000, 2),
        "client_latency_ms_all": {"mean": round(sum(lat_ms) / len(lat_ms), 2) if lat_ms else None,
                                  "p50": round(percentile(lat_ms, .5), 2), "p90": round(percentile(lat_ms, .9), 2), "p95": round(percentile(lat_ms, .95), 2),
                                  "p99": round(percentile(lat_ms, .99), 2), "max": round(lat_ms[-1], 2) if lat_ms else None},
        "client_latency_ms_success": {"p50": round(percentile(ok_lat_ms, .5), 2), "p95": round(percentile(ok_lat_ms, .95), 2)},
        "per_replica_successes": dict(sorted(replicas.items())),
        "per_replica_share_pct": {k: round(100 * v / total_ok, 1) for k, v in sorted(replicas.items())},
        "timeline_per_second": {str(k): v for k, v in sorted(timeline.items())},
        "grpc_channels": args.grpc_channels if args.interface == "grpc" else None,
    }
    return result


def print_summary(res):
    print()
    print(f"== {res['label']} | {res['interface'].upper()} | target {res['target_rate_per_s']} req/s x {res['duration_s']} s ==")
    print(f"requests sent : {res['requests_sent']}   successes: {res['successes']}   failures: {res['failures']}"
          + (f"   {res['failure_kinds']}" if res["failures"] else ""))
    print(f"send rate     : {res['achieved_send_rate_per_s']}/s achieved   (worst send lag {res['max_send_lag_ms']} ms -> open loop held)")
    l = res["client_latency_ms_all"]
    print(f"client latency: mean {l['mean']} ms   p50 {l['p50']} ms   p90 {l['p90']} ms   p95 {l['p95']} ms   p99 {l['p99']} ms   max {l['max']} ms")
    print("served by     : " + "   ".join(f"{k}: {v} ({res['per_replica_share_pct'][k]}%)"
                                          for k, v in res["per_replica_successes"].items()))
    bad = {s: t for s, t in res["timeline_per_second"].items() if t["failed"]}
    if bad:
        print("failures by second since start: " + ", ".join(f"{s}s:{t['failed']}" for s, t in bad.items()))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--interface", choices=["http", "grpc"], required=True)
    p.add_argument("--rate", type=float, default=50, help="requests per second (fixed)")
    p.add_argument("--duration", type=float, default=30, help="seconds")
    p.add_argument("--label", default="run", help="name of this experiment, used in the result file name")
    p.add_argument("--http-url", default="http://localhost:8080")
    p.add_argument("--grpc-target", default="localhost:8081")
    p.add_argument("--grpc-channels", type=int, default=1,
                   help="gRPC connections to open. 1 = every call shares ONE connection (shows the L4 trap)")
    p.add_argument("--timeout", type=float, default=5, help="per-request timeout in seconds; NO retries are ever made")
    p.add_argument("--out-dir", default="results")
    args = p.parse_args()

    rec = Recorder()
    t0_holder = [0.0]
    runner = run_http if args.interface == "http" else run_grpc
    start = time.perf_counter()
    total, max_lag = asyncio.run(runner(args, rec, t0_holder))
    elapsed = time.perf_counter() - t0_holder[0]
    res = summarise(args, rec, total, max_lag, max(elapsed, 1e-9))
    print_summary(res)

    os.makedirs(args.out_dir, exist_ok=True)
    path = os.path.join(args.out_dir, f"{args.label}_{args.interface}.json")
    with open(path, "w") as f:
        json.dump(res, f, indent=2)
    print(f"saved {path}")


if __name__ == "__main__":
    main()
