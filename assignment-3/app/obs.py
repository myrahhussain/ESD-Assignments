"""
Assignment 3 helpers shared by the HTTP process (app.py) and the gRPC process
(grpc_server.py): who am I (replica ID), how do I log, which trace is this
request part of, and an optional injected delay for the experiments.

Nothing in here is business logic.
"""

import json
import logging
import os
import socket
import time

from pythonjsonlogger import jsonlogger


# --------------------------------------------------------------------------
# Replica identity
# --------------------------------------------------------------------------
def _own_ips():
    try:
        return set(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        return set()


def detect_replica_id():
    """
    Returns "A", "B" or "C".

    `docker compose up --scale app=3` creates containers a3-app-1, a3-app-2,
    a3-app-3 and Docker's DNS resolves each container NAME to its IP. A replica
    works out who it is by resolving those three names and seeing which one
    points at its own IP. That makes A = a3-app-1, B = a3-app-2, C = a3-app-3,
    the same mapping Envoy and Prometheus use (they address replicas by those
    names). REPLICA_ID in the environment overrides this (used for local runs).
    """
    explicit = os.environ.get("REPLICA_ID")
    if explicit:
        return explicit

    names = [n.strip() for n in os.environ.get("REPLICA_CONTAINERS", "").split(",") if n.strip()]
    ids = [i.strip() for i in os.environ.get("REPLICA_IDS", "A,B,C").split(",") if i.strip()]
    if names:
        for _ in range(30):  # the other containers may still be starting
            own = _own_ips()
            for name, rid in zip(names, ids):
                try:
                    if own & set(socket.gethostbyname_ex(name)[2]):
                        return rid
                except OSError:
                    continue
            time.sleep(0.5)
    return socket.gethostname()  # last resort: still unique, just not A/B/C


REPLICA_ID = detect_replica_id()


# --------------------------------------------------------------------------
# JSON logging (every line carries the replica ID)
# --------------------------------------------------------------------------
class _ReplicaFilter(logging.Filter):
    def filter(self, record):
        record.replica = REPLICA_ID
        return True


def make_logger(name):
    """JSON logger writing to <LOG_DIR>/app-<replica>.log (one file per replica;
    the HTTP and gRPC processes of the same replica append to the same file)."""
    log_dir = os.environ.get("LOG_DIR", "logs")
    os.makedirs(log_dir, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    handler = logging.FileHandler(os.path.join(log_dir, f"app-{REPLICA_ID}.log"))
    handler.setFormatter(jsonlogger.JsonFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.addFilter(_ReplicaFilter())
    logger.addHandler(handler)
    return logger


# --------------------------------------------------------------------------
# Trace correlation
# --------------------------------------------------------------------------
def trace_id_from(get_header):
    """
    The trace ID is Envoy's x-request-id (Envoy writes it into its own access
    log too, which is what lets us join the proxy event and the replica event).
    Falls back to the trace-id part of a W3C traceparent header, then None.
    `get_header(name)` returns a header/metadata value or None.
    """
    rid = get_header("x-request-id")
    if rid:
        return rid
    traceparent = get_header("traceparent")
    if traceparent:
        parts = traceparent.split("-")
        if len(parts) >= 2:
            return parts[1]
    return None


# --------------------------------------------------------------------------
# Injected delay for experiments (shared file, so both processes see it)
# --------------------------------------------------------------------------
_DELAY_FILE = os.environ.get("DELAY_FILE", "/data/delay.json")
_delay_cache = {"checked": 0.0, "ms": 0}


def injected_delay_seconds():
    """Seconds this replica must sleep before answering a test call. Set with
    set_delay.py, e.g. `set_delay.py B 200` -> replica B adds 200 ms. Re-read
    at most every 0.5 s so it costs nothing on the request path."""
    now = time.time()
    if now - _delay_cache["checked"] > 0.5:
        _delay_cache["checked"] = now
        try:
            with open(_DELAY_FILE) as f:
                _delay_cache["ms"] = float(json.load(f).get(REPLICA_ID, 0))
        except (OSError, ValueError):
            _delay_cache["ms"] = 0
    return _delay_cache["ms"] / 1000.0
