"""Query facade joining the log index, token ledger, and live service health."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from app.database.monitor import (
    CleanupResult,
    RemoteLogIngestor,
    MonitorRepository,
    SOLVE_PATHS,
    SyncResult,
)
from app.models.log import (
    ClientStat,
    FingerprintCluster,
    FingerprintClusterResponse,
    FingerprintSnapshot,
    LogEntry,
    LogGroup,
    LogLevel,
    LogListResponse,
    LogOverviewStats,
    LogSearchParams,
    RequestOutcome,
    ServiceStatus,
    SourceStatus,
    TargetStat,
    TimelinePoint,
    TokenFilterOption,
    TokenFilterOptionList,
    TokenState,
    TokenUsage,
    TraceMetrics,
    TraceSpan,
)
from app.utils.failure import failure_from_logs
from app.utils.log_parser import LogParser


CLUSTER_DIMENSIONS = {
    "profile_variant": "Profile",
    "profile_id": "Profile ID",
    "locale": "语言",
    "timezone": "时区",
    "hcaptcha_version": "hCaptcha 版本",
    "vmdata_slots": "VMData slots",
    "proxy_scheme": "代理协议",
    "proxy_endpoint": "代理端点",
    "proxy_session_mode": "代理会话",
    "proxy_country": "代理国家",
    "proxy_asn": "代理 ASN",
    "proxy_isp": "代理 ISP",
    "proxy_timezone": "代理时区",
}


#: Stored as SQLite integers, surfaced as booleans.
_BOOL_FINGERPRINT_FIELDS = frozenset(
    {"locale_geo_match", "timezone_geo_match", "visible"}
)


def _like_contains(value: str) -> str:
    """Wrap *value* as a literal SQLite ``LIKE ... ESCAPE '\\'`` substring pattern."""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _fingerprint_from_row(row: sqlite3.Row) -> FingerprintSnapshot:
    """Project a `request_summaries` row onto the fingerprint model.

    Driven by the model's own field names rather than a hand-written assignment per column,
    because the hand-written version is what let the panel drift: a dimension could be added
    to `TRACE_COLUMNS`, stored correctly, and still render blank forever because the third
    edit — this mapping — was missed, and a blank field looks exactly like an unmeasured one.
    Field name and column name are now required to agree, and nothing else is required at all.
    """
    columns = set(row.keys())
    values: dict[str, Any] = {}
    for name in FingerprintSnapshot.model_fields:
        if name not in columns:
            continue
        value = row[name]
        if value is None:
            continue
        values[name] = bool(value) if name in _BOOL_FINGERPRINT_FIELDS else value
    return FingerprintSnapshot(**values)


class TokenAdminError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class MonitorService:
    def __init__(
        self,
        *,
        nodes,
        monitor_database: Path,
        service_database: Path,
        service_url: str,
        service_admin_secret: str = "",
        balance_service_url: str = "",
        ledger_backend: str = "sqlite",
        probe_timeout_seconds: float = 1,
        retention_days: int = 2,
        stale_request_seconds: int = 240,
        ingest_batch_lines: int = 2000,
        ingest_timeout_seconds: float = 10.0,
        ingest_max_batches: int = 20,
    ) -> None:
        self.nodes = tuple(nodes)
        self.service_database = service_database
        self.service_url = service_url
        self.service_admin_secret = service_admin_secret
        self.balance_service_url = balance_service_url.rstrip("/")
        if self.balance_service_url:
            endpoint = urllib.parse.urlsplit(self.balance_service_url)
            if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1"
                    or endpoint.path or endpoint.query or endpoint.fragment
                    or endpoint.username or endpoint.password):
                raise ValueError("balance administration must use an HTTP loopback origin")
        if ledger_backend not in ("sqlite", "go"):
            raise ValueError("unknown ledger backend")
        self.ledger_backend = ledger_backend
        self.probe_timeout_seconds = probe_timeout_seconds
        self.retention_days = max(1, retention_days)
        self.stale_request_seconds = max(30, stale_request_seconds)
        self.repository = MonitorRepository(monitor_database)
        self.ingestor = RemoteLogIngestor(
            self.nodes,
            self.repository,
            batch_lines=ingest_batch_lines,
            timeout_seconds=ingest_timeout_seconds,
            max_batches=ingest_max_batches,
            retention_days=self.retention_days,
        )
        self._sync_lock = threading.Lock()

    def sync(self) -> SyncResult:
        with self._sync_lock:
            result = self.ingestor.sync()
            interrupted = self.repository.mark_stale_solve_requests(
                time.time() - self.stale_request_seconds
            )
            pruned = self.repository.prune_before(
                time.time() - self.retention_days * 24 * 60 * 60
            )
            return SyncResult(
                imported=result.imported,
                parsed=result.parsed,
                parse_failures=result.parse_failures,
                source_files=result.source_files,
                synced_at=result.synced_at,
                pruned=pruned,
                interrupted=interrupted,
                pruned_sources=result.pruned_sources,
            )

    def clear_index(self) -> CleanupResult:
        with self._sync_lock:
            return self.repository.clear_index()

    def _token_admin_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        if not self.service_admin_secret:
            raise TokenAdminError(503, "token administration is not configured")
        body = (
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if payload is not None
            else None
        )
        balance_adjustment = (
            method == "PATCH" and path.startswith("/admin/tokens/")
            and isinstance(payload, dict)
            and bool(
                payload.keys() & {"add_remaining", "subtract_remaining", "zero_remaining"}
            )
        )
        endpoint = self.balance_service_url if balance_adjustment and self.balance_service_url else self.service_url
        request = urllib.request.Request(
            f"{endpoint}{path}",
            data=body,
            method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Admin-Secret": self.service_admin_secret,
            },
        )
        try:
            with urllib.request.urlopen(
                request, timeout=35 if balance_adjustment else max(2, self.probe_timeout_seconds)
            ) as response:
                result = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                result = json.loads(error.read().decode("utf-8"))
                message = str(
                    result.get("message")
                    or result.get("detail")
                    or f"hCaptcha service returned HTTP {error.code}"
                )
            except (ValueError, UnicodeDecodeError):
                message = f"hCaptcha service returned HTTP {error.code}"
            raise TokenAdminError(error.code, message) from error
        except (OSError, ValueError, urllib.error.URLError) as error:
            raise TokenAdminError(
                503, f"hCaptcha service is unavailable: {error}"
            ) from error
        if not isinstance(result, dict) or result.get("code") != 200:
            raise TokenAdminError(502, "hCaptcha service returned an invalid response")
        return result.get("data")

    def list_token_records(self) -> dict[str, Any]:
        data = self._token_admin_request("GET", "/admin/tokens")
        if not isinstance(data, dict):
            raise TokenAdminError(502, "hCaptcha service returned invalid token data")
        return data

    def create_token_record(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = self._token_admin_request("POST", "/admin/tokens", payload)
        if not isinstance(data, dict):
            raise TokenAdminError(502, "hCaptcha service returned invalid token data")
        return data

    def update_token_record(
        self, token_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        safe_id = urllib.parse.quote(token_id, safe="")
        data = self._token_admin_request(
            "PATCH", f"/admin/tokens/{safe_id}", payload
        )
        if not isinstance(data, dict):
            raise TokenAdminError(502, "hCaptcha service returned invalid token data")
        return data

    def delete_token_record(self, token_id: str) -> dict[str, Any]:
        safe_id = urllib.parse.quote(token_id, safe="")
        data = self._token_admin_request("DELETE", f"/admin/tokens/{safe_id}")
        if not isinstance(data, dict):
            raise TokenAdminError(502, "hCaptcha service returned invalid token data")
        return data

    def get_overview(self, hours: int = 24) -> LogOverviewStats:
        # NOT `self.sync()` -- reads must not drive ingestion.
        #
        # These four read paths used to sync first, which was free when a sync meant tailing a
        # local file. Ingestion is now a network pull from every node, so the same call became
        # ~10s of cross-site HTTP on every panel request: measured at 20s per `/api/logs/*`
        # response, with `get_overview` spending 10.09 of its 10.19s inside sync issuing 41
        # requests. The background loop in `main.py` already re-syncs every
        # `MONITOR_SYNC_INTERVAL_SECONDS`, so the index is at most one interval stale, and the
        # explicit `/api/logs/sync` endpoint still exists for a forced refresh.
        cutoff = (datetime.now() - timedelta(hours=hours)).timestamp()
        with self.repository.connection() as connection:
            summary_rows = connection.execute(
                """
                SELECT * FROM request_summaries
                WHERE path IN (?, ?) AND started_epoch >= ?
                ORDER BY started_epoch DESC
                """,
                (*SOLVE_PATHS, cutoff),
            ).fetchall()
            level_rows = connection.execute(
                """
                SELECT level, COUNT(*) AS count FROM log_entries
                WHERE timestamp_epoch >= ? GROUP BY level
                """,
                (cutoff,),
            ).fetchall()
            log_total = int(
                connection.execute(
                    "SELECT COUNT(*) FROM log_entries WHERE timestamp_epoch >= ?",
                    (cutoff,),
                ).fetchone()[0]
            )

        outcomes = Counter(str(row["outcome"]) for row in summary_rows)
        terminal_total = (
            outcomes[RequestOutcome.SUCCESS.value]
            + outcomes[RequestOutcome.FAILURE.value]
            + outcomes[RequestOutcome.REJECTED.value]
        )
        durations = sorted(
            float(row["duration_ms"])
            for row in summary_rows
            if row["duration_ms"] is not None
            and row["outcome"] in {"success", "failure"}
        )
        direct_values = [
            bool(row["direct"]) for row in summary_rows if row["direct"] is not None
        ]
        return LogOverviewStats(
            window_hours=hours,
            solve_total=len(summary_rows),
            success_count=outcomes[RequestOutcome.SUCCESS.value],
            failure_count=outcomes[RequestOutcome.FAILURE.value],
            rejected_count=outcomes[RequestOutcome.REJECTED.value],
            in_progress_count=outcomes[RequestOutcome.IN_PROGRESS.value],
            success_rate=self._percentage(
                outcomes[RequestOutcome.SUCCESS.value], terminal_total
            ),
            average_duration_ms=(
                round(sum(durations) / len(durations), 3) if durations else 0
            ),
            p95_duration_ms=self._percentile(durations, 0.95),
            direct_rate=self._percentage(sum(direct_values), len(direct_values)),
            upstream_request_count=sum(
                int(row["upstream_requests"] or 0) for row in summary_rows
            ),
            log_total=log_total,
            level_distribution={
                str(row["level"]): int(row["count"]) for row in level_rows
            },
            timeline_data=self._timeline(summary_rows),
            target_stats=self._target_stats(summary_rows),
            client_stats=self._client_stats(summary_rows),
            recent_requests=[
                self._group_from_summary(row, include_logs=False)
                for row in summary_rows[:10]
            ],
            token_usage=self.get_token_usage(),
            source=self.get_source_status(),
            service=self.probe_service(),
        )

    def search_requests(self, params: LogSearchParams) -> LogListResponse:
        # NOT `self.sync()` -- reads must not drive ingestion.
        #
        # These four read paths used to sync first, which was free when a sync meant tailing a
        # local file. Ingestion is now a network pull from every node, so the same call became
        # ~10s of cross-site HTTP on every panel request: measured at 20s per `/api/logs/*`
        # response, with `get_overview` spending 10.09 of its 10.19s inside sync issuing 41
        # requests. The background loop in `main.py` already re-syncs every
        # `MONITOR_SYNC_INTERVAL_SECONDS`, so the index is at most one interval stale, and the
        # explicit `/api/logs/sync` endpoint still exists for a forced refresh.
        clauses: list[str] = []
        values: list[Any] = []
        if not params.include_non_solve:
            clauses.append("r.path IN (?, ?)")
            values.extend(SOLVE_PATHS)
        if params.host:
            # Exact match, unlike the LIKE filters around it: a node name is an identifier we
            # configured, not free text a user is searching within, and a substring match on
            # it would make "154" also select a node called "154-standby".
            clauses.append("r.host = ?")
            values.append(params.host)
        if params.request_id:
            clauses.append("r.request_id LIKE ? ESCAPE '\\'")
            values.append(_like_contains(params.request_id.strip()))
        session_query = (params.session_id or "").strip()
        if session_query:
            clauses.append("r.session_id LIKE ? ESCAPE '\\'")
            values.append(_like_contains(session_query))
        token_query = (params.token or "").strip()
        if token_query:
            if params.token_exact:
                clauses.append("r.token_hint = ?")
                values.append(token_query)
            else:
                clauses.append("COALESCE(r.token_hint, '') LIKE ? ESCAPE '\\'")
                values.append(_like_contains(token_query))
        if params.outcome:
            clauses.append("r.outcome = ?")
            values.append(params.outcome.value)
        if params.ip:
            clauses.append("r.ip LIKE ?")
            values.append(f"%{params.ip}%")
        if params.target_host:
            clauses.append("r.target_host LIKE ?")
            values.append(f"%{params.target_host}%")
        if params.start_time:
            clauses.append("r.started_epoch >= ?")
            values.append(params.start_time.timestamp())
        if params.end_time:
            clauses.append("r.started_epoch <= ?")
            values.append(params.end_time.timestamp())
        if params.level:
            clauses.append(
                "EXISTS (SELECT 1 FROM log_entries l "
                "WHERE l.request_id = r.request_id AND l.level = ?)"
            )
            values.append(params.level.value)
        if params.module:
            clauses.append(
                "EXISTS (SELECT 1 FROM log_entries l "
                "WHERE l.request_id = r.request_id AND l.module LIKE ?)"
            )
            values.append(f"%{params.module}%")
        if params.keyword:
            clauses.append(
                "(COALESCE(r.error, '') LIKE ? ESCAPE '\\' "
                "OR COALESCE(r.target_host, '') LIKE ? ESCAPE '\\' "
                "OR COALESCE(r.token_hint, '') LIKE ? ESCAPE '\\' "
                "OR COALESCE(r.session_id, '') LIKE ? ESCAPE '\\' "
                "OR EXISTS (SELECT 1 FROM log_entries l "
                "WHERE l.request_id = r.request_id AND l.message LIKE ? ESCAPE '\\'))"
            )
            keyword = _like_contains(params.keyword.strip())
            values.extend((keyword, keyword, keyword, keyword, keyword))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        offset = (params.page - 1) * params.page_size
        with self.repository.connection() as connection:
            total = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM request_summaries r{where}", values
                ).fetchone()[0]
            )
            rows = connection.execute(
                f"""
                SELECT r.* FROM request_summaries r{where}
                ORDER BY r.started_epoch DESC LIMIT ? OFFSET ?
                """,
                (*values, params.page_size, offset),
            ).fetchall()
        return LogListResponse(
            total=total,
            page=params.page,
            page_size=params.page_size,
            data=[self._group_from_summary(row, include_logs=True) for row in rows],
        )

    def get_request_detail(self, request_id: str) -> LogGroup | None:
        # NOT `self.sync()` -- reads must not drive ingestion.
        #
        # These four read paths used to sync first, which was free when a sync meant tailing a
        # local file. Ingestion is now a network pull from every node, so the same call became
        # ~10s of cross-site HTTP on every panel request: measured at 20s per `/api/logs/*`
        # response, with `get_overview` spending 10.09 of its 10.19s inside sync issuing 41
        # requests. The background loop in `main.py` already re-syncs every
        # `MONITOR_SYNC_INTERVAL_SECONDS`, so the index is at most one interval stale, and the
        # explicit `/api/logs/sync` endpoint still exists for a forced refresh.
        with self.repository.connection() as connection:
            row = connection.execute(
                "SELECT * FROM request_summaries WHERE request_id = ?", (request_id,)
            ).fetchone()
        if row is None:
            return None
        return self._group_from_summary(row, include_logs=True, include_spans=True)

    def get_fingerprint_clusters(
        self,
        *,
        hours: int,
        dimensions: list[str],
        min_samples: int = 1,
    ) -> FingerprintClusterResponse:
        # NOT `self.sync()` -- reads must not drive ingestion.
        #
        # These four read paths used to sync first, which was free when a sync meant tailing a
        # local file. Ingestion is now a network pull from every node, so the same call became
        # ~10s of cross-site HTTP on every panel request: measured at 20s per `/api/logs/*`
        # response, with `get_overview` spending 10.09 of its 10.19s inside sync issuing 41
        # requests. The background loop in `main.py` already re-syncs every
        # `MONITOR_SYNC_INTERVAL_SECONDS`, so the index is at most one interval stale, and the
        # explicit `/api/logs/sync` endpoint still exists for a forced refresh.
        group_by = list(dict.fromkeys(dimensions))
        invalid = [name for name in group_by if name not in CLUSTER_DIMENSIONS]
        if invalid:
            raise ValueError(f"unsupported cluster dimensions: {', '.join(invalid)}")
        if not group_by:
            group_by = ["profile_variant", "proxy_country", "hcaptcha_version"]
        cutoff = (datetime.now() - timedelta(hours=hours)).timestamp()
        with self.repository.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM request_summaries
                WHERE path IN (?, ?) AND started_epoch >= ?
                  AND outcome IN ('success', 'failure', 'rejected')
                ORDER BY started_epoch DESC
                """,
                (*SOLVE_PATHS, cutoff),
            ).fetchall()
        covered = [row for row in rows if row["fingerprint_key"]]
        grouped: dict[tuple[object, ...], list[sqlite3.Row]] = defaultdict(list)
        for row in covered:
            grouped[tuple(row[name] for name in group_by)].append(row)
        clusters: list[FingerprintCluster] = []
        for values, cluster_rows in grouped.items():
            if len(cluster_rows) < min_samples:
                continue
            dimensions_value = dict(zip(group_by, values, strict=True))
            success = sum(row["outcome"] == "success" for row in cluster_rows)
            failure = sum(
                row["outcome"] in {"failure", "rejected"} for row in cluster_rows
            )
            durations = sorted(
                float(row["duration_ms"])
                for row in cluster_rows
                if row["duration_ms"] is not None
            )
            direct_values = [
                bool(row["direct"])
                for row in cluster_rows
                if row["direct"] is not None
            ]
            http_values = [
                float(row["http_total_ms"])
                for row in cluster_rows
                if row["http_total_ms"] is not None
            ]
            sandbox_values = [
                float(row["sandbox_total_ms"])
                for row in cluster_rows
                if row["sandbox_total_ms"] is not None
            ]
            signature = json.dumps(
                dimensions_value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            clusters.append(
                FingerprintCluster(
                    key=hashlib.sha256(signature.encode()).hexdigest()[:16],
                    label=" · ".join(
                        f"{CLUSTER_DIMENSIONS[name]}: {value or '--'}"
                        for name, value in dimensions_value.items()
                    ),
                    dimensions=dimensions_value,
                    total=len(cluster_rows),
                    terminal=success + failure,
                    success=success,
                    failure=failure,
                    success_rate=self._percentage(success, success + failure),
                    direct_rate=self._percentage(sum(direct_values), len(direct_values)),
                    average_duration_ms=(
                        round(sum(durations) / len(durations), 3) if durations else 0
                    ),
                    p95_duration_ms=self._percentile(durations, 0.95),
                    average_http_ms=(
                        round(sum(http_values) / len(http_values), 3)
                        if http_values
                        else 0
                    ),
                    average_sandbox_ms=(
                        round(sum(sandbox_values) / len(sandbox_values), 3)
                        if sandbox_values
                        else 0
                    ),
                )
            )
        clusters.sort(key=lambda item: (-item.total, -item.success_rate, item.label))
        return FingerprintClusterResponse(
            window_hours=hours,
            group_by=group_by,
            sample_total=len(rows),
            covered_samples=len(covered),
            coverage_rate=self._percentage(len(covered), len(rows)),
            clusters=clusters[:100],
        )

    #: `token_hint` -> full token, rebuilt at most this often. The ledger changes when an
    #: operator adds or removes a token, which is rare next to the rate this is read at.
    _TOKEN_MAP_TTL_SECONDS = 30.0

    def _token_for_hint(self, hint: object) -> str | None:
        """Resolve an exact hint only when it identifies one current ledger token."""
        if not hint:
            return None
        now = time.time()
        cached = getattr(self, "_token_map", None)
        if cached is None or now - cached[0] > self._TOKEN_MAP_TTL_SECONDS:
            mapping: dict[str, str | None] = {}
            if self.ledger_backend == "go":
                usage = self.get_token_usage()
                for token in usage.tokens:
                    key = token.token_hint
                    mapping[key] = None if key in mapping else token.token
            elif self.service_database.is_file():
                uri = f"file:{self.service_database}?mode=ro"
                try:
                    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
                        connection.row_factory = sqlite3.Row
                        for row in connection.execute(
                            "SELECT token_hint, token_value FROM api_tokens"
                        ):
                            key = str(row["token_hint"])
                            value = row["token_value"]
                            mapping[key] = None if key in mapping else (
                                str(value) if value is not None else None
                            )
                except (sqlite3.Error, OSError):
                    mapping = {}
            cached = (now, mapping)
            self._token_map = cached
        return cached[1].get(str(hint))

    def _token_for_summary(self, row: sqlite3.Row) -> str | None:
        """Read the request's own full token, including from an older derived index."""
        with self.repository.connection() as connection:
            records = connection.execute(
                """
                SELECT event, attributes_json, raw_line FROM log_entries
                WHERE request_id = ? AND event IN (
                    'token_committed', 'token_refunded', 'token_reserved', 'request_payload'
                )
                ORDER BY CASE event
                    WHEN 'token_committed' THEN 0 WHEN 'token_refunded' THEN 1
                    WHEN 'token_reserved' THEN 2 ELSE 3 END, id DESC
                """,
                (row["request_id"],),
            ).fetchall()
        for record in records:
            attributes = json.loads(record["attributes_json"] or "{}")
            if isinstance(attributes, dict) and attributes.get("token_value"):
                return str(attributes["token_value"])
            entry = LogParser.parse_line(record["raw_line"])
            if entry is None:
                continue
            value = entry.attributes.get("token_value")
            if value:
                return str(value)
            payload = entry.attributes.get("payload")
            if isinstance(payload, dict):
                body = payload.get("body")
                if isinstance(body, dict) and body.get("token"):
                    return str(body["token"])
        return self._token_for_hint(row["token_hint"])

    def get_token_usage(self) -> TokenUsage:
        if self.ledger_backend == "go":
            try:
                data = self.list_token_records()
                raw_rows = data.get("tokens")
                if not isinstance(raw_rows, list):
                    return TokenUsage(available=False)
                rows = [
                    dict(
                        row,
                        token_value=row.get("token"),
                        leased_available=int(row.get("leased_available") or 0),
                        leased_used=int(row.get("leased_used") or 0),
                    )
                    for row in raw_rows
                ]
            except (TokenAdminError, TypeError, ValueError):
                # A stopped SQLite snapshot must never replace the live Go balances.
                return TokenUsage(available=False)
        else:
            if not self.service_database.is_file():
                return TokenUsage(available=False)
            uri = f"file:{self.service_database}?mode=ro"
            try:
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
                    connection.row_factory = sqlite3.Row
                    has_leases = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'token_leases'"
                    ).fetchone() is not None
                    if has_leases:
                        rows = connection.execute(
                            """
                            SELECT t.token_value, t.token_hint, t.remaining, t.used,
                                   t.enabled, t.expires_at,
                                   COUNT(r.reservation_id) AS pending,
                                   COALESCE((SELECT SUM(granted - consumed)
                                             FROM token_leases l
                                             WHERE l.token_hash = t.token_hash AND l.status = 'open'), 0) AS leased_available,
                                   COALESCE((SELECT SUM(consumed)
                                             FROM token_leases l
                                             WHERE l.token_hash = t.token_hash AND l.status = 'open'), 0) AS leased_used
                            FROM api_tokens t
                            LEFT JOIN token_reservations r
                              ON r.token_hash = t.token_hash AND r.status = 'pending'
                            GROUP BY t.token_hash ORDER BY t.created_at
                            """
                        ).fetchall()
                    else:
                        rows = connection.execute(
                            """
                            SELECT t.token_value, t.token_hint, t.remaining, t.used,
                                   t.enabled, t.expires_at,
                                   COUNT(r.reservation_id) AS pending,
                                   0 AS leased_available,
                                   0 AS leased_used
                            FROM api_tokens t
                            LEFT JOIN token_reservations r
                              ON r.token_hash = t.token_hash AND r.status = 'pending'
                            GROUP BY t.token_hash ORDER BY t.created_at
                            """
                        ).fetchall()
            except (sqlite3.Error, OSError):
                return TokenUsage(available=False)
        tokens = [
            TokenState(
                token=(
                    str(row["token_value"])
                    if row["token_value"] is not None
                    else None
                ),
                token_hint=str(row["token_hint"]),
                remaining=int(row["remaining"]),
                leased_available=int(row["leased_available"]),
                total_remaining=int(row["remaining"]) + int(row["leased_available"]),
                used=int(row["used"]),
                leased_used=int(row["leased_used"]),
                total_used=int(row["used"]) + int(row["leased_used"]),
                pending=int(row["pending"]),
                enabled=bool(row["enabled"]),
                expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
            )
            for row in rows
        ]
        now = time.time()
        active_tokens = [
            token
            for token in tokens
            if token.enabled
            and (token.expires_at is None or token.expires_at > now)
        ]
        remaining = sum(token.remaining for token in active_tokens)
        leased_available = sum(token.leased_available for token in active_tokens)
        used = sum(token.used for token in tokens)
        leased_used = sum(token.leased_used for token in tokens)
        return TokenUsage(
            available=True,
            remaining=remaining,
            leased_available=leased_available,
            total_remaining=remaining + leased_available,
            used=used,
            leased_used=leased_used,
            total_used=used + leased_used,
            pending=sum(token.pending for token in tokens),
            tokens=tokens,
        )

    def get_token_filter_options(self) -> TokenFilterOptionList:
        """Return recent observed and active ledger tokens ordered by recent activity."""
        with self.repository.connection() as connection:
            observed_rows = connection.execute(
                """
                SELECT token_hint AS token_key,
                       COUNT(*) AS request_count,
                       MAX(started_at) AS last_seen
                FROM request_summaries
                WHERE path IN (?, ?)
                  AND token_hint IS NOT NULL
                  AND token_hint != ''
                GROUP BY token_hint
                ORDER BY MAX(started_epoch) DESC
                LIMIT 200
                """,
                SOLVE_PATHS,
            ).fetchall()

        usage = self.get_token_usage()
        ledger_by_token: dict[str, TokenState] = {}
        ledger_by_hint: dict[str, TokenState | None] = {}
        if usage.available:
            for item in usage.tokens:
                if item.token:
                    ledger_by_token[item.token] = item
                hint = item.token_hint
                ledger_by_hint[hint] = None if hint in ledger_by_hint else item

        options: list[TokenFilterOption] = []
        seen: set[str] = set()
        for row in observed_rows:
            token_key = str(row["token_key"])
            if token_key in seen:
                continue
            seen.add(token_key)
            ledger = ledger_by_token.get(token_key) or ledger_by_hint.get(token_key)
            options.append(
                TokenFilterOption(
                    token=token_key,
                    token_hint=ledger.token_hint if ledger else token_key,
                    request_count=int(row["request_count"]),
                    last_seen=datetime.fromisoformat(str(row["last_seen"])),
                    remaining=ledger.remaining if ledger else None,
                    used=ledger.used if ledger else None,
                    enabled=ledger.enabled if ledger else None,
                )
            )
        if usage.available:
            for item in usage.tokens:
                label = item.token or item.token_hint
                if not label or label in seen:
                    continue
                seen.add(label)
                options.append(
                    TokenFilterOption(
                        token=label,
                        token_hint=item.token_hint,
                        request_count=0,
                        last_seen=None,
                        remaining=item.remaining,
                        used=item.used,
                        enabled=item.enabled,
                    )
                )
        return TokenFilterOptionList(tokens=options)

    def get_source_status(self) -> SourceStatus:
        # Sources are remote nodes now, so there is no local byte count to report: the log
        # files live on the machines that wrote them and the monitor only ever holds its own
        # index. `source_bytes` stays in the response shape (the client reads it) and is
        # reported as 0 rather than removed, which is honest -- the monitor stores no source
        # bytes at all.
        source_bytes = 0
        with self.repository.connection() as connection:
            source = connection.execute(
                """
                SELECT COALESCE(SUM(parse_failures), 0) AS failures
                FROM ingest_sources
                """
            ).fetchone()
            logs = connection.execute(
                "SELECT COUNT(*) AS count, MAX(timestamp) AS latest FROM log_entries"
            ).fetchone()
            state = connection.execute(
                "SELECT value FROM monitor_state WHERE key = 'last_sync_at'"
            ).fetchone()
        return SourceStatus(
            log_dir=", ".join(f"{node.name}={node.url}" for node in self.nodes),
            database_path=str(self.repository.path),
            source_files=len(self.nodes),
            indexed_logs=int(logs["count"]),
            parse_failures=int(source["failures"]),
            retention_days=self.retention_days,
            source_bytes=source_bytes,
            database_bytes=self.repository.storage_bytes(),
            latest_log_at=datetime.fromisoformat(logs["latest"]) if logs["latest"] else None,
            last_sync_at=datetime.fromisoformat(state["value"]) if state else None,
        )

    def probe_service(self) -> ServiceStatus:
        checked_at = datetime.now()
        url = f"{self.service_url}/health"
        try:
            with urllib.request.urlopen(url, timeout=self.probe_timeout_seconds) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return ServiceStatus(
                online=True,
                url=self.service_url,
                checked_at=checked_at,
                engine_available=payload.get("engine_available"),
                metrics=payload.get("metrics") or {},
            )
        except (OSError, ValueError, urllib.error.URLError) as error:
            return ServiceStatus(
                online=False,
                url=self.service_url,
                checked_at=checked_at,
                error=str(error),
            )

    def _group_from_summary(
        self,
        row: sqlite3.Row,
        *,
        include_logs: bool,
        include_spans: bool = False,
    ) -> LogGroup:
        logs = self._logs_for_request(str(row["request_id"])) if include_logs else []
        if logs:
            levels = dict(Counter(log.level.value for log in logs))
        else:
            levels = {}
        columns = set(row.keys())
        token_value = self._token_for_summary(row)
        failure, detailed_error = failure_from_logs(logs)
        return LogGroup(
            request_id=str(row["request_id"]),
            session_id=str(row["session_id"]),
            node=(row["host"] if "host" in columns else None),
            count=int(row["log_count"]),
            start_time=datetime.fromisoformat(row["started_at"]),
            end_time=datetime.fromisoformat(row["ended_at"]),
            duration_ms=float(row["duration_ms"] or 0),
            levels=levels,
            ip=str(row["ip"]),
            has_error=bool(row["has_error"]) or row["outcome"] in {"failure", "rejected"},
            outcome=RequestOutcome(str(row["outcome"])),
            method=row["method"],
            path=row["path"],
            http_status=row["http_status"],
            target_host=row["target_host"],
            attempts=row["attempts"],
            upstream_requests=row["upstream_requests"],
            direct=bool(row["direct"]) if row["direct"] is not None else None,
            token_hint=token_value or row["token_hint"],
            token_value=token_value,
            token_remaining=row["token_remaining"],
            token_used=row["token_used"],
            error=detailed_error or row["error"],
            failure=failure,
            trace_metrics=TraceMetrics(
                attempts=int(row["trace_attempts"] or 0),
                queue_wait_ms=float(row["queue_wait_ms"] or 0),
                total_ms=float(row["trace_total_ms"] or 0),
                http_total_ms=float(row["http_total_ms"] or 0),
                sandbox_total_ms=float(row["sandbox_total_ms"] or 0),
                sandbox_engine_total_ms=float(row["sandbox_engine_total_ms"] or 0),
                sandbox_peak_memory_bytes=int(
                    row["sandbox_peak_memory_bytes"] or 0
                ),
            ),
            fingerprint=_fingerprint_from_row(row),
            spans=(
                self._spans_for_request(str(row["request_id"]))
                if include_spans
                else []
            ),
            logs=logs,
        )

    def _spans_for_request(self, request_id: str) -> list[TraceSpan]:
        with self.repository.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM request_spans WHERE request_id = ?
                ORDER BY attempt, CASE category
                    WHEN 'http' THEN 1 WHEN 'sandbox' THEN 2 ELSE 3 END, sequence
                """,
                (request_id,),
            ).fetchall()
        return [
            TraceSpan(
                attempt=int(row["attempt"]),
                category=str(row["category"]),
                sequence=int(row["sequence"]),
                name=str(row["name"]),
                start_ms=(
                    float(row["start_ms"]) if row["start_ms"] is not None else None
                ),
                duration_ms=float(row["duration_ms"]),
                method=row["method"],
                host=row["host"],
                path=row["path"],
                status=row["status"],
                response_bytes=row["response_bytes"],
                ok=bool(row["ok"]) if row["ok"] is not None else None,
                engine_ms=(
                    float(row["engine_ms"])
                    if row["engine_ms"] is not None
                    else None
                ),
                peak_memory_bytes=row["peak_memory_bytes"],
                details=json.loads(row["details_json"]),
            )
            for row in rows
        ]

    def _logs_for_request(self, request_id: str) -> list[LogEntry]:
        with self.repository.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM log_entries WHERE request_id = ?
                ORDER BY timestamp_epoch, id
                """,
                (request_id,),
            ).fetchall()
        return [
            LogEntry(
                id=int(row["id"]),
                ip=str(row["ip"]),
                session_id=str(row["session_id"]),
                timestamp=datetime.fromisoformat(row["timestamp"]),
                request_id=str(row["request_id"]),
                level=LogLevel(str(row["level"])),
                module=str(row["module"]),
                function=str(row["function"]),
                line=int(row["line"]),
                event=str(row["event"]),
                message=str(row["message"]),
                attributes=json.loads(row["attributes_json"]),
                raw_line=str(row["raw_line"]),
            )
            for row in rows
        ]

    @staticmethod
    def _timeline(rows: Iterable[sqlite3.Row]) -> list[TimelinePoint]:
        buckets: dict[str, Counter[str]] = defaultdict(Counter)
        for row in rows:
            bucket = datetime.fromisoformat(row["started_at"]).strftime("%Y-%m-%d %H:00:00")
            buckets[bucket][str(row["outcome"])] += 1
        return [
            TimelinePoint(
                time=bucket,
                total=sum(counts.values()),
                success=counts["success"],
                failure=counts["failure"],
                rejected=counts["rejected"],
            )
            for bucket, counts in sorted(buckets.items())
        ]

    @classmethod
    def _target_stats(cls, rows: Iterable[sqlite3.Row]) -> list[TargetStat]:
        targets: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in rows:
            if row["target_host"]:
                targets[str(row["target_host"])].append(row)
        stats: list[TargetStat] = []
        for host, host_rows in targets.items():
            success = sum(row["outcome"] == "success" for row in host_rows)
            failure = sum(
                row["outcome"] in {"failure", "rejected"} for row in host_rows
            )
            durations = [
                float(row["duration_ms"])
                for row in host_rows
                if row["duration_ms"] is not None
            ]
            stats.append(
                TargetStat(
                    host=host,
                    total=len(host_rows),
                    success=success,
                    failure=failure,
                    success_rate=cls._percentage(success, success + failure),
                    average_duration_ms=(
                        round(sum(durations) / len(durations), 3)
                        if durations
                        else 0
                    ),
                )
            )
        return sorted(stats, key=lambda item: item.total, reverse=True)[:10]

    @staticmethod
    def _client_stats(rows: Iterable[sqlite3.Row]) -> list[ClientStat]:
        counts = Counter(str(row["ip"]) for row in rows)
        return [ClientStat(ip=ip, count=count) for ip, count in counts.most_common(10)]

    @staticmethod
    def _percentage(numerator: int, denominator: int) -> float:
        return round(numerator / denominator * 100, 2) if denominator else 0

    @staticmethod
    def _percentile(values: list[float], percentile: float) -> float:
        if not values:
            return 0
        index = max(0, math.ceil(len(values) * percentile) - 1)
        return round(values[index], 3)
