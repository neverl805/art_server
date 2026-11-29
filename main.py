"""FastAPI entrypoint for the local Safari hCaptcha monitor."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger

from app.api import logs_router
from app.logger import setup_logger
from app.services.monitor_service import MonitorService
from config import Settings


async def _sync_loop(
    monitor: MonitorService, stop: asyncio.Event, interval_seconds: float
) -> None:
    """Pull from every node every `interval_seconds` until shutdown.

    `asyncio.TimeoutError`, not the builtin `TimeoutError`. They are the same class only from
    Python 3.11; on 3.10 they are unrelated, so `except TimeoutError` did not catch the wait's
    timeout, the exception escaped the loop, and the task died on its very first interval —
    after exactly one sync. Nothing said so: the task is never awaited, so the traceback went
    nowhere, and the panel simply stopped gaining rows while every health check stayed green.
    The monitor moved from a 3.14 host to a 3.10 one, and this is the second incompatibility
    that move surfaced (the first was `datetime.fromisoformat` rejecting nanoseconds).

    The outer handler exists because that silence is the real defect. A loop that stops has to
    say so; an empty log list looks identical to a quiet service.
    """
    try:
        while not stop.is_set():
            try:
                await asyncio.to_thread(monitor.sync)
            except Exception:
                logger.exception("background log sync failed")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
    except asyncio.CancelledError:
        raise
    except BaseException:
        logger.exception("background log sync loop exited; the panel will stop updating")
        raise


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or Settings()
    setup_logger()
    monitor = MonitorService(
        nodes=config.nodes,
        monitor_database=config.monitor_database,
        service_database=config.service_database,
        service_url=config.service_url,
        service_admin_secret=config.service_admin_secret,
        balance_service_url=config.balance_service_url,
        ledger_backend=config.ledger_backend,
        probe_timeout_seconds=config.service_probe_timeout_seconds,
        retention_days=config.retention_days,
        stale_request_seconds=config.stale_request_seconds,
        ingest_batch_lines=config.ingest_batch_lines,
        ingest_timeout_seconds=config.ingest_timeout_seconds,
        ingest_max_batches=config.ingest_max_batches,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await asyncio.to_thread(monitor.sync)
        stop = asyncio.Event()
        task = asyncio.create_task(
            _sync_loop(monitor, stop, config.sync_interval_seconds)
        )
        logger.info(
            "monitor started nodes=[{}] database={}",
            ", ".join(f"{node.name}@{node.url}" for node in config.nodes),
            config.monitor_database,
        )
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            logger.info("monitor stopped")
            await logger.complete()

    app = FastAPI(
        title="Safari hCaptcha Monitor",
        description="Local request, latency, outcome, and token usage monitoring",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.monitor = monitor
    app.state.settings = config
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(config.cors_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.exception_handler(HTTPException)
    async def http_error_handler(_: Request, error: HTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content={"code": error.status_code, "msg": str(error.detail), "data": None},
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(_: Request, error: Exception) -> JSONResponse:
        logger.exception("monitor request failed: {}", error)
        return JSONResponse(
            status_code=500,
            content={"code": 500, "msg": "internal server error", "data": None},
        )

    app.include_router(logs_router)

    @app.get("/")
    def root() -> dict[str, Any]:
        return {
            "code": 200,
            "msg": "success",
            "data": {"name": "Safari hCaptcha Monitor", "docs": "/docs"},
        }

    @app.get("/health")
    def health() -> dict[str, Any]:
        source = monitor.get_source_status()
        service = monitor.probe_service()
        return {
            "code": 200,
            "msg": "success",
            "data": {
                "status": "ok",
                "hcaptcha_online": service.online,
                "indexed_logs": source.indexed_logs,
                "last_sync_at": (
                    source.last_sync_at.isoformat() if source.last_sync_at else None
                ),
            },
        }

    return app


app = create_app()


if __name__ == "__main__":
    settings = app.state.settings
    uvicorn.run(
        "main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
        access_log=False,
    )
