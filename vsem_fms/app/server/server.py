import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from vsem_fms.app.config import settings
from vsem_fms.app.constants import DOCS_URL, OPENAPI_URL, REDOC_URL, ROOT_API
from vsem_fms.app.core.logging import logger
from vsem_fms.app.core.metrics import HTTPMetrics
from vsem_fms.app.core.readiness import StorageReadiness
from vsem_fms.app.core.quotas import StorageQuotas
from vsem_fms.app.core.rate_limit import SlidingWindowRateLimiter
from vsem_fms.app.exceptions.file_exceptions import (
    StorageBackendError, StorageConflictError, StorageTimeoutError, StorageUnavailableError,
)
from vsem_fms.app.middlewares.log_requests_middleware import log_requests_middleware
from vsem_fms.app.middlewares.metrics_middleware import MetricsMiddleware
from vsem_fms.app.middlewares.slash_trailing_middleware import trailing_slash_handler_middleware
from vsem_fms.app.routes import delete, get_file, get_files_list, health, metadata, metrics, ping, quotas, upload
from vsem_fms.app.storage.dependencies import storage_lifespan


async def storage_error_handler(request: Request, exc: StorageBackendError) -> JSONResponse:
    """Return a safe error response before response headers have been sent."""
    status_code = {
        StorageConflictError: 409,
        StorageTimeoutError: 504,
        StorageUnavailableError: 503,
    }.get(type(exc), 502)
    return JSONResponse(status_code=status_code, content={"detail": exc.detail})


class Server:
    """Configure and run the FastAPI server."""

    def __init__(self) -> None:
        self.server = self.__create_server()

    def __create_server(self) -> FastAPI:
        server = FastAPI(
            lifespan=storage_lifespan,
            title=settings.TITLE,
            docs_url=DOCS_URL,
            redoc_url=REDOC_URL,
            openapi_url=OPENAPI_URL,
            description=settings.DESCRIPTION,
            version=settings.VERSION,
            contact=settings.CONTACT,
            license_info=settings.LICENCE_INFO,
        )
        server.add_exception_handler(StorageBackendError, storage_error_handler)
        self._setup_middlewares(server)
        self._register_routes(server)
        server.state.storage_readiness = StorageReadiness()
        server.state.rate_limiter = SlidingWindowRateLimiter()
        server.state.storage_quotas = StorageQuotas()
        server.include_router(health.router, prefix=ROOT_API)
        if settings.METRICS_ENABLED:
            server.state.http_metrics = HTTPMetrics()
            server.add_middleware(MetricsMiddleware, metrics=server.state.http_metrics)
            server.include_router(metrics.router)
        logger.info("Server initialized: {} {}", settings.TITLE, settings.VERSION)
        return server

    def _setup_middlewares(self, app: FastAPI) -> None:
        app.middleware("http")(trailing_slash_handler_middleware)
        app.middleware("http")(log_requests_middleware)

    def _register_routes(self, app: FastAPI) -> None:
        for router in [upload.router, metadata.router, get_files_list.router, get_file.router, delete.router, quotas.router, ping.router]:
            responses = {} if router is ping.router else {
                429: {
                    "description": "API key rate limit exceeded",
                    "headers": {"Retry-After": {
                        "description": "Seconds until the next request may be admitted",
                        "schema": {"type": "integer", "minimum": 1},
                    }},
                },
                502: {"description": "Storage backend request failed"},
                503: {"description": "Storage backend temporarily unavailable"},
                504: {"description": "Storage backend request timed out"},
            }
            app.include_router(router, prefix=ROOT_API, responses=responses)

    def run_server(self, port: int | None = None, host: str | None = None) -> None:
        server_port = port if port is not None else settings.SERVER_PORT
        server_host = host if host is not None else settings.SERVER_HOST
        logger.info("Starting server on http://{}:{}", server_host, server_port)
        uvicorn.run(self.server, host=server_host, port=server_port)
