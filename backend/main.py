import asyncio
from fastapi import FastAPI
from fastapi import Request
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Scope, Receive, Send
from pydantic import BaseModel, Field
from pydantic import ConfigDict
from pydantic import field_validator, model_validator
from typing import Annotated, List, Optional
from contextlib import asynccontextmanager
from functools import partial
import logging
import math
import os
import threading
import time
from uuid import uuid4

import anyio

from query_overpass_surface import (
    OverpassError,
    query_overpass_surface,
)
from ors_route_service import (
    ORSConfigError,
    ORSError,
    SurfaceDataError,
    extract_route_payload,
    extract_surface_payload,
    fetch_ors_route,
    is_api_key_configured,
)
from quota_accounting import (
    PersistentQuotaAccountant,
    QuotaRejected,
    normalize_client_id,
)
from quota_store import (
    AzureBlobQuotaStore,
    JournalSnapshot,
    QuotaJournalStore,
    QuotaStoreError,
)
from route_guard import RouteGuard

logger = logging.getLogger(__name__)
# uvicorn configures this logger at INFO, so the startup line is visible.
startup_logger = logging.getLogger("uvicorn.error")

route_guard = RouteGuard()


class UnconfiguredQuotaStore:
    async def read(self, *, timeout: float) -> JournalSnapshot:
        raise QuotaStoreError("Quota journal storage is not configured")

    async def write(self, body: bytes, *, etag: str, timeout: float) -> None:
        raise QuotaStoreError("Quota journal storage is not configured")


def _create_quota_accountant() -> PersistentQuotaAccountant:
    connection_string = os.environ.get("AZURE_STORAGE_CONNECTION_STRING", "").strip()
    if not connection_string:
        store: QuotaJournalStore = UnconfiguredQuotaStore()
    else:
        store = AzureBlobQuotaStore.from_connection_string(
            connection_string,
            container_name=os.environ.get("ROUTE_QUOTA_CONTAINER", "route-quota"),
            blob_name=os.environ.get("ROUTE_QUOTA_BLOB", "journal.json"),
        )
    return PersistentQuotaAccountant(store)


quota_accountant: Optional[PersistentQuotaAccountant] = None
_quota_accountant_lock = threading.Lock()


def _get_quota_accountant() -> PersistentQuotaAccountant:
    global quota_accountant
    if quota_accountant is None:
        with _quota_accountant_lock:
            if quota_accountant is None:
                quota_accountant = _create_quota_accountant()
    return quota_accountant


EXPECTED_LIMIT_CODES = frozenset({
    "route_busy",
    "route_rate_limited",
    "quota_check_rate_limited",
    "browser_quota_exhausted",
    "public_quota_exhausted",
})


class _LimitLogBucket:
    def __init__(self) -> None:
        self.suppressed_count = 0
        self.timer: threading.Timer


class LimitLogAggregator:
    """Log the first rejection and summarize following same-code events."""

    def __init__(self, *, window_seconds: float = 10.0) -> None:
        self._window_seconds = window_seconds
        self._lock = threading.Lock()
        self._buckets: dict[str, _LimitLogBucket] = {}

    def record(self, code: str, fields: dict[str, object]) -> None:
        if code == "client_id_required":
            self._emit_event(fields)
            return

        with self._lock:
            bucket = self._buckets.get(code)
            if bucket is not None:
                bucket.suppressed_count += 1
                return

            self._emit_event(fields)
            bucket = _LimitLogBucket()
            timer = threading.Timer(
                self._window_seconds,
                self._flush,
                args=(code, bucket),
            )
            timer.daemon = True
            bucket.timer = timer
            self._buckets[code] = bucket
            timer.start()

    def _flush(self, code: str, expected_bucket: _LimitLogBucket) -> None:
        with self._lock:
            if self._buckets.get(code) is not expected_bucket:
                return
            del self._buckets[code]
            count = expected_bucket.suppressed_count
        if count:
            startup_logger.info(
                "[route-quota] summary code=%s interval_seconds=%s count=%s",
                code,
                self._window_seconds,
                count,
            )

    @staticmethod
    def _emit_event(fields: dict[str, object]) -> None:
        startup_logger.info(
            "[route-quota] request_id=%s code=%s http_status=%s "
            "retry_after_seconds=%s duration_seconds=%s "
            "conditional_write_conflicts=%s ors_call_started=%s "
            "reservation_outcome=%s lock_wait_ms=%s reservation_ms=%s",
            fields["request_id"],
            fields["code"],
            fields["http_status"],
            fields["retry_after_seconds"],
            fields["duration_seconds"],
            fields["conditional_write_conflicts"],
            fields["ors_call_started"],
            fields["reservation_outcome"],
            fields["lock_wait_ms"],
            fields["reservation_ms"],
        )


limit_log_aggregator = LimitLogAggregator()


def _log_route_event(
    *,
    request_id: str,
    code: str,
    http_status: int,
    retry_after: Optional[int],
    started_at: float,
    conditional_write_conflicts: int,
    ors_call_started: bool,
    reservation_outcome: str,
    failure_kind: Optional[str] = None,
    lock_wait_ms: Optional[float] = None,
    reservation_ms: Optional[float] = None,
) -> None:
    fields: dict[str, object] = {
        "request_id": request_id,
        "code": code,
        "http_status": http_status,
        "retry_after_seconds": retry_after,
        "duration_seconds": round(time.monotonic() - started_at, 6),
        "conditional_write_conflicts": conditional_write_conflicts,
        "ors_call_started": ors_call_started,
        "reservation_outcome": reservation_outcome,
        "lock_wait_ms": lock_wait_ms,
        "reservation_ms": reservation_ms,
    }
    if code in EXPECTED_LIMIT_CODES or code == "client_id_required":
        limit_log_aggregator.record(code, fields)
    elif code == "route_completed" and http_status == 200:
        startup_logger.info(
            "[route-quota] request_id=%s code=%s http_status=%s "
            "retry_after_seconds=%s duration_seconds=%s "
            "conditional_write_conflicts=%s ors_call_started=%s "
            "reservation_outcome=%s lock_wait_ms=%s reservation_ms=%s",
            *fields.values(),
        )
    elif failure_kind in {"journal_corrupt", "unexpected"}:
        startup_logger.error(
            "[route-quota] request_id=%s code=%s http_status=%s "
            "retry_after_seconds=%s duration_seconds=%s "
            "conditional_write_conflicts=%s ors_call_started=%s "
            "reservation_outcome=%s lock_wait_ms=%s reservation_ms=%s failure_kind=%s",
            *fields.values(),
            failure_kind,
        )
    else:
        startup_logger.warning(
            "[route-quota] request_id=%s code=%s http_status=%s "
            "retry_after_seconds=%s duration_seconds=%s "
            "conditional_write_conflicts=%s ors_call_started=%s "
            "reservation_outcome=%s lock_wait_ms=%s reservation_ms=%s%s",
            *fields.values(),
            f" failure_kind={failure_kind}" if failure_kind else "",
        )


def _route_api_enabled() -> bool:
    return os.environ.get("ENABLE_ROUTE_API") == "1"


@asynccontextmanager
async def lifespan(app: FastAPI):
    startup_logger.info(
        "Route API startup: route_api_enabled=%s ors_key_configured=%s",
        str(_route_api_enabled()).lower(),
        str(is_api_key_configured()).lower(),
    )
    yield


app = FastAPI(lifespan=lifespan)

class LegacySurfaceMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and scope["path"] == "/analyze-surface"
            and os.environ.get("ENABLE_LEGACY_SURFACE") != "1"
        ):
            response = JSONResponse(
                status_code=404,
                content={"detail": {
                    "code": "legacy_endpoint_disabled",
                    "message": "This endpoint is disabled",
                }},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(LegacySurfaceMiddleware)

# Enable CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "https://icy-dune-080042c1e.3.azurestaticapps.net",
    ],
    allow_credentials=False,
    allow_methods=["*"],   # or ["POST", "OPTIONS"]
    allow_headers=["*"],   # to allow Content-Type
    expose_headers=["Retry-After"],
)

class LineString(BaseModel):
    type: str
    coordinates: List[Annotated[List[float], Field(min_length=2)]]


class RouteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: Annotated[List[float], Field(min_length=2, max_length=2)]
    end: Annotated[List[float], Field(min_length=2, max_length=2)]
    profile: str = "cycling-regular"

    @staticmethod
    def _validate_point(point: List[float], *, name: str) -> List[float]:
        if not isinstance(point, list) or len(point) != 2:
            raise ValueError(f"{name} must be [lon, lat]")

        lon_raw, lat_raw = point[0], point[1]
        if isinstance(lon_raw, bool) or isinstance(lat_raw, bool):
            raise ValueError(f"{name} must contain numeric coordinates")

        if not isinstance(lon_raw, (int, float)) or not isinstance(lat_raw, (int, float)):
            raise ValueError(f"{name} must contain numeric coordinates")

        lon = float(lon_raw)
        lat = float(lat_raw)

        if not math.isfinite(lon) or not math.isfinite(lat):
            raise ValueError(f"{name} must contain finite coordinates")

        if lon < -180.0 or lon > 180.0:
            raise ValueError(f"{name}.lon is out of range [-180, 180]")
        if lat < -90.0 or lat > 90.0:
            raise ValueError(f"{name}.lat is out of range [-90, 90]")

        return [lon, lat]

    @field_validator("start", mode="before")
    @classmethod
    def validate_start(cls, value):
        return cls._validate_point(value, name="start")

    @field_validator("end", mode="before")
    @classmethod
    def validate_end(cls, value):
        return cls._validate_point(value, name="end")

    @model_validator(mode="after")
    def validate_distinct_points(self):
        if self.start[0] == self.end[0] and self.start[1] == self.end[1]:
            raise ValueError("start and end must be different points")
        return self


def _route_envelope(status: str, route, surface, error):
    return {
        "status": status,
        "mode": "live",
        "route": route,
        "surface": surface,
        "error": error,
    }


def _route_rejection(
    status_code: int, code: str, message: str, retry_after=None, *, warn: bool = False
):
    if warn:
        logger.warning(
            "[route-guard] rejected code=%s status=%s retry_after=%s",
            code, status_code, retry_after,
        )
    return JSONResponse(
        status_code=status_code,
        content=_route_envelope(
            status="error",
            route=None,
            surface=None,
            error={"code": code, "message": message},
        ),
        headers={"Retry-After": str(retry_after)} if retry_after is not None else None,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path == "/api/v1/route":
        if not _route_api_enabled():
            return _route_rejection(
                503, "routes_disabled", "Route API is disabled"
            )
        return JSONResponse(
            status_code=422,
            content=_route_envelope(
                status="error",
                route=None,
                surface=None,
                error={
                    "code": "invalid_request",
                    "message": "Invalid request payload",
                },
            ),
        )

    return await request_validation_exception_handler(request, exc)

@app.get("/")
def read_root():
    return {"message": "Welcome to the Bike Route API"}

@app.post("/analyze-surface")
def analyze_surface(data: LineString):
    if not data.coordinates:
        raise HTTPException(status_code=400, detail={"code": "empty_coordinates", "message": "No coordinates provided"})

    lat, lon = data.coordinates[0][1], data.coordinates[0][0]
    try:
        result = query_overpass_surface(lat, lon)
        return result
    except OverpassError as exc:
        logger.warning("[analyze-surface] %s (%s)", exc.code, str(exc))
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": exc.code,
                "message": str(exc),
            },
        ) from exc


@app.post("/api/v1/route")
async def route_with_surface(data: RouteRequest, request: Request):
    request_id = str(uuid4())
    started_at = time.monotonic()
    if not _route_api_enabled():
        return _route_rejection(503, "routes_disabled", "Route API is disabled")

    if data.profile != "cycling-regular":
        return JSONResponse(
            status_code=422,
            content=_route_envelope(
                status="error",
                route=None,
                surface=None,
                error={
                    "code": "invalid_request",
                    "message": "Only profile='cycling-regular' is supported",
                },
            ),
        )

    if not is_api_key_configured():
        config_error = ORSConfigError()
        return _route_rejection(
            config_error.status_code, config_error.code, str(config_error)
        )

    client_header = request.headers.get("x-route-client")
    try:
        if client_header is None:
            raise QuotaRejected("client_id_required")
        client_id = normalize_client_id(client_header)
    except QuotaRejected as exc:
        _log_route_event(
            request_id=request_id,
            code=exc.code,
            http_status=400,
            retry_after=None,
            started_at=started_at,
            conditional_write_conflicts=0,
            ors_call_started=False,
            reservation_outcome="not_attempted",
        )
        return _route_rejection(400, "client_id_required", "Client ID is required")

    try:
        permit = await _get_quota_accountant().reserve(client_id)
    except QuotaRejected as exc:
        messages = {
            "route_busy": "A route request is already in progress",
            "route_rate_limited": "Route request limit reached",
            "quota_check_rate_limited": "Quota checks are rate limited",
            "browser_quota_exhausted": "Browser route limit reached",
            "public_quota_exhausted": "Public route limit reached",
            "quota_store_unavailable": "Route quota storage is unavailable",
        }
        status_code = 429 if exc.code != "quota_store_unavailable" else 503
        _log_route_event(
            request_id=request_id,
            code=exc.code,
            http_status=status_code,
            retry_after=exc.retry_after,
            started_at=started_at,
            conditional_write_conflicts=exc.conditional_write_conflicts,
            ors_call_started=False,
            reservation_outcome=exc.reservation_outcome,
            lock_wait_ms=exc.lock_wait_ms,
            reservation_ms=exc.reservation_ms,
            failure_kind=exc.failure_kind,
        )
        return _route_rejection(
            status_code,
            exc.code,
            messages[exc.code],
            retry_after=exc.retry_after,
        )

    start = (float(data.start[0]), float(data.start[1]))
    end = (float(data.end[0]), float(data.end[1]))
    ors_call_started = False

    try:
        ors_call_started = True
        ors_payload = await anyio.to_thread.run_sync(
            partial(
                fetch_ors_route,
                start=start,
                end=end,
                profile=data.profile,
            )
        )
        route_payload = extract_route_payload(ors_payload)
        surface_payload = extract_surface_payload(ors_payload)
        _log_route_event(
            request_id=request_id,
            code="route_completed",
            http_status=200,
            retry_after=None,
            started_at=started_at,
            conditional_write_conflicts=permit.conditional_write_conflicts,
            ors_call_started=True,
            reservation_outcome=permit.reservation_outcome,
            lock_wait_ms=permit.lock_wait_ms,
            reservation_ms=permit.reservation_ms,
        )
        return _route_envelope(
            status="ok",
            route=route_payload,
            surface=surface_payload,
            error=None,
        )
    except SurfaceDataError as exc:
        _log_route_event(
            request_id=request_id,
            code=exc.code,
            http_status=200,
            retry_after=None,
            started_at=started_at,
            conditional_write_conflicts=permit.conditional_write_conflicts,
            ors_call_started=ors_call_started,
            reservation_outcome=permit.reservation_outcome,
            lock_wait_ms=permit.lock_wait_ms,
            reservation_ms=permit.reservation_ms,
            failure_kind="surface",
        )
        return _route_envelope(
            status="partial",
            route=route_payload,
            surface=None,
            error={
                "code": exc.code,
                "message": str(exc),
            },
        )
    except ORSError as exc:
        _log_route_event(
            request_id=request_id,
            code=exc.code,
            http_status=exc.status_code,
            retry_after=None,
            started_at=started_at,
            conditional_write_conflicts=permit.conditional_write_conflicts,
            ors_call_started=ors_call_started,
            reservation_outcome=permit.reservation_outcome,
            lock_wait_ms=permit.lock_wait_ms,
            reservation_ms=permit.reservation_ms,
            failure_kind="ors",
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=_route_envelope(
                status="error",
                route=None,
                surface=None,
                error={"code": exc.code, "message": str(exc)},
            ),
        )
    except Exception:
        _log_route_event(
            request_id=request_id,
            code="internal_error",
            http_status=500,
            retry_after=None,
            started_at=started_at,
            conditional_write_conflicts=permit.conditional_write_conflicts,
            ors_call_started=ors_call_started,
            reservation_outcome=permit.reservation_outcome,
            lock_wait_ms=permit.lock_wait_ms,
            reservation_ms=permit.reservation_ms,
            failure_kind="unexpected",
        )
        return JSONResponse(
            status_code=500,
            content=_route_envelope(
                status="error",
                route=None,
                surface=None,
                error={
                    "code": "internal_error",
                    "message": "Unexpected internal error",
                },
            ),
        )
    finally:
        permit.release_slot()
