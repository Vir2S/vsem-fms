"""Verify the running Compose monitoring stack using only the standard library."""
import base64
import json
import os
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
PROMETHEUS = f"http://127.0.0.1:{os.getenv('FMS_PROMETHEUS_PORT', '9090')}"
GRAFANA = f"http://127.0.0.1:{os.getenv('FMS_GRAFANA_PORT', '3000')}"
FMS = f"http://127.0.0.1:{os.getenv('SERVER_PORT', '5000')}"


def get_json(url: str, headers: dict[str, str] | None = None) -> dict:
    with urlopen(Request(url, headers=headers or {}), timeout=5) as response:
        return json.load(response)


def query(base: str, expression: str, headers: dict[str, str] | None = None) -> list:
    payload = get_json(f"{base}/api/v1/query?{urlencode({'query': expression})}", headers)
    if payload.get("status") != "success":
        raise RuntimeError("Prometheus query failed")
    return payload["data"]["result"]


def wait_for(predicate, description: str, timeout: int = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                print(f"OK: {description}", flush=True)
                return
        except (URLError, TimeoutError, ConnectionError, ValueError, KeyError):
            pass
        time.sleep(2)
    raise RuntimeError(f"Timed out: {description}")


def main() -> None:
    password = (ROOT / "secrets/grafana_admin_password").read_text().strip()
    authorization = base64.b64encode(f"admin:{password}".encode()).decode()
    headers = {"Authorization": f"Basic {authorization}"}
    selector = 'up{job="vsem-fms"}'
    wait_for(lambda: get_json(f"{FMS}/api/v1/health/live")["status"] == "alive", "FMS liveness")
    wait_for(lambda: any(float(row["value"][1]) == 1 for row in query(PROMETHEUS, selector)), "Authenticated Prometheus scrape")
    # Generate a real HTTP sample and wait for its next scrape.
    get_json(f"{FMS}/api/v1/health/live")
    wait_for(lambda: any(float(row["value"][1]) > 0 for row in query(
        PROMETHEUS, 'fms_http_requests_total{job="vsem-fms",route="/api/v1/health/live",status="200"}'
    )), "FMS request counter scraped")
    wait_for(lambda: get_json(f"{GRAFANA}/api/health")["database"] == "ok", "Grafana health")
    wait_for(lambda: get_json(f"{GRAFANA}/api/datasources/uid/fms-prometheus", headers)["url"] == "http://prometheus:9090", "Provisioned datasource")
    wait_for(lambda: get_json(f"{GRAFANA}/api/dashboards/uid/vsem-fms-overview", headers)["dashboard"]["uid"] == "vsem-fms-overview", "Provisioned dashboard")
    proxy = f"{GRAFANA}/api/datasources/proxy/uid/fms-prometheus"
    wait_for(lambda: any(float(row["value"][1]) == 1 for row in query(proxy, selector, headers)), "Grafana datasource query")
    dashboard = json.loads((ROOT / "grafana/dashboards/fms-overview.json").read_text())
    for panel in dashboard["panels"]:
        for target in panel["targets"]:
            query(PROMETHEUS, target["expr"].replace("$__rate_interval", "1m"))
    print("OK: All dashboard PromQL expressions accepted", flush=True)


if __name__ == "__main__":
    main()
