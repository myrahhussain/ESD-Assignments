#!/usr/bin/env python3
"""
Generates envoy.yaml for each experiment of Assignment 3.

    python make_envoy.py --policy a_only          # Part A: only replica A is a destination
    python make_envoy.py --policy round_robin     # Part C: A, B, C with equal weight
    python make_envoy.py --policy weighted        # Part D: 2:1:1
    python make_envoy.py --policy least_request   # Part D: least request
    python make_envoy.py --policy round_robin --grpc-mode tcp   # the gRPC trap (L4 proxy)

Then restart Envoy:  docker compose restart envoy

Why a generator instead of four YAML files: the four configs differ in a few
lines (which endpoints exist, their weights, the lb_policy), and a generator
guarantees everything else (listeners, health checks, logs) is identical, so a
difference in the results can only come from the thing being tested.

Design notes (also in the README / report):
  * Two listeners: :8080 for HTTP, :8081 for gRPC. Both use the HTTP connection
    manager, so Envoy routes PER REQUEST (per gRPC call). --grpc-mode tcp swaps
    the gRPC listener for a tcp_proxy: that routes once per CONNECTION and is the
    trap described in Part C.
  * Retries and circuit breakers are OFF (no retry_policy; breaker limits are
    set far above anything the tests reach), as the assignment requires.
  * Active health checks on every endpoint: HTTP GET /healthz for the HTTP cluster, the
    standard gRPC health protocol for the gRPC cluster.
  * JSON access logs to a file that Filebeat ships to Elasticsearch.
"""

import argparse
import os
import sys

import yaml

REPLICAS = [("A", "a3-app-1"), ("B", "a3-app-2"), ("C", "a3-app-3")]
POLICIES = {
    #  name            : (replicas used, weights,     envoy lb_policy)
    "a_only":          (["A"],           {"A": 1},                    "ROUND_ROBIN"),
    "round_robin":     (["A", "B", "C"], {"A": 1, "B": 1, "C": 1},    "ROUND_ROBIN"),
    "weighted":        (["A", "B", "C"], {"A": 2, "B": 1, "C": 1},    "ROUND_ROBIN"),  # weighted RR = RR + unequal weights
    "least_request":   (["A", "B", "C"], {"A": 1, "B": 1, "C": 1},    "LEAST_REQUEST"),
}

HCM = "type.googleapis.com/envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager"
ROUTER = "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router"
FILE_LOG = "type.googleapis.com/envoy.extensions.access_loggers.file.v3.FileAccessLog"
TCP_PROXY = "type.googleapis.com/envoy.extensions.filters.network.tcp_proxy.v3.TcpProxy"
HTTP_PROTO_OPTS = "type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions"


def access_log(path, interface):
    """One JSON object per request. `trace_id` (= x-request-id) and `replica`
    (= the x-replica-id response header the app sets) are the join keys with
    the replica's own log line."""
    return [{
        "name": "envoy.access_loggers.file",
        "typed_config": {
            "@type": FILE_LOG,
            "path": path,
            "log_format": {"json_format": {
                "app_service": "envoy",
                "iface": interface,
                "start_time": "%START_TIME%",
                "trace_id": "%REQ(X-REQUEST-ID)%",
                "method": "%REQ(:METHOD)%",
                "path": "%REQ(X-ENVOY-ORIGINAL-PATH?:PATH)%",
                "protocol": "%PROTOCOL%",
                "response_code": "%RESPONSE_CODE%",
                "grpc_status": "%GRPC_STATUS%",
                "response_flags": "%RESPONSE_FLAGS%",
                "duration_ms": "%DURATION%",
                "upstream_service_time_ms": "%RESP(X-ENVOY-UPSTREAM-SERVICE-TIME)%",
                "upstream_host": "%UPSTREAM_HOST%",
                "upstream_cluster": "%UPSTREAM_CLUSTER%",
                "replica": "%RESP(X-REPLICA-ID)%",
                "bytes_received": "%BYTES_RECEIVED%",
                "bytes_sent": "%BYTES_SENT%",
            }},
        },
    }]


def http_listener(name, port, bind, cluster, stat_prefix, interface, log_path):
    return {
        "name": name,
        "address": {"socket_address": {"address": bind, "port_value": port}},
        "filter_chains": [{"filters": [{
            "name": "envoy.filters.network.http_connection_manager",
            "typed_config": {
                "@type": HCM,
                "stat_prefix": stat_prefix,
                "codec_type": "AUTO",                     # HTTP/1.1 for curl/Postman, HTTP/2 (h2c) for gRPC
                "use_remote_address": True,               # Envoy appends the real peer address to X-Forwarded-For
                "internal_address_config": {},            # no address is "internal": every client is treated as external
                "generate_request_id": True,              # x-request-id = the trace ID
                "always_set_request_id_in_response": True,
                "access_log": access_log(log_path, interface),
                "route_config": {
                    "name": f"{interface}_routes",
                    "virtual_hosts": [{
                        "name": "all",
                        "domains": ["*"],
                        # no retry_policy on purpose: retries are disabled for the experiments.
                        # timeout 10s: a stuck replica must not hang a request forever.
                        "routes": [{"match": {"prefix": "/"},
                                    "route": {"cluster": cluster, "timeout": "10s"}}],
                    }],
                },
                "http_filters": [{"name": "envoy.filters.http.router", "typed_config": {"@type": ROUTER}}],
            },
        }]}],
    }


def tcp_listener(name, port, bind, cluster, stat_prefix):
    """The gRPC TRAP: a plain TCP proxy. Envoy picks an endpoint once, when the
    connection opens, and every gRPC call multiplexed on that connection follows."""
    return {
        "name": name,
        "address": {"socket_address": {"address": bind, "port_value": port}},
        "filter_chains": [{"filters": [{
            "name": "envoy.filters.network.tcp_proxy",
            "typed_config": {"@type": TCP_PROXY, "stat_prefix": stat_prefix, "cluster": cluster},
        }]}],
    }


def cluster(name, endpoints, weights, lb_policy, port_of, http2, hc, choice_count):
    # HTTP cluster: GET /healthz.  gRPC cluster: the standard gRPC health protocol (grpc.health.v1).
    # (An HTTP check cannot be used on the gRPC cluster: Envoy health-checks with the cluster's own
    # protocol, HTTP/2, and the Flask/waitress app only speaks HTTP/1.)
    check = {"grpc_health_check": {}} if http2 else {"http_health_check": {"path": "/healthz"}}
    c = {
        "name": name,
        "type": "STRICT_DNS",           # replicas are found by container name through Docker's DNS
        "dns_lookup_family": "V4_ONLY",
        "dns_refresh_rate": "5s",
        "connect_timeout": "1s",
        "lb_policy": lb_policy,
        "load_assignment": {
            "cluster_name": name,
            "endpoints": [{"lb_endpoints": [
                {"endpoint": {"address": {"socket_address": {"address": host, "port_value": port_of(rid)}}},
                 "load_balancing_weight": weights[rid]}
                for rid, host in endpoints
            ]}],
        },
        "health_checks": [{
            "timeout": f"{hc['timeout']}s",
            "interval": f"{hc['interval']}s",
            # Envoy's default no_traffic_interval is 60 s and it is used until the cluster has
            # received its first request. Left alone, the checks after start-up would run only
            # once a minute and a dead replica would go unnoticed for ~60 s. Pin it to `interval`.
            "no_traffic_interval": f"{hc['interval']}s",
            "unhealthy_threshold": hc["unhealthy"],
            "healthy_threshold": hc["healthy"],
            "always_log_health_check_failures": True,
            **check,
        }],
        # Circuit breakers "disabled": limits so high they can never trigger in these tests.
        "circuit_breakers": {"thresholds": [{
            "max_connections": 100000, "max_pending_requests": 100000,
            "max_requests": 100000, "max_retries": 0,   # 0 retries allowed -> retries cannot happen
        }]},
    }
    if lb_policy == "LEAST_REQUEST":
        c["least_request_lb_config"] = {"choice_count": choice_count}
    if http2:
        c["typed_extension_protocol_options"] = {
            "envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
                "@type": HTTP_PROTO_OPTS,
                "explicit_http_config": {"http2_protocol_options": {}},
            }
        }
    return c


def build(args):
    used, weights, lb_policy = POLICIES[args.policy]
    names = dict(REPLICAS)

    if args.backends:  # local testing: --backends A=127.0.0.1:5001:50051,B=...
        backend = {}
        for item in args.backends.split(","):
            rid, rest = item.split("=")
            host, http_port, grpc_port = rest.split(":")
            backend[rid] = (host, int(http_port), int(grpc_port))
    else:
        backend = {rid: (names[rid], 5000, 50051) for rid, _ in REPLICAS}

    endpoints = [(rid, backend[rid][0]) for rid in used]
    hc = {"interval": args.hc_interval, "timeout": args.hc_timeout,
          "unhealthy": args.hc_unhealthy, "healthy": args.hc_healthy}
    log_path = f"{args.log_dir}/access.log"

    http_cluster = cluster("http_backend", endpoints, weights, lb_policy,
                           lambda r: backend[r][1], False, hc, args.choice_count)

    grpc_cluster = cluster("grpc_backend", endpoints, weights, lb_policy,
                           lambda r: backend[r][2], True, hc, args.choice_count)
    listeners = [http_listener("http_listener", args.http_port, args.bind, "http_backend",
                               "ingress_http", "http", log_path)]
    if args.grpc_mode == "http2":
        listeners.append(http_listener("grpc_listener", args.grpc_port, args.bind, "grpc_backend",
                                       "ingress_grpc", "grpc", log_path))
    else:
        listeners.append(tcp_listener("grpc_listener", args.grpc_port, args.bind, "grpc_backend", "ingress_grpc_tcp"))

    return {
        "admin": {"address": {"socket_address": {"address": args.bind, "port_value": args.admin_port}}},
        "static_resources": {"listeners": listeners, "clusters": [http_cluster, grpc_cluster]},
    }


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--policy", choices=POLICIES, default="a_only")
    p.add_argument("--grpc-mode", choices=["http2", "tcp"], default="http2",
                   help="http2 = per-call routing (correct); tcp = per-connection routing (the trap)")
    p.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "envoy.yaml"),
                   help="where to write the config (default: envoy/envoy.yaml, the file Docker Compose mounts)")
    p.add_argument("--hc-interval", type=int, default=2, help="seconds between health checks")
    p.add_argument("--hc-timeout", type=int, default=1, help="seconds before a health check counts as failed")
    p.add_argument("--hc-unhealthy", type=int, default=2, help="consecutive failures to eject an endpoint")
    p.add_argument("--hc-healthy", type=int, default=2, help="consecutive successes to bring it back")
    p.add_argument("--choice-count", type=int, default=3, help="least_request: endpoints sampled per pick")
    p.add_argument("--http-port", type=int, default=8080)
    p.add_argument("--grpc-port", type=int, default=8081)
    p.add_argument("--admin-port", type=int, default=9901)
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--log-dir", default="/var/log/envoy")
    p.add_argument("--backends", help="local testing only: A=host:httpport:grpcport,B=...")
    args = p.parse_args()

    cfg = build(args)
    with open(args.out, "w") as f:
        f.write(f"# GENERATED by make_envoy.py  policy={args.policy}  grpc_mode={args.grpc_mode}\n")
        f.write("# Do not edit by hand; re-run the generator.\n")
        yaml.safe_dump(cfg, f, sort_keys=False, default_flow_style=False)
    print(f"wrote {args.out}: policy={args.policy} grpc_mode={args.grpc_mode} "
          f"health check every {args.hc_interval}s, timeout {args.hc_timeout}s, "
          f"unhealthy after {args.hc_unhealthy}, healthy after {args.hc_healthy}")


if __name__ == "__main__":
    sys.exit(main())
