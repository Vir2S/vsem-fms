"""Process-local Prometheus metrics with bounded HTTP labels."""
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram


class HTTPMetrics:
    """Own the collectors for one application instance."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "fms_http_requests_total",
            "HTTP requests by route, response status and completion outcome.",
            ("method", "route", "status", "outcome"),
            registry=self.registry,
        )
        self.duration = Histogram(
            "fms_http_request_duration_seconds",
            "HTTP request lifetime including streamed response delivery.",
            ("method", "route"),
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
            registry=self.registry,
        )
        self.in_progress = Gauge(
            "fms_http_requests_in_progress",
            "HTTP requests currently being handled by this application instance.",
            registry=self.registry,
        )
        self.received_bytes = Counter(
            "fms_http_request_body_bytes_total",
            "Request body bytes consumed by the ASGI application.",
            ("method", "route"),
            registry=self.registry,
        )
        self.sent_bytes = Counter(
            "fms_http_response_body_bytes_total",
            "Response body bytes handed to the ASGI server.",
            ("method", "route"),
            registry=self.registry,
        )
