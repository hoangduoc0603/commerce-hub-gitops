#!/usr/bin/env bash
# Rà RAM từng container trên lab: limit, request, working set hiện tại, đỉnh working set và đỉnh RSS trong một khoảng,
# số lần restart. Dùng để đặt lại limit theo quy tắc của ADR-0004 (xét lại 2026-11-29): limit không dưới đỉnh working
# set × 1,3, làm tròn lên bội 32 Mi, chỉ cho thành phần mà tải không tăng theo giai đoạn. Cột `de_xuat` in mức tối thiểu đó;
# thành phần có tải tăng (PostgreSQL, Prometheus, Collector, Envoy proxy) vẫn phải xét tay.
#
# Chạy lại ở các mốc: sau khi Kafka lên (ticket 15), lúc đóng mỗi giai đoạn. Ghi kết quả vào bản ghi thí nghiệm.
#
# Đọc Prometheus qua service proxy của apiserver (không cần port-forward). Đỉnh chỉ đúng trong phạm vi dữ liệu
# Prometheus còn giữ (retention 15 ngày, mất khi PVC bị dựng lại): script in số giờ dữ liệu thật ở dòng đầu.
# Working set gồm cả page cache đang hoạt động; so với RSS để biết phần nào kernel thu hồi được (ví dụ WAL của Tempo).
#
# Chạy: scripts/memory-audit.sh [khoảng]     ví dụ: scripts/memory-audit.sh 7d   (mặc định 7d)
# Cần: kubectl trỏ vào cụm lab, python3.
set -euo pipefail
WINDOW="${1:-7d}"

python3 - "$WINDOW" <<'EOF'
import json, math, subprocess, sys, time, urllib.parse

window = sys.argv[1]
PROXY = "/api/v1/namespaces/observability/services/http:kube-prometheus-stack-prometheus:9090/proxy/api/v1/query?query="

def query(expr):
    out = subprocess.check_output(["kubectl", "get", "--raw", PROXY + urllib.parse.quote(expr)])
    return json.loads(out)["data"]["result"]

def by_container(expr):
    return {(r["metric"].get("namespace"), r["metric"].get("pod"), r["metric"].get("container")): float(r["value"][1])
            for r in query(expr)}

lowest = float(query("min(prometheus_tsdb_lowest_timestamp_seconds)")[0]["value"][1])
print(f"# Dữ liệu Prometheus: {(time.time() - lowest) / 3600:.0f} giờ; khoảng xét: {window}")

sel = 'container!="",container!="POD"'
limit = by_container('max by (namespace,pod,container)(kube_pod_container_resource_limits{resource="memory"})')
request = by_container('max by (namespace,pod,container)(kube_pod_container_resource_requests{resource="memory"})')
current = by_container(f"max by (namespace,pod,container)(container_memory_working_set_bytes{{{sel}}})")
peak = by_container(f"max by (namespace,pod,container)(max_over_time(container_memory_working_set_bytes{{{sel}}}[{window}]))")
peak_rss = by_container(f"max by (namespace,pod,container)(max_over_time(container_memory_rss{{{sel}}}[{window}]))")
restarts = by_container(f"max by (namespace,pod,container)(increase(kube_pod_container_status_restarts_total[{window}]))")

MI = 2 ** 20
rows = []
for key, cur in current.items():
    lim = limit.get(key, 0) / MI
    pk = peak.get(key, 0) / MI
    proposal = math.ceil(pk * 1.3 / 32) * 32 if lim else 0
    rows.append((*key, request.get(key, 0) / MI, lim, cur / MI, pk, peak_rss.get(key, 0) / MI,
                 restarts.get(key, 0), proposal))

# Có limit trước, xếp theo phần thừa (limit − đỉnh) giảm dần; không có limit xếp cuối theo đỉnh.
rows.sort(key=lambda r: (0, -(r[4] - r[6])) if r[4] else (1, -r[6]))
print(f"{'namespace':20} {'pod':45} {'container':30} {'req':>6} {'limit':>6} {'cur':>6} {'dinh':>6} {'dinhRSS':>7} "
      f"{'restart':>7} {'de_xuat':>7} {'dinh/lim':>8}")
for ns, pod, c, req, lim, cur, pk, rss, rst, prop in rows:
    pct = f"{pk / lim:7.0%}" if lim else "      -"
    print(f"{ns[:20]:20} {pod[:45]:45} {c[:30]:30} {req:6.0f} {lim:6.0f} {cur:6.0f} {pk:6.0f} {rss:7.0f} "
          f"{rst:7.0f} {prop or '-':>7} {pct:>8}")
EOF
