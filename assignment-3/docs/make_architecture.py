"""Draws docs/architecture.png (used by the report). Run: python docs/make_architecture.py (needs matplotlib)."""
import os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch

fig, ax = plt.subplots(figsize=(10, 5.2), dpi=160)
ax.set_xlim(0, 100); ax.set_ylim(0, 52); ax.axis("off")

def box(x, y, w, h, text, fc="#EEF2F7", ec="#44546A", fs=9, bold=False):
    ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.3,rounding_size=1.2", fc=fc, ec=ec, lw=1.2))
    ax.text(x + w / 2, y + h / 2, text, ha="center", va="center", fontsize=fs, fontweight="bold" if bold else "normal")

def arrow(x1, y1, x2, y2, style="-|>", ls="-", color="#44546A", lw=1.3):
    ax.add_patch(FancyArrowPatch((x1, y1), (x2, y2), arrowstyle=style, mutation_scale=11, lw=lw, color=color, linestyle=ls))

box(1, 36, 15, 10, "Test client\nloadtest.py\nPostman", fc="#FFF4E0", ec="#B7791F")
box(22, 32, 28, 18, "Envoy\nHTTP listener :8080\ngRPC listener :8081 (HTTP/2)\nactive health checks\nJSON access log", fc="#E3F0FF", ec="#2B6CB0", fs=8.5)
box(60, 40, 16, 8, "Replica A\na3-app-1", fc="#E6F6EA", ec="#2F855A", bold=True)
box(60, 28, 16, 8, "Replica B\na3-app-2", fc="#E6F6EA", ec="#2F855A", bold=True)
box(60, 16, 16, 8, "Replica C\na3-app-3", fc="#E6F6EA", ec="#2F855A", bold=True)
box(82, 26, 16, 14, "Shared volume\njobs.db\n(jobs, idempotency\nkeys, rate-limit hits)", fc="#F3E8FF", ec="#6B46C1")

arrow(16, 41, 22, 41); arrow(16, 38, 22, 38)
ax.text(19, 43, "HTTP / gRPC", fontsize=7, ha="center")
arrow(50, 44, 60, 44)
ax.text(55, 45.4, "Part A: only A", fontsize=7, ha="center")
arrow(50, 36, 60, 32, ls="--"); arrow(50, 33, 60, 21, ls="--")
ax.text(52.5, 27.5, "Parts C/D", fontsize=7, ha="center", rotation=-35)
for y in (44, 32, 20):
    arrow(76, y, 82, 33, color="#6B46C1", lw=1)

box(26, 3, 20, 8, "Prometheus  ->  Grafana\n(scrapes A, B, C and Envoy directly)", fc="#FDECEC", ec="#C53030", fs=8)
box(56, 3, 24, 8, "Filebeat -> Elasticsearch -> Kibana\n(app-A/B/C.log + Envoy access.log)", fc="#FDECEC", ec="#C53030", fs=8)
arrow(46, 9, 60, 17, style="-|>", ls=":", color="#C53030", lw=1)
arrow(36, 11, 36, 32, style="-|>", ls=":", color="#C53030", lw=1)
arrow(68, 11, 68, 16, style="-|>", ls=":", color="#C53030", lw=1)
ax.text(1, 6, "dotted red = observability\n(not on the request path)", fontsize=7, color="#C53030", va="center")
ax.set_title("Assignment 3 architecture", fontsize=11, fontweight="bold", loc="left")
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "architecture.png")
fig.savefig(out, bbox_inches="tight"); print("wrote", out)
