"""Keep provisioned dashboard queries aligned with the HTTP metrics contract."""
import json
import re
from pathlib import Path

from vsem_fms.app.core.metrics import HTTPMetrics


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "monitoring/grafana/dashboards/fms-overview.json"


def test_dashboard_queries_reference_real_http_metrics():
    metrics = HTTPMetrics()
    metrics.requests.labels("GET", "/test", "200", "completed").inc()
    metrics.duration.labels("GET", "/test").observe(0.01)
    metrics.received_bytes.labels("GET", "/test").inc(1)
    metrics.sent_bytes.labels("GET", "/test").inc(1)
    available = {sample.name: set(sample.labels) for family in metrics.registry.collect() for sample in family.samples}
    available["up"] = {"job", "instance"}
    for labels in available.values():
        labels.update({"job", "instance"})

    queried = set()
    for panel in json.loads(DASHBOARD.read_text())["panels"]:
        for target in panel["targets"]:
            for metric, selectors in re.findall(r'(fms_http_\w+|up)\{([^}]+)\}', target["expr"]):
                queried.add(metric)
                assert metric in available
                assert 'job="vsem-fms"' in selectors
                assert set(re.findall(r'(\w+)\s*(?:=~|!~|!=|=)', selectors)) <= available[metric]
    assert {"up", "fms_http_requests_total", "fms_http_request_duration_seconds_bucket", "fms_http_requests_in_progress", "fms_http_request_body_bytes_total", "fms_http_response_body_bytes_total"} <= queried


def test_dashboard_layout_and_datasource_are_consistent():
    dashboard = json.loads(DASHBOARD.read_text())
    assert dashboard["uid"] == "vsem-fms-overview"
    assert len({panel["id"] for panel in dashboard["panels"]}) == len(dashboard["panels"])
    occupied = set()
    for panel in dashboard["panels"]:
        pos = panel["gridPos"]
        assert 0 <= pos["x"] < pos["x"] + pos["w"] <= 24
        assert pos["y"] >= 0 and pos["h"] > 0
        cells = {(x, y) for x in range(pos["x"], pos["x"] + pos["w"]) for y in range(pos["y"], pos["y"] + pos["h"])}
        assert not occupied.intersection(cells)
        occupied.update(cells)
        assert panel["datasource"]["uid"] == "fms-prometheus"
        assert all(target["datasource"]["uid"] == "fms-prometheus" for target in panel["targets"])
