from flask import Flask, request, jsonify, g
from prometheus_client import Counter, Gauge, Histogram, Summary, generate_latest, CONTENT_TYPE_LATEST
import threading
import time
import os
import random
from fpdf import FPDF
from datetime import datetime

import job_store
import obs
from obs import REPLICA_ID

app = Flask(__name__)

job_store.init_db()  # the shared jobs.db is the source of truth for HTTP, gRPC and every replica

INVOICE_DIR = os.environ.get("INVOICE_DIR", "invoices")  # on the shared volume in Docker
os.makedirs(INVOICE_DIR, exist_ok=True)

# JSON logs -> <LOG_DIR>/app-<replica>.log, every line carries "replica".
logger = obs.make_logger("invoice_app")

SERVICE_NAME = "invoice_job_queue"

# --- Chaos / fault injection state ---
CHAOS_STATE = {
    "slow_every_nth": 0,
    "failure_rate": 0.0,
    "fail_next_n_requests": 0,      # makes the next N POST /jobs calls return 500 immediately
    "timeout_next_n_requests": 0    # makes the next N POST /jobs calls hang for 5s before responding
}
jobs_processed_count = 0
chaos_lock = threading.Lock()

# --- Rate limiting: POST /jobs is limited per client IP ---
# The hits live in the SHARED database (job_store.check_rate_limit), so the limit
# is 5 per 60 s in total, no matter which replica Envoy sends each request to.
# (A per-replica in-memory dict, as in Assignment 2, would allow up to 5 x 3.)
RATE_LIMIT_MAX_REQUESTS = 5
RATE_LIMIT_WINDOW_SECONDS = 60


def client_key():
    """Envoy sits in front, so request.remote_addr is always Envoy's address. The
    real client is the LAST X-Forwarded-For entry: Envoy appends the peer address it
    actually saw, whereas earlier entries could have been typed by the client."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.remote_addr or "unknown"


# --- Business metrics (from Assignment 1, with the "protocol" label added) ---
jobs_submitted_total = Counter(
    "jobs_submitted_total",
    "Total number of invoice jobs submitted",
    ["protocol"]
)

jobs_in_progress = Gauge(
    "jobs_in_progress",
    "Number of jobs currently pending or being processed, regardless of submission path"
)

job_processing_seconds = Histogram(
    "job_processing_seconds",
    "Time taken to process a job, in seconds"
)

invoice_file_size_kb = Summary(
    "invoice_file_size_kb",
    "Size of generated invoice PDF files in kilobytes"
)

invoice_total_value = Histogram(
    "invoice_total_value",
    "Total dollar value of generated invoices",
    buckets=[10, 50, 100, 500, 1000, 5000, 10000]
)

jobs_failed_total = Counter(
    "jobs_failed_total",
    "Total number of jobs that failed during processing"
)

# --- Assignment 2, Part C: new HTTP-operation metrics ---
# "endpoint" is the Flask route TEMPLATE (e.g. /jobs/<job_id>), never the raw URL,
# so the number of label values stays small and fixed no matter how many job IDs exist.
http_requests_total = Counter(
    "http_requests_total",
    "Total HTTP requests handled, by method, route template and response status code",
    ["method", "endpoint", "status"]
)

http_request_duration_seconds = Histogram(
    "http_request_duration_seconds",
    "Server-side time spent handling an HTTP request, in seconds",
    ["method", "endpoint"],
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10]
)

# Active (in-flight) HTTP requests on THIS replica; Prometheus adds the replica label at scrape time.
http_requests_in_flight = Gauge(
    "http_requests_in_flight",
    "Number of HTTP requests currently being handled"
)

replica_info = Gauge(
    "replica_info",
    "Constant 1; reported_id is the ID the replica reports for itself; Prometheus adds the replica label from the scrape target",
    ["reported_id", "interface"]
)
replica_info.labels(reported_id=REPLICA_ID, interface="http").set(1)

rate_limit_rejections_total = Counter(
    "rate_limit_rejections_total",
    "Requests rejected with 429 because the per-client rate limit was exceeded"
)

idempotent_replays_total = Counter(
    "idempotent_replays_total",
    "Submissions answered from an existing Idempotency-Key instead of creating a job",
    ["protocol"]
)

# --- Cardinality explosion demo ---
cardinality_test_counter = Counter(
    "cardinality_test_requests_total",
    "Test counter demonstrating cardinality explosion when labeled with a unique ID per call",
    ["request_id"]
)

cardinality_test_safe_counter = Counter(
    "cardinality_test_safe_requests_total",
    "Safe version - no per-request label, single series regardless of call volume"
)


UNOBSERVED_PATHS = ("/metrics", "/healthz")  # scrapes and health checks must not count as traffic


@app.before_request
def start_timer():
    g.request_start = time.time()
    g.observed = request.path not in UNOBSERVED_PATHS
    if g.observed:
        http_requests_in_flight.inc()


@app.after_request
def record_http_metrics(response):
    response.headers["X-Replica-ID"] = REPLICA_ID  # Envoy logs this -> "which replica served it"
    if not g.get("observed", False):
        return response
    # Use the route template, not request.path, so /jobs/<any-id> is one label value.
    endpoint = request.url_rule.rule if request.url_rule else "unmatched"
    duration = time.time() - g.request_start
    http_requests_total.labels(
        method=request.method, endpoint=endpoint, status=str(response.status_code)
    ).inc()
    http_request_duration_seconds.labels(
        method=request.method, endpoint=endpoint
    ).observe(duration)

    # One log line per request, carrying the trace ID Envoy generated. Unique IDs go in LOGS, never in metric labels.
    logger.info(
        "http_request",
        extra={
            "app_service": SERVICE_NAME,
            "event_type": "http_request",
            "trace_id": obs.trace_id_from(request.headers.get),
            "method": request.method,
            "endpoint": endpoint,
            "status": response.status_code,
            "duration_ms": round(duration * 1000, 2),
        }
    )
    return response


@app.teardown_request
def finish_request(exc):
    if g.get("observed", False):
        http_requests_in_flight.dec()


def error_response(status_code, code, message):
    """Consistent error envelope for every error this API returns."""
    return jsonify({"error": {"code": code, "message": message}}), status_code


def generate_invoice(job_id, customer, items):
    pdf = FPDF()
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 20)
    pdf.cell(0, 12, "SHOP INVOICE", align="C", ln=True)
    pdf.ln(2)

    pdf.set_font("Helvetica", size=10)
    invoice_number = job_id.split("-")[0].upper()
    pdf.cell(0, 6, f"Invoice #: {invoice_number}", ln=True)
    pdf.cell(0, 6, f"Date: {datetime.now().strftime('%B %d, %Y')}", ln=True)
    pdf.ln(4)

    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 6, f"Customer: {customer}", ln=True)
    pdf.ln(6)

    col_widths = [80, 25, 35, 40]
    headers = ["Item", "Qty", "Price", "Total"]

    pdf.set_font("Helvetica", "B", 10)
    pdf.set_fill_color(230, 230, 230)
    for width, header in zip(col_widths, headers):
        align = "L" if header == "Item" else "R"
        pdf.cell(width, 8, header, border=1, align=align, fill=True)
    pdf.ln()

    pdf.set_font("Helvetica", size=10)
    total = 0
    for item in items:
        line_total = item["qty"] * item["price"]
        total += line_total
        pdf.cell(col_widths[0], 8, str(item["name"]), border=1)
        pdf.cell(col_widths[1], 8, str(item["qty"]), border=1, align="R")
        pdf.cell(col_widths[2], 8, f"${item['price']:.2f}", border=1, align="R")
        pdf.cell(col_widths[3], 8, f"${line_total:.2f}", border=1, align="R")
        pdf.ln()

    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(sum(col_widths[:3]), 8, "Grand Total:", align="R")
    pdf.cell(col_widths[3], 8, f"${total:.2f}", border=1, align="R")
    pdf.ln()

    filename = os.path.join(INVOICE_DIR, f"invoice_{job_id}.pdf")
    pdf.output(filename)
    return filename, total


@app.route("/")
def home():
    return "This is Myrah's invoice job queue."


@app.route("/healthz")
def healthz():
    """Envoy's active health check target (and nothing else). 200 only if this
    replica can actually reach the shared database."""
    try:
        job_store.ping()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"status": "unhealthy", "replica": REPLICA_ID, "error": str(exc)}), 503
    return jsonify({"status": "ok", "replica": REPLICA_ID})


@app.route("/chaos", methods=["POST"])
def set_chaos():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error_response(400, "invalid_request", "Request body must be a JSON object with at least one chaos field.")

    if "slow_every_nth" in data:
        if not isinstance(data["slow_every_nth"], int) or data["slow_every_nth"] < 0:
            return error_response(400, "invalid_field", "'slow_every_nth' must be a non-negative integer.")
        CHAOS_STATE["slow_every_nth"] = data["slow_every_nth"]

    if "failure_rate" in data:
        if not isinstance(data["failure_rate"], (int, float)) or not (0 <= data["failure_rate"] <= 1):
            return error_response(400, "invalid_field", "'failure_rate' must be a number between 0 and 1.")
        CHAOS_STATE["failure_rate"] = data["failure_rate"]

    if "fail_next_n_requests" in data:
        if not isinstance(data["fail_next_n_requests"], int) or data["fail_next_n_requests"] < 0:
            return error_response(400, "invalid_field", "'fail_next_n_requests' must be a non-negative integer.")
        CHAOS_STATE["fail_next_n_requests"] = data["fail_next_n_requests"]

    if "timeout_next_n_requests" in data:
        if not isinstance(data["timeout_next_n_requests"], int) or data["timeout_next_n_requests"] < 0:
            return error_response(400, "invalid_field", "'timeout_next_n_requests' must be a non-negative integer.")
        CHAOS_STATE["timeout_next_n_requests"] = data["timeout_next_n_requests"]

    return jsonify({"status": "ok", "chaos_state": CHAOS_STATE})


@app.route("/chaos", methods=["GET"])
def get_chaos():
    return jsonify(CHAOS_STATE)


@app.route("/cardinality-test")
def cardinality_test():
    import uuid
    request_id = str(uuid.uuid4())
    cardinality_test_counter.labels(request_id=request_id).inc()
    return jsonify({"request_id": request_id})


@app.route("/cardinality-test-safe")
def cardinality_test_safe():
    cardinality_test_safe_counter.inc()
    return jsonify({"status": "called"})


@app.route("/jobs", methods=["POST"])
def create_job():
    # The resilience demo (timeout/retry/circuit breaker) is tested separately from
    # rate limiting per the assignment, so it's allowed to skip the limiter via this
    # explicit test-only header. Real traffic without this header is always limited.
    if request.headers.get("X-Skip-Rate-Limit") != "true":
        allowed, retry_after = job_store.check_rate_limit(
            client_key(), RATE_LIMIT_MAX_REQUESTS, RATE_LIMIT_WINDOW_SECONDS
        )
        if not allowed:
            rate_limit_rejections_total.inc()
            response = jsonify({
                "error": {
                    "code": "rate_limited",
                    "message": f"Too many requests. Limit is {RATE_LIMIT_MAX_REQUESTS} per {RATE_LIMIT_WINDOW_SECONDS} seconds. Try again in {retry_after} seconds."
                }
            })
            response.status_code = 429
            response.headers["Retry-After"] = str(retry_after)
            return response

    # --- Request-level chaos injection (simulates the server itself misbehaving,
    #     as opposed to the background worker chaos which only affects job processing) ---
    with chaos_lock:
        should_delay = CHAOS_STATE["timeout_next_n_requests"] > 0
        if should_delay:
            CHAOS_STATE["timeout_next_n_requests"] -= 1

        should_fail = CHAOS_STATE["fail_next_n_requests"] > 0
        if should_fail:
            CHAOS_STATE["fail_next_n_requests"] -= 1

    if should_delay:
        time.sleep(5)

    if should_fail:
        return error_response(500, "internal_error", "Simulated transient server failure (chaos: fail_next_n_requests).")

    data = request.get_json(silent=True)

    validation_error = job_store.validate_job_payload(data)
    if validation_error:
        return error_response(400, "invalid_request", validation_error)

    idempotency_key = request.headers.get("Idempotency-Key")
    job_id, status, is_replay = job_store.create_job(data["customer"], data["items"], idempotency_key)

    if is_replay:
        idempotent_replays_total.labels(protocol="http").inc()
        response = jsonify({"job_id": job_id, "status": status})
        response.status_code = 200
        response.headers["Location"] = f"/jobs/{job_id}"
        response.headers["Idempotent-Replayed"] = "true"
        return response

    jobs_submitted_total.labels(protocol="http").inc()

    logger.info(
        "Job submitted",
        extra={
            "app_service": SERVICE_NAME,
            "job_id": job_id,
            "event_type": "job_submitted",
            "trace_id": obs.trace_id_from(request.headers.get),
            "customer": data["customer"],
            "items": data["items"]
        }
    )

    response = jsonify({"job_id": job_id, "status": status})
    response.status_code = 201
    response.headers["Location"] = f"/jobs/{job_id}"
    return response


@app.route("/jobs/<job_id>")
def get_job(job_id):
    delay = obs.injected_delay_seconds()  # 0 unless set_delay.py configured this replica
    if delay:
        time.sleep(delay)
    job = job_store.get_job(job_id)
    if job is None:
        return error_response(404, "job_not_found", f"No job with id '{job_id}' exists.")

    result = {"status": job["status"], "customer": job["customer"], "items": job["items"]}
    if job["file"]:
        result["file"] = job["file"]
    return jsonify(result)


@app.route("/metrics")
def metrics():
    return generate_latest(), 200, {"Content-Type": CONTENT_TYPE_LATEST}


def worker_loop():
    global jobs_processed_count
    while True:
        pending = job_store.get_pending_jobs()

        for job in pending:
            job_id = job["job_id"]
            # Every replica runs this loop over the same shared table. Only the
            # replica whose claim succeeds may process the job.
            if not job_store.claim_job(job_id):
                continue
            logger.info(
                "Job processing started",
                extra={"app_service": SERVICE_NAME, "job_id": job_id, "event_type": "job_started"}
            )

            start_time = time.time()

            with chaos_lock:
                jobs_processed_count += 1
                current_count = jobs_processed_count
                slow_n = CHAOS_STATE["slow_every_nth"]
                fail_rate = CHAOS_STATE["failure_rate"]

            if fail_rate > 0 and random.random() < fail_rate:
                time.sleep(1)
                job_store.update_job_status(job_id, "failed")
                jobs_failed_total.inc()
                logger.error(
                    "Job failed during processing",
                    extra={
                        "app_service": SERVICE_NAME,
                        "job_id": job_id,
                        "event_type": "job_failed",
                        "reason": "simulated_failure"
                    }
                )
                continue

            if slow_n > 0 and current_count % slow_n == 0:
                time.sleep(30)
            else:
                time.sleep(8)

            filename, invoice_total = generate_invoice(job_id, job["customer"], job["items"])

            duration = time.time() - start_time
            job_processing_seconds.observe(duration)

            file_size_kb = os.path.getsize(filename) / 1024
            invoice_file_size_kb.observe(file_size_kb)

            invoice_total_value.observe(invoice_total)

            job_store.update_job_status(job_id, "done", file=filename)

            logger.info(
                "Job completed successfully",
                extra={
                    "app_service": SERVICE_NAME,
                    "job_id": job_id,
                    "event_type": "job_completed",
                    "invoice_file": filename,
                    "duration_seconds": duration,
                    "invoice_total": invoice_total
                }
            )

        # jobs_in_progress reflects the TRUE current count from the shared database,
        # so it stays correct regardless of whether jobs arrived via HTTP or gRPC.
        jobs_in_progress.set(job_store.count_jobs_in_progress())

        time.sleep(1)


if __name__ == "__main__":
    worker_thread = threading.Thread(target=worker_loop, daemon=True)
    worker_thread.start()
    # Flask's built-in server always sends "Connection: close", so behind Envoy every request would need a
    # brand-new upstream TCP connection. waitress is a small production WSGI server that keeps connections
    # alive (so Envoy reuses them) and serves requests on a thread pool. The worker thread is unaffected.
    from waitress import serve
    serve(app, host="0.0.0.0", port=int(os.environ.get("HTTP_PORT", "5000")),
          threads=int(os.environ.get("HTTP_THREADS", "32")), ident="invoice-app")
