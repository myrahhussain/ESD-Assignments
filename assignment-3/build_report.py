#!/usr/bin/env python3
"""
Builds ESD_Assignment3_Report.docx from YOUR measurements.

    python build_report.py

It reads  results/*.json          (written by loadtest.py / experiments.py / log_search.py)
          screenshots/*.png       (names listed in README section 6)
and writes ESD_Assignment3_Report.docx next to this file. Anything missing shows up in the document as a red
[missing: ...] line, so you can see what is left to run or capture; run the script again after adding it.
Needs:  pip install python-docx
"""
import glob
import json
import os
import sys

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.environ.get("A3_RESULTS", os.path.join(HERE, "results"))
SHOTS = os.environ.get("A3_SHOTS", os.path.join(HERE, "screenshots"))
OUT = os.environ.get("A3_REPORT_OUT", os.path.join(HERE, "ESD_Assignment3_Report.docx"))
ORDER = ["baseline_a", "rr", "grpc_trap", "weighted", "rr_delay", "lr_delay", "failure"]
MISSING = []


# ---------------------------------------------------------------- data
def load(label, iface=None, name=None):
    path = os.path.join(RESULTS, name or f"{label}_{iface}.json")
    if not os.path.exists(path):
        MISSING.append(os.path.basename(path))
        return None
    with open(path) as f:
        return json.load(f)


def shares(r):
    if not r:
        return "n/a"
    s = r["per_replica_share_pct"]
    return " / ".join(f"{s.get(k, 0):.1f}" for k in "ABC")


def share(r, k):
    return r["per_replica_share_pct"].get(k, 0.0) if r else None


def lat(r, key="mean"):
    return r["client_latency_ms_all"][key] if r else None


# ---------------------------------------------------------------- docx helpers
doc = Document()
sec = doc.sections[0]
sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
sec.left_margin = sec.right_margin = Cm(2.0)
sec.top_margin = sec.bottom_margin = Cm(1.9)
MAROON, PLUM, PINK, GREY, CAPGREY, HEADFILL = "72243E", "993556", "D4537E", "5F5E5A", "7B7B7B", "FBEAF0"
FONT = "Times New Roman"
sec.left_margin = sec.right_margin = Cm(2.5)
sec.top_margin = sec.bottom_margin = Cm(2.2)
TEXT_W = 16.0   # cm between the margins
normal = doc.styles["Normal"]
normal.font.name = FONT
normal.element.rPr.rFonts.set(qn("w:eastAsia"), FONT)
normal.font.size = Pt(10.5)
normal.paragraph_format.space_after = Pt(6)
normal.paragraph_format.line_spacing = 1.1
for name, size, color in (("Heading 1", 16, MAROON), ("Heading 2", 13, PLUM)):
    st = doc.styles[name]
    st.font.name = FONT
    st.element.rPr.rFonts.set(qn("w:eastAsia"), FONT)
    st.element.rPr.rFonts.set(qn("w:ascii"), FONT)
    st.element.rPr.rFonts.set(qn("w:hAnsi"), FONT)
    st.font.size = Pt(size)
    st.font.bold = False
    st.font.color.rgb = RGBColor.from_string(color)
    st.paragraph_format.space_before = Pt(14 if name == "Heading 1" else 10)
    st.paragraph_format.space_after = Pt(6)
    st.paragraph_format.keep_with_next = True


def heading(text, level):
    """Maroon/plum serif headings like the Assignment 2 report; level 1 gets a rule underneath
    (pink for 'Part ...' headings, grey for the others)."""
    h = doc.add_heading(text, level)
    if level == 1:
        pPr = h._p.get_or_add_pPr()
        bdr = OxmlElement("w:pBdr")
        b = OxmlElement("w:bottom")
        b.set(qn("w:val"), "single")
        b.set(qn("w:sz"), "8" if text.startswith("Part") else "6")
        b.set(qn("w:space"), "2")
        b.set(qn("w:color"), PINK if text.startswith("Part") else "999999")
        bdr.append(b)
        pPr.append(bdr)
    return h


def para(text="", bold=False, italic=False, size=None, color=None, align=None, style=None):
    p = doc.add_paragraph(style=style)
    if text:
        r = p.add_run(text)
        r.bold, r.italic = bold, italic
        if size:
            r.font.size = Pt(size)
        if color:
            r.font.color.rgb = RGBColor.from_string(color)
    if align:
        p.alignment = align
    return p


def rich(parts, style=None):
    """parts: list of (text, bold)"""
    p = doc.add_paragraph(style=style)
    for text, b in parts:
        p.add_run(text).bold = b
    return p


def bullet(text, bold_prefix=None):
    p = doc.add_paragraph(style="List Bullet")
    p.paragraph_format.space_after = Pt(2)
    if bold_prefix:
        p.add_run(bold_prefix).bold = True
    p.add_run(text)
    return p


def shade(cell, hex_fill):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_fill)
    tcPr.append(shd)


def table(rows, header=True, widths=None, size=9, caption=None):
    if caption:
        cp = para(caption, italic=True, size=9, color=CAPGREY, align=WD_ALIGN_PARAGRAPH.CENTER)
        cp.paragraph_format.keep_with_next = True
        cp.paragraph_format.space_after = Pt(3)
    t = doc.add_table(rows=len(rows), cols=len(rows[0]))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, row in enumerate(rows):
        for j, val in enumerate(row):
            c = t.cell(i, j)
            c.text = ""
            p = c.paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            p.paragraph_format.line_spacing = 1.0
            run = p.add_run(str(val))
            run.font.size = Pt(size)
            if header and i == 0:
                run.bold = True
                run.font.color.rgb = RGBColor.from_string(MAROON)
                shade(c, HEADFILL)
    for row in t.rows:
        trPr = row._tr.get_or_add_trPr()
        cs = OxmlElement("w:cantSplit")
        trPr.append(cs)
    if widths:
        k = TEXT_W / sum(widths)
        t.autofit = False
        for j, w in enumerate(widths):
            t.columns[j].width = Cm(w * k)
        for row in t.rows:
            for j, w in enumerate(widths):
                row.cells[j].width = Cm(w * k)
    if len(rows) <= 14:      # keep a small table on one page
        for row in t.rows[:-1]:
            for c in row.cells:
                for cp_ in c.paragraphs:
                    cp_.paragraph_format.keep_with_next = True
    doc.add_paragraph().paragraph_format.space_after = Pt(2)
    return t


def figure(filename, caption, width_cm=15.5, folder=None):
    width_cm = min(width_cm, TEXT_W)
    path = os.path.join(folder or SHOTS, filename)
    if os.path.exists(path):
        doc.add_picture(path, width=Cm(width_cm))
        doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
        doc.paragraphs[-1].paragraph_format.keep_with_next = True
        para(caption, italic=True, size=9, color=CAPGREY, align=WD_ALIGN_PARAGRAPH.CENTER)
    else:
        MISSING.append(filename)
        para(f"[missing: screenshot {filename}]  {caption}", color="C00000", size=9)


def code(text):
    p = doc.add_paragraph()
    p.paragraph_format.left_indent = Cm(0.4)
    p.paragraph_format.space_after = Pt(2)
    r = p.add_run(text)
    r.font.name = "Consolas"
    r._element.rPr.rFonts.set(qn("w:eastAsia"), "Consolas")
    r.font.size = Pt(8)
    return p


# ---------------------------------------------------------------- load all results
R = {}
for label in ORDER:
    if label == "grpc_trap":
        R[(label, "grpc")] = load(label, "grpc")
    elif label == "failure":
        R[(label, "http")] = load(label, "http")
        R[(label, "grpc")] = load(label, "grpc")
    else:
        R[(label, "http")] = load(label, "http")
        R[(label, "grpc")] = load(label, "grpc")
FAIL = load("failure", name="failure_envoy_timeline.json")
TRACE = {i: load("trace", name=f"trace_{i}.json") for i in ("http", "grpc")}
rate = next((r["target_rate_per_s"] for r in R.values() if r), 50)
dur = next((r["duration_s"] for r in R.values() if r), 30)

# ---------------------------------------------------------------- title
tp = para("", align=WD_ALIGN_PARAGRAPH.CENTER)
tp.paragraph_format.space_before = Pt(130)
tp.paragraph_format.space_after = Pt(6)
tr = tp.add_run("Assignment 3: Load Balancing and Observability")
tr.bold = True
tr.font.size = Pt(26)
tr.font.color.rgb = RGBColor.from_string(MAROON)
_pPr = tp._p.get_or_add_pPr()
_bd = OxmlElement("w:pBdr")
_bt = OxmlElement("w:bottom")
for k_, v_ in (("val", "single"), ("sz", "12"), ("space", "8"), ("color", PINK)):
    _bt.set(qn("w:" + k_), v_)
_bd.append(_bt)
_pPr.append(_bd)
para("Invoice Job Queue behind Envoy", size=14, color=PLUM, align=WD_ALIGN_PARAGRAPH.CENTER).paragraph_format.space_before = Pt(8)
para("Enterprise Software Development, Fall 2026", size=10.5, color=GREY, align=WD_ALIGN_PARAGRAPH.CENTER).paragraph_format.space_after = Pt(2)
para("Myrah Hussain", size=10.5, color=GREY, align=WD_ALIGN_PARAGRAPH.CENTER).paragraph_format.space_after = Pt(2)
para("Repository: github.com/myrahhussain/ESD-Assignments", italic=True, size=8.5, color=GREY, align=WD_ALIGN_PARAGRAPH.CENTER)
doc.add_page_break()

heading("Overview", 1)
para("This report builds on Assignment 2 (HTTP API and gRPC service for the invoice job queue). The service now runs as "
     "three replicas, A, B and C, started with Docker Compose scaling. Envoy is the only entry point for clients: HTTP on port "
     "8080 and gRPC on port 8081. Prometheus and Grafana show metrics per replica, and Envoy and the replicas write JSON logs "
     "that Filebeat ships to Elasticsearch, where one search returns the proxy event together with the replica event. "
     "Part A sends everything to replica A only. Part C adds B and C with round robin. Part D tests weights, least request, and "
     "failure with active health checks.")

# ---------------------------------------------------------------- Part A
heading("Part A: Architecture, shared state and the A-only baseline", 1)
heading("A1. Architecture and request path", 2)
figure("architecture.png", "Figure 1. Request path (solid), the other destinations used in Parts C and D (dashed), and observability (dotted).",
       width_cm=14.5, folder=os.path.join(HERE, "docs"))
para("Each replica container runs the HTTP app (port 5000, /metrics) and the gRPC server (port 50051, metrics on 8001). A replica "
     "learns whether it is A, B or C by resolving the container names a3-app-1, a3-app-2 and a3-app-3 and finding the one that "
     "points at its own address. The replica ID is written on every log line, returned in the X-Replica-ID response header, and "
     "attached to every metric by Prometheus as the label replica. Envoy creates x-request-id for each request; the replica logs "
     "it as trace_id and Envoy logs it too, so the two events can be joined. The replicas are not published on the host.")

heading("A2. Shared and per-replica state", 2)
table([
    ["Data", "Shared or per replica", "How", "What breaks if it were per replica"],
    ["Jobs", "Shared", "one SQLite file on a Docker volume", "a job created on A is missing on B and C"],
    ["Idempotency keys", "Shared", "same database; checked again inside a write transaction", "the same key sent to two replicas creates two jobs"],
    ["Rate-limit counters", "Shared (changed from A2)", "rows in the same database, keyed by client address from X-Forwarded-For", "each replica allows 5 per minute: the real limit is up to 15 and 429s look random"],
    ["Worker queue", "Shared, atomic claim", "UPDATE ... WHERE status = 'pending' succeeds for one replica", "every replica processes every job: up to three invoices per job"],
    ["Prometheus metrics", "Per replica, on purpose", "each replica counts its own traffic", "(this is what makes per-replica graphs possible)"],
], widths=[2.6, 3.0, 5.6, 5.8], caption="Table 1. State in the system.")
heading("A3. Test operations, consistency check and the A-only baseline", 2)
para("The test operations are read-only in effect: HTTP GET /jobs/<id> for one job, and unary gRPC SubmitJob with one fixed "
     "Idempotency-Key, which after the first call is a replay that only reads. consistency_check.py confirms the shared behaviour "
     "through Envoy with three replicas: 30 concurrent POSTs with one key give one job (one 201, 29 replays); the same for gRPC; a job "
     "is found through every replica; the 6th to 8th unlimited POST get 429 whichever replica receives them; and one new job is "
     "started by exactly one replica's worker.")
_cc = os.path.join(RESULTS, "consistency.txt")
if os.path.exists(os.path.join(SHOTS, "09_consistency.png")):
    figure("09_consistency.png", "Figure 2. consistency_check.py --check-worker with three replicas behind Envoy: all checks pass.", width_cm=15.5)
elif os.path.exists(_cc):
    para("Output of python consistency_check.py --check-worker (three replicas behind Envoy, round robin):", bold=True)
    for _line in open(_cc, encoding="utf-8", errors="replace").read().splitlines():
        if _line.strip():
            code(_line)
else:
    MISSING.append("results/consistency.txt")
    para("[missing: results/consistency.txt  (run: python consistency_check.py --check-worker)]", color="C00000", size=9)
b_http, b_grpc = R[("baseline_a", "http")], R[("baseline_a", "grpc")]
if b_http and b_grpc:
    para(f"Baseline (Envoy to A only; B and C are running but are not destinations), {rate:g} requests per second for {dur:g} s: "
         f"HTTP {b_http['successes']}/{b_http['requests_sent']} successes, client p95 {lat(b_http, 'p95')} ms, share A/B/C = {shares(b_http)} %; "
         f"gRPC {b_grpc['successes']}/{b_grpc['requests_sent']} successes, client p95 {lat(b_grpc, 'p95')} ms, share A/B/C = {shares(b_grpc)} %.")

# ---------------------------------------------------------------- Part B
heading("Part B: Observability", 1)
heading("B1. Metrics and queries", 2)
para("Prometheus scrapes a3-app-1, a3-app-2 and a3-app-3 (ports 5000 and 8001) and envoy:9901 directly, every 5 seconds. It never "
     "goes through the balanced route, so every replica has its own series. Labels are only: replica (3 values), HTTP method, route "
     "template, status, gRPC method and gRPC code. There are no job ids, trace ids or addresses in labels; those are only in logs. "
     "Every rate and quantile uses a 1-minute window.")
table([
    ["Panel (HTTP and gRPC rows)", "Query (HTTP shown; gRPC uses grpc_*)"],
    ["Request rate per replica", "sum by (replica) (rate(http_requests_total[1m]))"],
    ["Share of total traffic", "100 * sum by (replica) (rate(http_requests_total[1m])) / scalar(sum(rate(http_requests_total[1m])))"],
    ["Active requests", "sum by (replica) (http_requests_in_flight)   (gRPC: grpc_requests_in_flight)"],
    ["p50 and p95 latency (1 m window)", "histogram_quantile(0.95, sum by (le, replica) (rate(http_request_duration_seconds_bucket[1m])))"],
    ["Errors by status", "sum by (replica, status) (rate(http_requests_total{status=~\"4..|5..\"}[1m]))   (gRPC: code!=\"OK\")"],
    ["Envoy: requests, healthy members, 5xx, connections, health-check failures",
     "envoy_cluster_upstream_rq_total, envoy_cluster_membership_healthy, envoy_cluster_upstream_rq_xx, envoy_cluster_upstream_cx_total, envoy_cluster_health_check_failure"],
], widths=[5.0, 12.0], caption="Table 2. Dashboard queries (grafana/dashboards/a3-load-balancing.json).")
heading("B2. Load test", 2)
para(f"loadtest.py is open loop: request i is sent at start + i/rate whether or not earlier requests have finished, so a slow replica "
     f"shows up as latency and in-flight requests instead of slowing the client. Each run used {rate:g} requests per second for {dur:g} seconds, "
     "one HTTP run and one gRPC run per scenario, with no retries and no client circuit breaker (and none in Envoy). It records the rate, "
     "requests sent, successes, failures, client p50/p95 and which replica answered.")
heading("B3. Logs: proxy event and replica event", 2)
for iface in ("http", "grpc"):
    tr = TRACE[iface]
    if tr:
        para(f"{iface.upper()}: one search, {tr['search']}, returned:", bold=True).paragraph_format.keep_with_next = True
        for ev in tr["events"]:
            code(json.dumps(ev))
    else:
        para(f"[missing: results/trace_{iface}.json  (run: python scripts/log_search.py trace --interface {iface})]", color="C00000", size=9)
figure("06_kibana_http.png", "Figure 3. Kibana, HTTP: the Envoy event and the replica event for one trace_id.", width_cm=15)
figure("07_kibana_grpc.png", "Figure 4. Kibana, gRPC: the Envoy event and the replica event for one trace_id.", width_cm=15)
figure("01_targets.png", "Figure 5. Prometheus targets: A, B, C (HTTP and gRPC) and Envoy are scraped directly.", width_cm=14)

# ---------------------------------------------------------------- Part C/D
heading("Parts C and D: Results", 1)
heading("C1. Health-check and Envoy settings", 2)
table([
    ["Setting", "Value"],
    ["Active health check", "HTTP cluster: GET /healthz (200 only if the replica can reach the database). gRPC cluster: standard gRPC health protocol"],
    ["Interval / timeout", "2 s / 1 s  (no_traffic_interval also 2 s; Envoy's default of 60 s would delay detection)"],
    ["Unhealthy / healthy threshold", "2 consecutive failures to remove a replica / 2 consecutive successes to return it"],
    ["Expected time to remove", "about unhealthy threshold x interval = 4 s (plus up to one timeout)"],
    ["Retries, circuit breakers, outlier detection", "off (no retry policy; connection and request limits set to 100000; max_retries 0)"],
    ["Endpoint discovery", "STRICT_DNS by container name, refreshed every 5 s"],
    ["gRPC listener", "HTTP connection manager (HTTP/2) so each call is routed; upstream cluster uses HTTP/2"],
], widths=[5.0, 12.0], caption="Table 3. Envoy settings.")

heading("C2. Summary table", 2)
rows = [["Scenario", "Iface", "Rate/s", "Sent", "OK", "Failed", "Mean ms", "p95 ms", "A %", "B %", "C %"]]
for label in ORDER:
    for iface in ("http", "grpc"):
        r = R.get((label, iface))
        if r:
            s = r["per_replica_share_pct"]
            rows.append([label, iface, f"{r['target_rate_per_s']:g}", r["requests_sent"], r["successes"], r["failures"],
                         r["client_latency_ms_all"]["mean"], r["client_latency_ms_all"]["p95"],
                         s.get("A", 0), s.get("B", 0), s.get("C", 0)])
table(rows, widths=[3.0, 1.2, 1.2, 1.2, 1.2, 1.2, 1.7, 1.5, 1.4, 1.4, 1.4], size=8, caption="Table 4. All scenarios (client-side numbers).")

heading("C3. What the results show", 2)
rr_h, rr_g = R[("rr", "http")], R[("rr", "grpc")]
if rr_h and rr_g:
    bullet(f" With A, B and C and equal weight, HTTP shares were {shares(rr_h)} % and gRPC {shares(rr_g)} % (A / B / C), "
           f"close to one third each. Per-call routing works for gRPC because the listener is an HTTP/2 connection manager.", "Round robin (Part C).")
trap = R[("grpc_trap", "grpc")]
if trap:
    top = max(trap["per_replica_share_pct"].items(), key=lambda kv: kv[1])
    bullet(f" With the gRPC listener as a TCP proxy, one client connection sent {top[1]:.0f}% of its calls to replica {top[0]}: "
           "Envoy picks a backend once per connection, and gRPC multiplexes all calls on one connection. With the HTTP/2 listener the same "
           "client is spread evenly. Opening several connections would also spread the load, but only per connection, not per call.", "The gRPC trap.")
w_h, w_g = R[("weighted", "http")], R[("weighted", "grpc")]
if w_h and w_g:
    bullet(f" With weights 2:1:1 the shares were {shares(w_h)} % (HTTP) and {shares(w_g)} % (gRPC), as expected (50 / 25 / 25).", "Weighted round robin.")
rd_h, ld_h, rd_g, ld_g = R[("rr_delay", "http")], R[("lr_delay", "http")], R[("rr_delay", "grpc")], R[("lr_delay", "grpc")]
if rd_h and ld_h and rd_g and ld_g:
    bullet(f" With a fixed extra delay on B, round robin still sent {share(rd_h, 'B'):.1f}% (HTTP) and {share(rd_g, 'B'):.1f}% (gRPC) of calls to B, "
           f"so mean latency was {lat(rd_h)} ms (HTTP) and {lat(rd_g)} ms (gRPC). Least request sent B only {share(ld_h, 'B'):.1f}% and {share(ld_g, 'B'):.1f}%, "
           f"and mean latency fell to {lat(ld_h)} ms and {lat(ld_g)} ms. p95 stays near the delay as long as B still gets more than 5% of calls, "
           "so mean and the share of slow calls are the better comparison here.", "Least request vs round robin.")
f_h, f_g = R[("failure", "http")], R[("failure", "grpc")]
if f_h and f_g:
    extra = ""
    if FAIL and FAIL.get("seconds_to_remove") is not None:
        extra = (f" Envoy took {FAIL['seconds_to_remove']} s from the stop to remove B and {FAIL.get('seconds_to_recover')} s from the restart to put it back.")
    bullet(f" B was stopped at t = 15 s and started again at t = 40 s of a {f_h['duration_s']:g} s run. HTTP had {f_h['failures']} failures of "
           f"{f_h['requests_sent']} requests and gRPC {f_g['failures']} of {f_g['requests_sent']}; all failures were in the seconds right after the stop, "
           f"before the health check marked B unhealthy.{extra} Because retries are off, these requests were lost, not retried. "
           f"After the restart B received its share again.", "Failure and recovery.")

heading("C4. Distribution checked against the Envoy access log", 2)
para("A short round-robin run (20 requests per second for 15 s per interface) was checked against Envoy's own access log. The client "
     "counts which replica answered each request; python scripts/log_search.py distribution counts the Envoy access-log events per "
     "replica in Elasticsearch. Both are shown below.")
_dist = os.path.join(RESULTS, "distribution.txt")
if os.path.exists(_dist):
    _who = iter(["HTTP", "gRPC"])
    for _line in open(_dist, encoding="utf-8-sig", errors="replace").read().splitlines():
        if _line.strip():
            if _line.strip().startswith("served by"):
                _line = f"{next(_who, ''):5s} " + _line.strip()
            code(_line)
else:
    MISSING.append("results/distribution.txt")
    para("[missing: results/distribution.txt  (see README: distribution check)]", color="C00000", size=9)
figure("02_grafana_rr.png", "Figure 6. Grafana during round robin: equal request rate and share per replica for HTTP and gRPC.")
figure("03_grafana_weighted.png", "Figure 7. Grafana during 2:1:1 weights.")
figure("04_grafana_delay.png", "Figure 8. Grafana during least request with a delay on B: B's share and latency.")
figure("05_grafana_failure.png", "Figure 9. Grafana during the failure run: healthy endpoints drop from 3 to 2 and return to 3.")
figure("08_envoy_clusters.png", "Figure 10. Envoy /clusters while B was paused: B is marked /failed_active_hc in both the HTTP and the gRPC cluster, A and C stay healthy.", width_cm=12)

# ---------------------------------------------------------------- conclusions
heading("Conclusions", 1)
bullet(" Round robin is a good default when requests cost about the same and replicas are the same size. Weighted round robin fits "
       "replicas of different capacity. Least request is better when work per request varies or one replica is slower, because it "
       "avoids replicas that already have many requests in flight. For this service the HTTP and gRPC operations are both short and "
       "similar, so round robin is enough; least request is the safer choice for HTTP when some jobs can be slow.", "Which strategy for HTTP and gRPC.")
bullet(" Long-running or streaming calls (for example uploading or generating many invoices in one call) make load very uneven "
       "per connection, so least request, or a per-call limit, matters more. Requests that must reach the same replica (a cache, a session) "
       "would need consistent hashing on a header, at the cost of a less even spread. A single-node database such as SQLite would "
       "become the bottleneck with write-heavy traffic, whatever the balancing policy.", "A different workload.")
bullet(" Envoy is a single point of failure in this design. If it stops, clients get connection refused on ports 8080 and 8081 even "
       "though A, B and C are still healthy, and nothing retries for them. Prometheus keeps scraping the replicas directly, so the dashboards "
       "keep showing the replicas but no traffic. The fix is to run more than one Envoy behind a stable address (DNS, a virtual IP or a cloud load balancer) "
       "and to restart Envoy automatically; its configuration is a generated file, so a new instance starts from the same state.", "What happens if Envoy stops.")
bullet(" The Flask development server closes the connection after every request, which made Envoy open a new upstream connection "
       "per call, so the replicas now run behind waitress. Envoy's default no-traffic health-check interval of 60 s hid a dead replica "
       "for a minute until it was set to the 2 s interval. An HTTP health check cannot be used for the gRPC cluster, because Envoy "
       "speaks HTTP/2 to it, so the gRPC cluster uses the gRPC health protocol.", "Problems found while testing.")

doc.add_page_break()
heading("What Is Submitted and How to Reproduce", 1)
table([
    ["Item", "File"],
    ["Code and Compose files", "docker-compose.yml, Dockerfile, app/ (app.py, grpc_server.py, job_store.py, obs.py, set_delay.py)"],
    ["Envoy configuration", "envoy/make_envoy.py (generator), envoy/envoy.yaml (selected config)"],
    ["Fixed-rate test client", "loadtest.py (open loop), experiments.py (runs every scenario), consistency_check.py"],
    ["Prometheus and Grafana", "prometheus/prometheus.yml, grafana/dashboards/a3-load-balancing.json (exported dashboard)"],
    ["Logs", "filebeat/filebeat.yml, scripts/log_search.py, scripts/setup_kibana.py"],
    ["README with setup, experiment and recovery commands", "README.md, LINKS.md"],
    ["Results", "results/*.json, results/summary.md"],
], widths=[5.5, 11.5])
para("To reproduce: run python envoy/make_envoy.py --policy a_only, then docker compose up -d --build --scale app=3, wait about a minute, "
     "run python scripts/setup_kibana.py, then python experiments.py run all and open the Grafana dashboard at "
     "http://localhost:3000/d/a3-load-balancing with the time range set to the last 15 minutes.")

doc.save(OUT)
print(f"wrote {OUT}")
if MISSING:
    print("\nNot found yet (shown in red in the document):")
    for m in dict.fromkeys(MISSING):
        print("  -", m)
