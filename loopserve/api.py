"""LoopServe text-to-SQL API.

Request path (each step timed, logged and exported as metrics):

    question -> input validation -> model inference -> SQL extraction
             -> SQL guard -> read-only SQLite execution -> response

Statuses returned in the body:
    ok               query ran and returned rows
    invalid_sql      the model produced SQL that doesn't parse / fit the schema
    unsafe_sql       the model produced SQL we refuse to run (writes, PRAGMA, ...)
    execution_error  SQLite rejected the query at run time
    timeout          the query ran longer than SQL_TIMEOUT_MS
    model_error      the model server failed (HTTP 503)
"""

from __future__ import annotations

import logging
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field

from loopserve import metrics as m
from loopserve.config import Settings, get_settings
from loopserve.executor import QueryError, QueryTimeout, execute_readonly
from loopserve.llm import LLMClient, LLMError, make_client
from loopserve.logging_utils import configure_logging
from loopserve.prompts import extract_sql
from loopserve.schema import schema_version
from loopserve.sql_guard import validate_sql

STATIC_DIR = Path(__file__).parent / "static"
log = logging.getLogger("loopserve.api")

WARMUP_QUESTION = "How many students are there?"


def warm_up(
    llm: LLMClient, done: threading.Event, *, slots: int = 1, interval_s: float = 1.0, sleep=time.sleep
) -> None:
    """Warm every llama-server slot as soon as the model is up, then set ``done``.

    A fresh llama-server processes the whole schema prompt on a slot's first request (5–8 s on CPU);
    later requests on that slot reuse its prompt cache. Each of its ``slots`` parallel slots (``-np``)
    has its own cache, so ``slots`` questions are sent at the same time to land one on each. With a
    single warm-up question, the second slot's first real request took ~8 s. Until ``done`` is set,
    /readyz reports not ready, so Kubernetes (and a canary rollout) sends no traffic to a cold model.
    The warm-up bypasses /api/query, so it never shows up in request metrics or logs as user traffic.
    """
    while not done.is_set():
        if llm.ready():
            t0 = time.perf_counter()
            try:
                with ThreadPoolExecutor(max_workers=slots) as pool:
                    list(pool.map(llm.generate, [WARMUP_QUESTION] * slots))
            except LLMError as e:
                log.warning("model warm-up failed, retrying", extra={"event": "warmup", "error": str(e)})
            else:
                ms = round((time.perf_counter() - t0) * 1000, 1)
                log.info("model warm-up done", extra={"event": "warmup", "warmup_ms": ms, "slots": slots})
                done.set()
                return
        sleep(interval_s)


class QueryRequest(BaseModel):
    # Strip first, so a whitespace-only question fails min_length instead of reaching the model empty.
    model_config = ConfigDict(str_strip_whitespace=True)

    question: str = Field(min_length=3, max_length=500)


class SqlOutcome:
    """Result of validating + executing one candidate SQL string."""

    def __init__(self, sql: str):
        self.sql = sql
        self.status = "ok"
        self.error: str | None = None
        self.columns: list[str] = []
        self.rows: list[list[Any]] = []
        self.truncated = False
        self.validation_ms = 0.0
        self.execution_ms = 0.0


def create_app(settings: Settings | None = None, llm: LLMClient | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, {"service": "loopserve-api", **settings.served_by()})
    llm = llm or make_client(
        settings.llm_backend,
        settings.llm_url,
        timeout_s=settings.llm_timeout_s,
        max_new_tokens=settings.max_new_tokens,
    )
    labels = {k: settings.served_by()[k] for k in m.VERSION_LABELS}
    m.BUILD_INFO.labels(model_name=settings.model_name, schema_version=schema_version(), **labels).set(1)

    warm = threading.Event()
    if settings.warmup:
        threading.Thread(
            target=warm_up,
            args=(llm, warm),
            kwargs={"slots": settings.llm_slots},
            name="model-warmup",
            daemon=True,
        ).start()
    else:
        warm.set()

    app = FastAPI(title="LoopServe", version=settings.app_version)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    version_headers = {
        "X-LoopServe-App-Version": settings.app_version,
        "X-LoopServe-Adapter": settings.adapter_version,
        "X-LoopServe-Revision": settings.revision,
    }

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers.update(version_headers)
        return response

    def run_sql(sql: str) -> SqlOutcome:
        out = SqlOutcome(sql)
        t0 = time.perf_counter()
        guard = validate_sql(sql)
        out.validation_ms = (time.perf_counter() - t0) * 1000
        if not guard.ok:
            out.status = "unsafe_sql" if guard.category == "unsafe" else "invalid_sql"
            out.error = guard.reason
            return out
        t1 = time.perf_counter()
        try:
            res = execute_readonly(
                sql, settings.db_path, timeout_ms=settings.sql_timeout_ms, max_rows=settings.max_rows
            )
            out.columns, out.rows, out.truncated = res.columns, res.rows, res.truncated
        except QueryTimeout as e:
            out.status, out.error = "timeout", str(e)
        except QueryError as e:
            out.status, out.error = "execution_error", str(e)
        out.execution_ms = (time.perf_counter() - t1) * 1000
        m.SQL_EXECUTION_LATENCY.labels(**labels).observe(out.execution_ms / 1000)
        return out

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> JSONResponse:
        checks = {"database": Path(settings.db_path).exists(), "model": llm.ready(), "warm": warm.is_set()}
        code = 200 if all(checks.values()) else 503
        return JSONResponse({"ready": code == 200, "checks": checks}, status_code=code)

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(m.REGISTRY), media_type=CONTENT_TYPE_LATEST)

    @app.get("/api/version")
    def version() -> dict[str, str]:
        return {**settings.served_by(), "schema_version": schema_version()}

    @app.post("/api/query")
    def query(body: QueryRequest, request: Request) -> JSONResponse:
        request_id = request.state.request_id
        t_start = time.perf_counter()
        question = body.question.strip()
        inference_ms = 0.0
        tokens = {"prompt_tokens": 0, "completion_tokens": 0}
        repaired = False

        # --- demo-only fault injection (off unless FAULT_* env vars are set) ---
        if settings.fault_latency_ms:
            time.sleep(settings.fault_latency_ms / 1000)
        if settings.fault_error_rate and random.random() < settings.fault_error_rate:
            return _finish(request_id, question, None, "model_error", "injected fault", t_start, 500)

        try:
            comp = llm.generate(question)
            inference_ms += comp.latency_ms
            tokens["prompt_tokens"] += comp.prompt_tokens
            tokens["completion_tokens"] += comp.completion_tokens
            outcome = run_sql(extract_sql(comp.text))

            if settings.self_repair and outcome.status in ("invalid_sql", "execution_error"):
                comp = llm.repair(question, outcome.sql, outcome.error or "")
                inference_ms += comp.latency_ms
                retry = run_sql(extract_sql(comp.text))
                m.SELF_REPAIRS.labels(outcome="fixed" if retry.status == "ok" else "failed", **labels).inc()
                if retry.status == "ok":
                    outcome, repaired = retry, True
        except LLMError as e:
            log.error("model server failure", extra={"event": "model_error", "request_id": request_id})
            return _finish(request_id, question, None, "model_error", str(e), t_start, 503)

        m.INFERENCE_LATENCY.labels(**labels).observe(inference_ms / 1000)
        return _finish(
            request_id,
            question,
            outcome,
            outcome.status,
            outcome.error,
            t_start,
            200,
            inference_ms=inference_ms,
            repaired=repaired,
            **tokens,
        )

    def _finish(
        request_id: str,
        question: str,
        outcome: SqlOutcome | None,
        status: str,
        error: str | None,
        t_start: float,
        http_status: int,
        *,
        inference_ms: float = 0.0,
        repaired: bool = False,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> JSONResponse:
        total_ms = (time.perf_counter() - t_start) * 1000
        m.REQUESTS.labels(status=status, **labels).inc()
        m.REQUEST_LATENCY.labels(**labels).observe(total_ms / 1000)
        timings = {
            "inference": round(inference_ms, 1),
            "validation": round(outcome.validation_ms, 2) if outcome else 0.0,
            "execution": round(outcome.execution_ms, 2) if outcome else 0.0,
            "total": round(total_ms, 1),
        }
        log.info(
            "query",
            extra={
                "event": "query",
                "request_id": request_id,
                "status": status,
                "question": question[:300] if settings.log_questions else None,
                "sql": outcome.sql if outcome else None,
                "error": error,
                "rows_returned": len(outcome.rows) if outcome else 0,
                "truncated": outcome.truncated if outcome else False,
                "repaired": repaired,
                "inference_ms": timings["inference"],
                "validation_ms": timings["validation"],
                "execution_ms": timings["execution"],
                "total_ms": timings["total"],
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            },
        )
        body = {
            "request_id": request_id,
            "question": question,
            "status": status,
            "error": error,
            "sql": outcome.sql if outcome else None,
            "columns": outcome.columns if outcome else [],
            "rows": outcome.rows if outcome else [],
            "truncated": outcome.truncated if outcome else False,
            "repaired": repaired,
            "timings_ms": timings,
            "served_by": settings.served_by(),
        }
        return JSONResponse(body, status_code=http_status)

    return app
