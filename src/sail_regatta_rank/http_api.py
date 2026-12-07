"""Standard-library ThreadingHTTPServer JSON API for sail_regatta_rank."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .rank_orchestrator import SailRegattaOrchestrator
from .inner_bay_roster import InnerBayRosterError
from .regatta_policy_vault import StalePolicyVersionError
from .skipper_ctx_prep import SkipperRequestError
from .swell_welford_norm import SeaLegTelemetry


ROUTE_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL status"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP JSON endpoints"},
    {"method": "POST", "path": "/api/skipper/prepare", "summary": "Clean skipper cert, draft, and UTC window"},
    {"method": "POST", "path": "/api/features/normalize", "summary": "Run single-pass Welford sea-state normalization"},
    {"method": "POST", "path": "/api/rank/routes", "summary": "Run full route safety ranking, gust filtering, and mixing"},
    {"method": "POST", "path": "/api/rank/batch", "summary": "Run batch-invariant padded safety scoring"},
    {"method": "POST", "path": "/api/inner-bay/roster", "summary": "Gate inner-bay segments by warning scope x report freshness; idempotent roster issue"},
    {"method": "GET", "path": "/api/inner-bay/rosters", "summary": "List issued inner-bay rosters (filter status/request_id)"},
    {"method": "GET", "path": "/api/inner-bay/roster", "summary": "Fetch one inner-bay roster by roster_id or request_id"},
    {"method": "POST", "path": "/api/inner-bay/warnings/update", "summary": "Apply upstream warning revision and invalidate affected rosters"},
    {"method": "GET", "path": "/api/policy/active", "summary": "Inspect active regatta policy snapshot"},
    {"method": "GET", "path": "/api/policy/versions", "summary": "List historical regatta policy versions"},
    {"method": "POST", "path": "/api/policy/publish", "summary": "Publish new policy version with optimistic lock"},
    {"method": "POST", "path": "/api/policy/rollback", "summary": "Roll back policy to prior version"},
    {"method": "GET", "path": "/api/ledger/entries", "summary": "List recent hash-chained ranking decisions"},
    {"method": "GET", "path": "/api/ledger/summary", "summary": "Read config-scoped ledger summary view"},
    {"method": "GET", "path": "/api/ledger/verify", "summary": "Verify full ledger SHA-256 hash chain"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Atomically export ledger JSON via os.replace"},
    {"method": "POST", "path": "/api/eval/probe", "summary": "Evaluate NDCG@K, MRR, and diversity entropy"},
]

# Compatibility aliases for the inner-bay roster capability (same handlers).
BAY_ROSTER_ISSUE_PATHS = frozenset(
    {
        "/api/inner-bay/roster",
        "/api/inner-bay/rosters",
        "/api/inner-bay/list",
        "/api/inner-bay/issue",
        "/api/bay/roster",
        "/api/bay-roster",
    }
)
BAY_ROSTER_LIST_PATHS = frozenset(
    {"/api/inner-bay/rosters", "/api/inner-bay/lists", "/api/bay/rosters", "/api/bay-lists"}
)
BAY_ROSTER_GET_PATHS = frozenset(
    {"/api/inner-bay/roster", "/api/bay/roster", "/api/bay-roster"}
)
BAY_WARNING_UPDATE_PATHS = frozenset(
    {
        "/api/inner-bay/warnings/update",
        "/api/inner-bay/warning/update",
        "/api/inner-bay/invalidate",
        "/api/bay/warnings/update",
        "/api/warnings/update",
    }
)


def _make_handler(orchestrator: SailRegattaOrchestrator) -> type[BaseHTTPRequestHandler]:
    class RegattaRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("Malformed JSON request body") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == "/healthz":
                active = orchestrator.policy_vault.get_active_policy()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "sail_regatta_rank",
                        "active_policy_version": active.version,
                        "active_config_hash": active.config_hash,
                        "sqlite": orchestrator.store.health_snapshot(),
                    },
                )
                return

            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_MANIFEST})
                return

            if path == "/api/policy/active":
                self._send_json(HTTPStatus.OK, orchestrator.policy_vault.get_active_policy().to_dict())
                return

            if path == "/api/policy/versions":
                versions = [s.to_dict() for s in orchestrator.policy_vault.list_versions()]
                self._send_json(HTTPStatus.OK, {"versions": versions})
                return

            if path == "/api/ledger/entries":
                limit = int(query.get("limit", ["50"])[0])
                entries = [e.to_dict() for e in orchestrator.ledger.list_entries(limit=limit)]
                self._send_json(HTTPStatus.OK, {"entries": entries})
                return

            if path == "/api/ledger/summary":
                self._send_json(HTTPStatus.OK, orchestrator.ledger.get_summary_view().to_dict())
                return

            if path == "/api/ledger/verify":
                self._send_json(HTTPStatus.OK, orchestrator.ledger.verify_hash_chain().to_dict())
                return

            if path in BAY_ROSTER_LIST_PATHS:
                status = query.get("status", [None])[0]
                request_id = query.get("request_id", [None])[0]
                limit = int(query.get("limit", ["50"])[0])
                self._send_json(
                    HTTPStatus.OK,
                    orchestrator.list_inner_bay_rosters(
                        status=status, request_id=request_id, limit=limit
                    ),
                )
                return

            if path in BAY_ROSTER_GET_PATHS:
                roster_id = query.get("roster_id", query.get("id", [None]))[0]
                request_id = query.get("request_id", [None])[0]
                roster_view = orchestrator.get_inner_bay_roster(
                    roster_id=roster_id, request_id=request_id
                )
                if roster_view is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "ROSTER_NOT_FOUND", "roster_id": roster_id, "request_id": request_id},
                    )
                    return
                self._send_json(HTTPStatus.OK, roster_view)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
                if path == "/api/skipper/prepare":
                    ctx = orchestrator.skipper_prep.prepare(body)
                    self._send_json(HTTPStatus.OK, ctx.to_dict())
                    return

                if path == "/api/features/normalize":
                    legs = [SeaLegTelemetry.from_dict(item) for item in body.get("legs", [])]
                    report = orchestrator.welford_norm.normalize_batch(legs)
                    self._send_json(HTTPStatus.OK, report.to_dict())
                    return

                if path == "/api/rank/routes":
                    req_payload = body.get("request", body)
                    cands = body.get("candidates")
                    warnings = body.get("gale_warnings", [])
                    top_k = int(body.get("top_k", 5))
                    persist = bool(body.get("persist_ledger", True))
                    res = orchestrator.rank_regatta_routes(
                        raw_request=req_payload,
                        candidate_legs=cands,
                        gale_warnings=warnings,
                        top_k=top_k,
                        persist_ledger=persist,
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/rank/batch":
                    res = orchestrator.rank_batch_routes(body.get("batch", []))
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path in BAY_ROSTER_ISSUE_PATHS:
                    persist = bool(body.get("persist_ledger", True))
                    run_scoring = bool(body.get("run_scoring", True))
                    res = orchestrator.issue_inner_bay_roster(
                        body, persist_ledger=persist, run_scoring=run_scoring
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path in BAY_WARNING_UPDATE_PATHS:
                    res = orchestrator.apply_inner_bay_warning_update(body)
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/policy/publish":
                    receipt = orchestrator.publish_policy(body)
                    self._send_json(HTTPStatus.OK, receipt.to_dict())
                    return

                if path == "/api/policy/rollback":
                    receipt = orchestrator.rollback_policy(body)
                    self._send_json(HTTPStatus.OK, receipt.to_dict())
                    return

                if path == "/api/ledger/export":
                    out_path = Path(body.get("output_path") or "/tmp/sail_ledger_export.json")
                    receipt = orchestrator.export_ledger(out_path)
                    self._send_json(HTTPStatus.OK, receipt)
                    return

                if path == "/api/eval/probe":
                    k = int(body.get("k", 5))
                    summary = orchestrator.evaluate_offline(body.get("queries", []), k=k)
                    self._send_json(HTTPStatus.OK, summary)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path})
            except SkipperRequestError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": exc.message})
            except InnerBayRosterError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": exc.message})
            except StalePolicyVersionError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": exc.code,
                        "expected_version": exc.expected_version,
                        "actual_version": exc.actual_version,
                        "message": str(exc),
                    },
                )
            except (KeyError, TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "BAD_REQUEST", "message": str(exc)})

    return RegattaRequestHandler


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    orchestrator: SailRegattaOrchestrator | None = None,
) -> tuple[ThreadingHTTPServer, SailRegattaOrchestrator]:
    """Create a ThreadingHTTPServer bound to the given host and port."""
    orch = orchestrator or SailRegattaOrchestrator()
    handler_cls = _make_handler(orch)
    server = ThreadingHTTPServer((host, port), handler_cls)
    return server, orch
