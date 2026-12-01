"""Measure HTTP request lifetimes without buffering request or response bodies."""
from time import perf_counter

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from vsem_fms.app.core.metrics import HTTPMetrics


_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"})


class MetricsMiddleware:
    def __init__(self, app: ASGIApp, metrics: HTTPMetrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Scrapes (including failed authentication) must not change their own metrics.
        if scope["type"] != "http" or scope.get("path") in {
            "/metrics", f"{scope.get('root_path', '').rstrip('/')}/metrics",
        }:
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "OTHER")
        if method not in _METHODS:
            method = "OTHER"
        started = perf_counter()
        status = "0"
        completed = False
        received_bytes = 0
        sent_bytes = 0

        async def measured_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
            return message

        async def measured_send(message: Message) -> None:
            nonlocal status, completed, sent_bytes
            await send(message)
            if message["type"] == "http.response.start":
                status = str(message["status"])
            elif message["type"] == "http.response.body":
                sent_bytes += len(message.get("body", b""))
                if not message.get("more_body", False):
                    completed = True
            elif message["type"] == "http.response.pathsend":
                # An optional ASGI extension delegates file transfer to the server.
                # Its byte count is not available to this middleware.
                completed = True

        self.metrics.in_progress.inc()
        try:
            await self.app(scope, measured_receive, measured_send)
        except Exception:
            # Starlette's outer error middleware sends the generated 500 response.
            if status == "0":
                status = "500"
            raise
        finally:
            self.metrics.in_progress.dec()
            # FastAPI sets the matched route in the scope. Never label raw paths.
            route = getattr(scope.get("route"), "path", None) or "__unmatched__"
            self.metrics.requests.labels(method, route, status, "completed" if completed else "aborted").inc()
            self.metrics.duration.labels(method, route).observe(perf_counter() - started)
            self.metrics.received_bytes.labels(method, route).inc(received_bytes)
            self.metrics.sent_bytes.labels(method, route).inc(sent_bytes)
