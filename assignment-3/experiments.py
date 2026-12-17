#!/usr/bin/env python3
"""
Runs the Assignment 3 experiments for you, one after the other, and saves the numbers.

    python experiments.py list                    # show the scenarios
    python experiments.py run baseline_a          # run one scenario (HTTP then gRPC)
    python experiments.py run all                 # run everything (about 12 minutes)
    python experiments.py summary                 # print the results table (reads results/*.json)

Each scenario:  generate the Envoy config for it -> restart Envoy -> wait until the
endpoints are healthy -> run the fixed-rate load test (HTTP, then gRPC) -> save results/<scenario>_<interface>.json.
Watch Grafana (http://localhost:3000) while it runs: that is where the screenshots come from.

Scenarios
  baseline_a     Part A  Envoy -> replica A only (B and C run but are not destinations)
  rr             Part C  round robin, equal weights  (expect ~33 / 33 / 33)
  grpc_trap      Part C  gRPC through an L4 tcp_proxy listener: one connection -> one replica
  weighted       Part D  weights 2:1:1               (expect  50 / 25 / 25)
  rr_delay       Part D  round robin, replica B +DELAY ms
  lr_delay       Part D  least request, replica B +DELAY ms (same delay)
  failure        Part D  round robin; stop B mid-run, restart it later; active health checks decide
"""
import argparse
import glob
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
RESULTS = os.path.join(HERE, "results")

SCENARIOS = {
    "baseline_a": dict(policy="a_only", interfaces=["http", "grpc"]),
    "rr":         dict(policy="round_robin", interfaces=["http", "grpc"]),
    "grpc_trap":  dict(policy="round_robin", grpc_mode="tcp", interfaces=["grpc"]),
    "weighted":   dict(policy="weighted", interfaces=["http", "grpc"]),
    "rr_delay":   dict(policy="round_robin", delay_b=True, interfaces=["http", "grpc"]),
    "lr_delay":   dict(policy="least_request", delay_b=True, interfaces=["http", "grpc"]),
    "failure":    dict(policy="round_robin", failure=True, interfaces=["http", "grpc"]),
}
ORDER = ["baseline_a", "rr", "grpc_trap", "weighted", "rr_delay", "lr_delay", "failure"]


class DockerBackend:
    """Everything that touches the running stack. (A different backend is used by the smoke test.)"""
    admin = "http://localhost:9901"
    http_url = "http://localhost:8080"
    grpc_target = "localhost:8081"
    envoy_yaml = os.path.join(HERE, "envoy", "envoy.yaml")

    def sh(self, cmd):
        return subprocess.run(cmd, shell=True, capture_output=True, text=True)

    def make_envoy(self, policy, grpc_mode="http2"):
        subprocess.run([PY, os.path.join(HERE, "envoy", "make_envoy.py"), "--policy", policy,
                        "--grpc-mode", grpc_mode, "--out", self.envoy_yaml], check=True)

    def restart_envoy(self):
        r = self.sh(f'docker compose -f "{os.path.join(HERE, "docker-compose.yml")}" restart envoy')
        if r.returncode:
            sys.exit(f"docker compose restart envoy failed:\n{r.stderr}")

    def set_delay(self, replica, ms):
        self.sh(f"docker exec a3-app-1 python set_delay.py {replica} {ms}")

    def clear_delay(self):
        self.sh("docker exec a3-app-1 python set_delay.py clear")

    def stop_b(self):
        self.sh("docker stop a3-app-2")

    def start_b(self):
        self.sh("docker start a3-app-2")


def admin_stats(backend, filt):
    try:
        with urllib.request.urlopen(f"{backend.admin}/stats?filter={filt}", timeout=2) as r:
            out = {}
            for line in r.read().decode().splitlines():
                k, _, v = line.partition(": ")
                out[k] = int(v)
            return out
    except Exception:  # noqa: BLE001
        return {}


def wait_healthy(backend, expected, timeout=90):
    """Wait until Envoy reports `expected` healthy endpoints in both clusters."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = admin_stats(backend, "membership_healthy")
        h = s.get("cluster.http_backend.membership_healthy")
        g = s.get("cluster.grpc_backend.membership_healthy")
        if h == expected and g == expected:
            return True
        time.sleep(1)
    print(f"WARNING: Envoy did not reach {expected} healthy endpoints in {timeout}s "
          f"(http={h}, grpc={g}); continuing anyway.")
    return False


def loadtest_cmd(backend, interface, label, rate, duration, channels=1):
    cmd = [PY, os.path.join(HERE, "loadtest.py"), "--interface", interface, "--rate", str(rate),
           "--duration", str(duration), "--label", label, "--out-dir", RESULTS,
           "--http-url", backend.http_url, "--grpc-target", backend.grpc_target]
    if interface == "grpc":
        cmd += ["--grpc-channels", str(channels)]
    return cmd


def run_scenario(backend, name, rate, duration, delay_ms):
    sc = SCENARIOS[name]
    print(f"\n######## scenario {name}: policy={sc['policy']} grpc_mode={sc.get('grpc_mode', 'http2')} ########", flush=True)
    backend.clear_delay()
    backend.make_envoy(sc["policy"], sc.get("grpc_mode", "http2"))
    backend.restart_envoy()
    expected = 1 if sc["policy"] == "a_only" else 3
    wait_healthy(backend, expected)
    time.sleep(3)
    if sc.get("delay_b"):
        backend.set_delay("B", delay_ms)
        print(f"replica B now adds {delay_ms} ms", flush=True)
        time.sleep(2)

    if sc.get("failure"):
        run_failure(backend, name, rate)
    else:
        for interface in sc["interfaces"]:
            subprocess.run(loadtest_cmd(backend, interface, name, rate, duration), check=False)
    backend.clear_delay()


def run_failure(backend, name, rate, total=70, stop_at=15, start_at=40):
    total = int(os.environ.get("FAIL_TOTAL", total)); stop_at = int(os.environ.get("FAIL_STOP", stop_at)); start_at = int(os.environ.get("FAIL_START", start_at))
    """Stop B at t=15 s, start it at t=40 s, under constant load on both interfaces.
    Meanwhile poll Envoy once a second: that gives the time-to-eject and time-to-recover."""
    procs = [subprocess.Popen(loadtest_cmd(backend, i, name, rate, total)) for i in ("http", "grpc")]
    t0 = time.time() + 1.5  # the load tests start sending ~1.7 s after launch
    timeline = []
    stop_flag = threading.Event()

    def poll():
        while not stop_flag.is_set():
            s = admin_stats(backend, "membership_healthy")
            timeline.append({"t": round(time.time() - t0, 1),
                             "http_healthy": s.get("cluster.http_backend.membership_healthy"),
                             "grpc_healthy": s.get("cluster.grpc_backend.membership_healthy")})
            time.sleep(1)
    th = threading.Thread(target=poll, daemon=True)
    th.start()

    time.sleep(max(0, t0 + stop_at - time.time()))
    t_stop = time.time() - t0
    print(f"[t={t_stop:.0f}s] docker stop a3-app-2", flush=True)
    backend.stop_b()
    time.sleep(max(0, t0 + start_at - time.time()))
    t_start = time.time() - t0
    print(f"[t={t_start:.0f}s] docker start a3-app-2", flush=True)
    backend.start_b()
    for p in procs:
        p.wait()
    stop_flag.set()
    th.join()

    ejected = next((x["t"] for x in timeline if x["t"] >= t_stop and (x["http_healthy"] or 3) < 3), None)
    back = next((x["t"] for x in timeline if x["t"] >= t_start and x["http_healthy"] == 3), None)
    summary = {"stop_at_s": round(t_stop, 1), "start_at_s": round(t_start, 1),
               "removed_from_rotation_at_s": ejected, "back_in_rotation_at_s": back,
               "seconds_to_remove": round(ejected - t_stop, 1) if ejected is not None else None,
               "seconds_to_recover": round(back - t_start, 1) if back is not None else None,
               "envoy_membership_timeline": timeline}
    os.makedirs(RESULTS, exist_ok=True)
    with open(os.path.join(RESULTS, f"{name}_envoy_timeline.json"), "w") as f:
        json.dump(summary, f, indent=2)
    print(f"B removed {summary['seconds_to_remove']} s after the stop, "
          f"back in rotation {summary['seconds_to_recover']} s after the restart", flush=True)


def summary_table():
    rows = []
    for path in sorted(glob.glob(os.path.join(RESULTS, "*_http.json")) + glob.glob(os.path.join(RESULTS, "*_grpc.json"))):
        r = json.load(open(path))
        share = r["per_replica_share_pct"]
        rows.append((r["label"], r["interface"], r["target_rate_per_s"], r["requests_sent"], r["successes"],
                     r["failures"], r["client_latency_ms_all"]["mean"], r["client_latency_ms_all"]["p95"],
                     share.get("A", 0), share.get("B", 0), share.get("C", 0)))
    rows.sort(key=lambda x: (ORDER.index(x[0]) if x[0] in ORDER else 99, x[1]))
    head = "| scenario | interface | rate/s | sent | ok | failed | client mean ms | client p95 ms | A % | B % | C % |"
    lines = [head, "|" + "---|" * 11]
    for r in rows:
        lines.append("| " + " | ".join(str(x) for x in r) + " |")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("summary")
    r = sub.add_parser("run")
    r.add_argument("scenario", choices=ORDER + ["all"])
    r.add_argument("--rate", type=float, default=50)
    r.add_argument("--duration", type=float, default=30)
    r.add_argument("--delay-ms", type=int, default=100, help="extra delay on replica B for rr_delay / lr_delay")
    args = ap.parse_args()

    if args.cmd == "list":
        for n in ORDER:
            print(f"{n:11s} {SCENARIOS[n]}")
    elif args.cmd == "summary":
        table = summary_table()
        print(table)
        with open(os.path.join(RESULTS, "summary.md"), "w") as f:
            f.write(table + "\n")
    else:
        backend = DockerBackend()
        for name in (ORDER if args.scenario == "all" else [args.scenario]):
            run_scenario(backend, name, args.rate, args.duration, args.delay_ms)
        print("\n" + summary_table())
        with open(os.path.join(RESULTS, "summary.md"), "w") as f:
            f.write(summary_table() + "\n")


if __name__ == "__main__":
    main()
