"""
gRPC service that reimplements the "submit a job" operation (the same
operation as POST /jobs) as a unary RPC, running in its own process.

Assignment 3 changes: every replica runs one of these next to its HTTP app.
  * the replica ID is on every log line and on the response (initial metadata
    "x-replica-id"), so Envoy's access log can record which replica answered;
  * the trace ID is Envoy's x-request-id, read from the call metadata;
  * the job store, idempotency keys and rate limit are the shared database.

Metrics: own Prometheus registry on port 8001. Duration is measured
SERVER-SIDE around the handler. Labels stay bounded (method, status code).
"""

import os
import threading
import time
from concurrent import futures

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from prometheus_client import Counter, Gauge, Histogram, start_http_server

import job_service_pb2 as pb
import job_service_pb2_grpc as pb_grpc
import job_store
import obs
from obs import REPLICA_ID

SERVICE_NAME = "invoice_job_queue_grpc"
GRPC_PORT = int(os.environ.get("GRPC_PORT", "50051"))
METRICS_PORT = int(os.environ.get("GRPC_METRICS_PORT", "8001"))
MAX_WORKERS = int(os.environ.get("GRPC_MAX_WORKERS", "32"))

logger = obs.make_logger("invoice_app_grpc")

grpc_requests_total = Counter(
    "grpc_requests_total",
    "Total gRPC calls handled, by RPC method and final gRPC status code",
    ["method", "code"]
)

grpc_request_duration_seconds = Histogram(
    "grpc_request_duration_seconds",
    "Server-side time spent handling a gRPC call, in seconds",
    ["method"],
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5]
)

grpc_requests_in_flight = Gauge(
    "grpc_requests_in_flight",
    "Number of gRPC calls currently being handled",
    ["method"]
)

jobs_submitted_total = Counter(
    "jobs_submitted_total",
    "Total number of invoice jobs submitted",
    ["protocol"]
)

idempotent_replays_total = Counter(
    "idempotent_replays_total",
    "Submissions answered from an existing Idempotency-Key instead of creating a job",
    ["protocol"]
)

replica_info = Gauge(
    "replica_info",
    "Constant 1; reported_id is the ID the replica reports for itself; Prometheus adds the replica label from the scrape target",
    ["reported_id", "interface"]
)
replica_info.labels(reported_id=REPLICA_ID, interface="grpc").set(1)


class JobServiceServicer(pb_grpc.JobServiceServicer):

    def SubmitJob(self, request, context):
        method = "SubmitJob"
        grpc_requests_in_flight.labels(method=method).inc()
        start = time.time()
        code = grpc.StatusCode.OK
        metadata = dict(context.invocation_metadata())
        trace_id = obs.trace_id_from(metadata.get)
        try:
            # Tell the caller (and Envoy, which logs %RESP(X-REPLICA-ID)%) who served this call.
            context.send_initial_metadata((("x-replica-id", REPLICA_ID),))

            delay = obs.injected_delay_seconds()  # 0 unless set_delay.py configured this replica
            if delay:
                time.sleep(delay)

            data = {
                "customer": request.customer,
                "items": [
                    {"name": item.name, "qty": item.qty, "price": item.price}
                    for item in request.items
                ]
            }

            validation_error = job_store.validate_job_payload(data)
            if validation_error:
                logger.warning(
                    "gRPC job submission rejected",
                    extra={
                        "app_service": SERVICE_NAME,
                        "event_type": "job_rejected",
                        "trace_id": trace_id,
                        "reason": validation_error
                    }
                )
                code = grpc.StatusCode.INVALID_ARGUMENT
                context.set_code(code)
                context.set_details(validation_error)
                return pb.SubmitJobResponse()

            idempotency_key = request.idempotency_key or None
            job_id, status, is_replay = job_store.create_job(
                data["customer"], data["items"], idempotency_key
            )

            if is_replay:
                idempotent_replays_total.labels(protocol="grpc").inc()
            else:
                jobs_submitted_total.labels(protocol="grpc").inc()

            logger.info(
                "gRPC idempotent replay" if is_replay else "Job submitted via gRPC",
                extra={
                    "app_service": SERVICE_NAME,
                    "job_id": job_id,
                    "event_type": "job_replayed" if is_replay else "job_submitted",
                    "trace_id": trace_id,
                    "method": method,
                    "grpc_code": code.name,
                    "duration_ms": round((time.time() - start) * 1000, 2),
                    "customer": data["customer"],
                }
            )

            return pb.SubmitJobResponse(
                job_id=job_id,
                status=status,
                idempotent_replayed=is_replay
            )
        finally:
            grpc_request_duration_seconds.labels(method=method).observe(time.time() - start)
            grpc_requests_total.labels(method=method, code=code.name).inc()
            grpc_requests_in_flight.labels(method=method).dec()


def keep_health_status_current(health_servicer):
    """Envoy health-checks this server with the standard gRPC health protocol. Report SERVING only while
    this replica can reach the shared database, the same rule as the HTTP /healthz endpoint."""
    while True:
        try:
            job_store.ping()
            status = health_pb2.HealthCheckResponse.SERVING
        except Exception:  # noqa: BLE001
            status = health_pb2.HealthCheckResponse.NOT_SERVING
        health_servicer.set("", status)
        time.sleep(1)


def serve():
    job_store.init_db()
    start_http_server(METRICS_PORT)  # Prometheus scrapes this replica's http://<replica>:8001/metrics
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=MAX_WORKERS))
    pb_grpc.add_JobServiceServicer_to_server(JobServiceServicer(), server)
    health_servicer = health.HealthServicer()
    health_pb2_grpc.add_HealthServicer_to_server(health_servicer, server)
    threading.Thread(target=keep_health_status_current, args=(health_servicer,), daemon=True).start()
    server.add_insecure_port(f"[::]:{GRPC_PORT}")
    print(f"[replica {REPLICA_ID}] gRPC JobService on :{GRPC_PORT}, metrics on :{METRICS_PORT}", flush=True)
    server.start()
    server.wait_for_termination()


if __name__ == "__main__":
    serve()
