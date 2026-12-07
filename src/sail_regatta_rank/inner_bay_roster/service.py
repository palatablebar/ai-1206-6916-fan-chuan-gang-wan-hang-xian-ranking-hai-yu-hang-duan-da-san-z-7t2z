"""Inner-bay roster gate service: warning scope x report timeliness admission.

The service is intentionally self-contained (Python standard library only) and
persists issued rosters plus upstream warning revisions in its own SQLite WAL
tables. The orchestrator coordinates the hash-chained ``sail_rank_ledger``
write and the downstream Welford / safety-ranker scoring of admitted legs.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import sqlite3
from pathlib import Path
from typing import Any, Sequence

from .contracts import (
    DECISION_ELIGIBLE,
    DECISION_EXCLUDED,
    InnerBayRosterConfig,
    InnerBayRosterError,
    MISSING,
    PARTIAL,
    RC_ELIGIBLE_AGED,
    RC_ELIGIBLE_FRESH,
    RC_ELIGIBLE_PARTIAL,
    RC_OUT_OF_BAY_SCOPE,
    RC_REPORT_EXPIRED,
    RC_REPORT_MISSING,
    RC_ROSTER_INVALIDATED,
    RC_STALE_UNDER_THREAT,
    RC_TELEMETRY_MISSING,
    RC_WARNING_MALFORMED,
    RC_WARNING_SCOPE_HIT,
    ROSTER_ACTIVE,
    ROSTER_INVALIDATED,
    ROSTER_REJECTED,
    BayRoster,
    BaySegmentDecision,
    BaySegmentInput,
    RosterInvalidation,
    UpstreamBayWarning,
    WarningUpdateReceipt,
    LEG_LIST_KEYS,
    REPORT_LIST_KEYS,
)


def parse_utc_instant(raw: str | datetime) -> datetime:
    """Parse ISO-8601 (with optional Z / offset) into canonical UTC."""
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
    text = str(raw).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def canonical_iso(raw: str | None) -> str | None:
    """Normalize a timestamp string to UTC ``...Z``; return raw when unparsable."""
    if raw is None:
        return None
    try:
        return parse_utc_instant(raw).isoformat().replace("+00:00", "Z")
    except (ValueError, TypeError):
        return str(raw)


def half_open_overlap(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    """Strict half-open overlap for ``[start, end)`` intervals."""
    return start_a < end_b and start_b < end_a


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_json_digest(payload: Any) -> str:
    """Deterministic SHA-256 digest over canonical JSON evidence."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _slug(text: str, max_len: int = 48) -> str:
    kept = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(text))
    kept = kept.strip("_") or "REQUEST"
    return kept[:max_len]


class InnerBayRosterService:
    """Builds idempotent inner-bay rosters and invalidates them on upstream updates."""

    def __init__(self, db_path: str | Path = ":memory:", config: InnerBayRosterConfig | None = None) -> None:
        self._db_path = str(db_path)
        self._config = config or InnerBayRosterConfig()
        self._conn = sqlite3.connect(self._db_path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    # ------------------------------------------------------------------ storage
    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS bay_rosters (
                roster_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                request_id TEXT NOT NULL,
                skipper_id TEXT NOT NULL,
                evidence_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                as_of_utc TEXT NOT NULL,
                slot_start_utc TEXT NOT NULL,
                slot_end_utc TEXT NOT NULL,
                config_json TEXT NOT NULL,
                decisions_json TEXT NOT NULL,
                warnings_json TEXT NOT NULL,
                leg_evidence_json TEXT NOT NULL,
                ledger_entry_id TEXT,
                ledger_seq_no INTEGER,
                invalidation_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_bay_rosters_request ON bay_rosters(request_id);
            CREATE INDEX IF NOT EXISTS idx_bay_rosters_status ON bay_rosters(status);

            CREATE TABLE IF NOT EXISTS bay_warning_revisions (
                warning_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                bulletin_id TEXT,
                payload_json TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                PRIMARY KEY (warning_id, revision)
            );

            CREATE TABLE IF NOT EXISTS bay_warning_updates (
                update_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                update_key TEXT NOT NULL UNIQUE,
                bulletin_id TEXT,
                applied_at TEXT NOT NULL,
                warnings_json TEXT NOT NULL,
                receipt_json TEXT NOT NULL
            );
            """
        )

    def close(self) -> None:
        self._conn.close()

    @property
    def config(self) -> InnerBayRosterConfig:
        return self._config

    def update_config(self, config: InnerBayRosterConfig) -> None:
        self._config = config

    # ----------------------------------------------------------------- parsing
    @staticmethod
    def _evidence_scopes(payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Top-level payload plus an optional nested ``request`` envelope."""
        scopes = [payload]
        nested = payload.get("request")
        if isinstance(nested, dict):
            scopes.append(nested)
        return scopes

    @classmethod
    def _extract_leg_items(cls, payload: dict[str, Any]) -> list[dict[str, Any]]:
        for scope in cls._evidence_scopes(payload):
            for key in LEG_LIST_KEYS:
                value = scope.get(key)
                if isinstance(value, list) and value:
                    return [dict(item) for item in value if isinstance(item, dict)]
        # A payload that itself looks like a single segment.
        if payload.get("leg_id"):
            return [dict(payload)]
        nested = payload.get("request")
        if isinstance(nested, dict) and nested.get("leg_id"):
            return [dict(nested)]
        return []

    @classmethod
    def _extract_report_overrides(cls, payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
        overrides: dict[str, dict[str, Any]] = {}
        for scope in cls._evidence_scopes(payload):
            for key in REPORT_LIST_KEYS:
                value = scope.get(key)
                if not isinstance(value, list):
                    continue
                for report in value:
                    if not isinstance(report, dict) or not report.get("leg_id"):
                        continue
                    overrides[str(report["leg_id"])] = dict(report)
        return overrides

    @classmethod
    def _extract_warning_items(cls, payload: dict[str, Any]) -> list[dict[str, Any]]:
        keys = ("warnings", "gale_warnings", "warning_updates", "updates", "advisories")
        for scope in cls._evidence_scopes(payload):
            for key in keys:
                value = scope.get(key)
                if isinstance(value, list):
                    return [dict(item) for item in value if isinstance(item, dict)]
        if payload.get("warning_id"):
            return [dict(payload)]
        nested = payload.get("request")
        if isinstance(nested, dict) and nested.get("warning_id"):
            return [dict(nested)]
        return []

    def _parse_context(
        self, payload: dict[str, Any]
    ) -> tuple[InnerBayRosterConfig, datetime, datetime, datetime, str | None]:
        config = InnerBayRosterConfig.from_payload(payload)
        nested_request = payload.get("request")
        context_source = nested_request if isinstance(nested_request, dict) else payload

        as_of_raw = payload.get("as_of") or payload.get("decision_at") or payload.get("now") or context_source.get("as_of")
        as_of = parse_utc_instant(as_of_raw) if as_of_raw else datetime.now(timezone.utc)

        start_raw = (
            payload.get("slot_start")
            or payload.get("training_start")
            or payload.get("start")
            or context_source.get("slot_start")
            or context_source.get("slot_start_utc")
        )
        end_raw = (
            payload.get("slot_end")
            or payload.get("training_end")
            or payload.get("end")
            or context_source.get("slot_end")
            or context_source.get("slot_end_utc")
        )
        slot_start = parse_utc_instant(start_raw) if start_raw else as_of
        slot_end = parse_utc_instant(end_raw) if end_raw else slot_start + timedelta(hours=2)
        if slot_end <= slot_start:
            raise InnerBayRosterError(
                "INVALID_SLOT_WINDOW", "slot_end must be strictly after slot_start"
            )

        explicit_request_id = payload.get("request_id") or context_source.get("request_id")
        return config, as_of, slot_start, slot_end, (str(explicit_request_id) if explicit_request_id else None)

    @staticmethod
    def _normalize_warnings(
        items: Sequence[dict[str, Any]],
    ) -> tuple[list[UpstreamBayWarning], list[str]]:
        warnings: list[UpstreamBayWarning] = []
        conflicts: list[str] = []
        for item in items:
            try:
                warning = UpstreamBayWarning.from_dict(item)
                g_start = parse_utc_instant(warning.gale_start)
                g_end = parse_utc_instant(warning.gale_end)
            except (InnerBayRosterError, ValueError) as exc:
                wid = str(item.get("warning_id") or item.get("id") or "UNKNOWN")
                conflicts.append(f"{RC_WARNING_MALFORMED}:{wid}:{getattr(exc, 'code', 'PARSE_ERROR')}")
                continue
            if g_end <= g_start:
                conflicts.append(f"{RC_WARNING_MALFORMED}:{warning.warning_id}:INVERTED_WINDOW")
                continue
            warnings.append(warning)
        return warnings, conflicts

    # ------------------------------------------------------------- decision core
    def _evaluate(
        self,
        segments: Sequence[BaySegmentInput],
        warnings: Sequence[UpstreamBayWarning],
        as_of: datetime,
        slot_start: datetime,
        slot_end: datetime,
        config: InnerBayRosterConfig,
    ) -> list[BaySegmentDecision]:
        """Apply the scope x freshness matrix to every candidate segment."""
        decisions: list[BaySegmentDecision] = []
        for seg in segments:
            decisions.append(
                self._evaluate_segment(seg, warnings, as_of, slot_start, slot_end, config)
            )
        # Stable ordering: admitted first? Keep candidate order in output; sort
        # only for deterministic canonical hashes via caller. Here preserve order.
        return decisions

    def _evaluate_segment(
        self,
        seg: BaySegmentInput,
        warnings: Sequence[UpstreamBayWarning],
        as_of: datetime,
        slot_start: datetime,
        slot_end: datetime,
        config: InnerBayRosterConfig,
    ) -> BaySegmentDecision:
        base_kwargs: dict[str, Any] = dict(
            leg_id=seg.leg_id,
            sector=seg.sector,
            report_updated_at=canonical_iso(seg.report_updated_at),
            gust_knots=seg.gust_knots,
            swell_height_m=seg.swell_height_m,
        )

        # Axis 0: roster only serves the configured bay sectors.
        if seg.sector not in config.bay_sectors:
            return BaySegmentDecision(
                **base_kwargs,
                admitted=False,
                decision=DECISION_EXCLUDED,
                reason_code=RC_OUT_OF_BAY_SCOPE,
                reason_detail=(
                    f"Sector {seg.sector} is outside inner-bay roster scope "
                    f"{list(config.bay_sectors)}; not admitted to bay scoring."
                ),
            )

        # Axis 1: formal upstream warning scope overlapping the training slot.
        # Warned segments are hard-excluded before any freshness consideration.
        hitting: list[UpstreamBayWarning] = []
        for warning in warnings:
            try:
                w_start = parse_utc_instant(warning.gale_start)
                w_end = parse_utc_instant(warning.gale_end)
            except ValueError:
                continue
            if not half_open_overlap(slot_start, slot_end, w_start, w_end):
                continue
            if warning.formal_covers(seg):
                hitting.append(warning)

        if hitting:
            ids = tuple(sorted({w.warning_id for w in hitting}))
            peaks = max(w.peak_gust_knots for w in hitting)
            return BaySegmentDecision(
                **base_kwargs,
                admitted=False,
                decision=DECISION_EXCLUDED,
                reason_code=RC_WARNING_SCOPE_HIT,
                warning_ids=ids,
                reason_detail=(
                    f"Segment is inside the formal scope of active warning(s) {list(ids)} "
                    f"overlapping the training window (peak up to {peaks:.1f} kt); "
                    "warned segments must not participate in standardization or scoring."
                ),
            )

        # Axis 2: report timeliness and completeness.
        report_dt: datetime | None = None
        age_hours: float | None = None
        if seg.report_updated_at:
            try:
                report_dt = parse_utc_instant(seg.report_updated_at)
                age_hours = max(0.0, (slot_start - report_dt).total_seconds() / 3600.0)
            except ValueError:
                report_dt = None
                age_hours = None

        half_life = max(0.25, config.half_life_hours)
        freshness_weight = (
            math.exp(-math.log(2.0) * (age_hours / half_life)) if age_hours is not None else 0.0
        )
        complete = seg.completeness != PARTIAL and seg.completeness != MISSING

        # Bay-ingress watch: an outer-sea warning that may propagate into the bay
        # during the slot raises the freshness bar for non-warned bay segments.
        threat_warnings: list[UpstreamBayWarning] = []
        for warning in warnings:
            if not warning.bay_ingress_risk:
                continue
            try:
                w_start = parse_utc_instant(warning.gale_start)
                w_end = parse_utc_instant(warning.gale_end)
            except ValueError:
                continue
            if half_open_overlap(slot_start, slot_end, w_start, w_end):
                threat_warnings.append(warning)
        threat_ids = tuple(sorted({w.warning_id for w in threat_warnings}))
        under_threat = bool(threat_warnings)

        if seg.completeness == MISSING or report_dt is None:
            return BaySegmentDecision(
                **base_kwargs,
                admitted=False,
                decision=DECISION_EXCLUDED,
                reason_code=RC_REPORT_MISSING,
                threat_warning_ids=threat_ids,
                report_age_hours=None,
                report_complete=False,
                freshness_weight=0.0,
                reason_detail=(
                    "No parseable inner-bay report timestamp/observation is available; "
                    "timeliness cannot be established and the segment cannot be standardized."
                ),
            )

        if seg.swell_height_m is None and seg.gust_knots is None:
            return BaySegmentDecision(
                **base_kwargs,
                admitted=False,
                decision=DECISION_EXCLUDED,
                reason_code=RC_TELEMETRY_MISSING,
                warning_ids=(),
                threat_warning_ids=threat_ids,
                report_age_hours=round(age_hours, 4) if age_hours is not None else None,
                report_complete=complete,
                freshness_weight=round(freshness_weight, 8),
                reason_detail=(
                    "Bay report carries no swell/gust telemetry; Welford standardization "
                    "and airworthiness scoring have no evidence channel."
                ),
            )

        assert age_hours is not None
        age_round = round(age_hours, 4)

        if age_hours > config.hard_max_age_hours:
            return BaySegmentDecision(
                **base_kwargs,
                admitted=False,
                decision=DECISION_EXCLUDED,
                reason_code=RC_REPORT_EXPIRED,
                threat_warning_ids=threat_ids,
                report_age_hours=age_round,
                report_complete=complete,
                freshness_weight=round(freshness_weight, 8),
                reason_detail=(
                    f"Latest bay report is {age_hours:.2f} h old, beyond hard expiry "
                    f"{config.hard_max_age_hours:.1f} h; stale evidence is not admitted to scoring."
                ),
            )

        if under_threat and config.require_complete_under_threat:
            if seg.completeness == PARTIAL:
                return BaySegmentDecision(
                    **base_kwargs,
                    admitted=False,
                    decision=DECISION_EXCLUDED,
                    reason_code=RC_STALE_UNDER_THREAT,
                    threat_warning_ids=threat_ids,
                    report_age_hours=age_round,
                    report_complete=False,
                    freshness_weight=round(freshness_weight, 8),
                    reason_detail=(
                        f"Upstream warning(s) {list(threat_ids)} may bring gusts into the bay; "
                        "the inner-bay report is only partially complete and cannot clear the "
                        "segment before the training slot."
                    ),
                )
            if age_hours > config.fresh_max_age_hours:
                return BaySegmentDecision(
                    **base_kwargs,
                    admitted=False,
                    decision=DECISION_EXCLUDED,
                    reason_code=RC_STALE_UNDER_THREAT,
                    threat_warning_ids=threat_ids,
                    report_age_hours=age_round,
                    report_complete=complete,
                    freshness_weight=round(freshness_weight, 8),
                    reason_detail=(
                        f"Upstream warning(s) {list(threat_ids)} may enter the inner bay and the "
                        f"latest report is {age_hours:.2f} h old (> fresh SLA "
                        f"{config.fresh_max_age_hours:.1f} h); reusing it risks missing the "
                        "incoming storm, so the segment is excluded."
                    ),
                )

        if seg.completeness == PARTIAL:
            return BaySegmentDecision(
                **base_kwargs,
                admitted=True,
                decision=DECISION_ELIGIBLE,
                reason_code=RC_ELIGIBLE_PARTIAL,
                threat_warning_ids=threat_ids,
                report_age_hours=age_round,
                report_complete=False,
                freshness_weight=round(freshness_weight, 8),
                reason_detail=(
                    f"Partial bay report ({age_hours:.2f} h old) admitted because no warning scope "
                    "or ingress watch threatens the bay; downstream decay discounts its age."
                ),
            )

        if age_hours > config.fresh_max_age_hours:
            return BaySegmentDecision(
                **base_kwargs,
                admitted=True,
                decision=DECISION_ELIGIBLE,
                reason_code=RC_ELIGIBLE_AGED,
                threat_warning_ids=threat_ids,
                report_age_hours=age_round,
                report_complete=True,
                freshness_weight=round(freshness_weight, 8),
                reason_detail=(
                    f"Report is {age_hours:.2f} h old (past fresh SLA "
                    f"{config.fresh_max_age_hours:.1f} h but within hard expiry "
                    f"{config.hard_max_age_hours:.1f} h) and no bay-reaching warning is active; "
                    "admitted with time-decay weight for standardization/scoring."
                ),
            )

        return BaySegmentDecision(
            **base_kwargs,
            admitted=True,
            decision=DECISION_ELIGIBLE,
            reason_code=RC_ELIGIBLE_FRESH,
            threat_warning_ids=threat_ids,
            report_age_hours=age_round,
            report_complete=True,
            freshness_weight=round(freshness_weight, 8),
            reason_detail=(
                f"Complete bay report is {age_hours:.2f} h old within fresh SLA "
                f"{config.fresh_max_age_hours:.1f} h and no warning scope hits the segment."
            ),
        )

    # ------------------------------------------------------------- roster issue
    def _build_evidence_payload(
        self,
        config: InnerBayRosterConfig,
        slot_start: datetime,
        slot_end: datetime,
        segments: Sequence[BaySegmentInput],
        warnings: Sequence[UpstreamBayWarning],
    ) -> dict[str, Any]:
        # The fingerprint covers client-supplied decision evidence only. The
        # server-side decision clock (``as_of`` when omitted) is operational
        # metadata, so an automatic retry of the same body always replays.
        return {
            "context": {
                "slot_start": slot_start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "slot_end": slot_end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "config": config.to_dict(),
            },
            "segments": [seg.canonical() for seg in segments],
            "warnings": [w.canonical() for w in warnings],
        }

    def issue_roster(self, payload: dict[str, Any]) -> BayRoster:
        """Evaluate and persist a roster; identical request+evidence replays idempotently."""
        if not isinstance(payload, dict):
            raise InnerBayRosterError("BAD_REQUEST", "Roster payload must be a JSON object")

        config, as_of, slot_start, slot_end, explicit_request_id = self._parse_context(payload)
        overrides = self._extract_report_overrides(payload)
        leg_items = self._extract_leg_items(payload)
        if not leg_items:
            raise InnerBayRosterError(
                "EMPTY_BAY_CANDIDATES",
                "Roster request requires at least one segment under legs/segments/candidates",
            )
        segments = [
            BaySegmentInput.from_dict(item, overrides.get(str(item.get("leg_id") or "")))
            for item in leg_items
        ]
        warning_items = self._extract_warning_items(payload)
        warnings, conflicts = self._normalize_warnings(warning_items)

        evidence = self._build_evidence_payload(
            config, slot_start, slot_end, segments, warnings
        )
        evidence_hash = canonical_json_digest(evidence)[:24]
        request_id = explicit_request_id or f"BAY-REQ-{evidence_hash[:12]}"
        skipper_id = str(payload.get("skipper_id") or "TRAINING_TEAM")
        idempotency_key = f"{request_id}#{evidence_hash}"
        roster_id = f"IBROSTER-{_slug(request_id)}-{evidence_hash[:10]}"
        as_of_iso = as_of.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

        # Idempotent replay: same request id + same original evidence -> same roster.
        existing = self._fetch_roster_by_key(idempotency_key)
        if existing is not None:
            return self._row_to_roster(existing, replay=True)

        decisions = tuple(
            self._evaluate(segments, warnings, as_of, slot_start, slot_end, config)
        )
        status = ROSTER_ACTIVE if any(d.admitted for d in decisions) else ROSTER_REJECTED
        now_iso = utc_now_iso()

        roster = BayRoster(
            roster_id=roster_id,
            request_id=request_id,
            skipper_id=skipper_id,
            idempotency_key=idempotency_key,
            evidence_hash=evidence_hash,
            status=status,
            as_of_utc=as_of_iso,
            slot_start_utc=evidence["context"]["slot_start"],
            slot_end_utc=evidence["context"]["slot_end"],
            config=config,
            decisions=decisions,
            warnings=tuple(warnings),
            warning_conflicts=tuple(conflicts),
            created_at=now_iso,
        )

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            # Race-safe re-check inside the write transaction.
            raced = self._conn.execute(
                "SELECT * FROM bay_rosters WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if raced is not None:
                self._conn.execute("COMMIT")
                return self._row_to_roster(raced, replay=True)

            self._conn.execute(
                """
                INSERT INTO bay_rosters (
                    roster_id, idempotency_key, request_id, skipper_id, evidence_hash,
                    status, as_of_utc, slot_start_utc, slot_end_utc, config_json,
                    decisions_json, warnings_json, leg_evidence_json,
                    ledger_entry_id, ledger_seq_no, invalidation_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)
                """,
                (
                    roster.roster_id,
                    roster.idempotency_key,
                    roster.request_id,
                    roster.skipper_id,
                    roster.evidence_hash,
                    roster.status,
                    roster.as_of_utc,
                    roster.slot_start_utc,
                    roster.slot_end_utc,
                    json.dumps(config.to_dict(), sort_keys=True),
                    json.dumps([d.to_dict() for d in decisions], ensure_ascii=False, sort_keys=True),
                    json.dumps([w.canonical() for w in warnings], ensure_ascii=False, sort_keys=True),
                    json.dumps([seg.canonical() for seg in segments], ensure_ascii=False, sort_keys=True),
                    now_iso,
                    now_iso,
                ),
            )
            # Register the evidence warnings as the current upstream revisions.
            for warning in warnings:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO bay_warning_revisions
                        (warning_id, revision, bulletin_id, payload_json, applied_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        warning.warning_id,
                        warning.revision,
                        warning.bulletin_id,
                        json.dumps(warning.raw, ensure_ascii=False, sort_keys=True, default=str),
                        now_iso,
                    ),
                )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

        return roster

    # ----------------------------------------------------------------- queries
    def _row_to_roster(self, row: sqlite3.Row, replay: bool = False) -> BayRoster:
        config_data = json.loads(row["config_json"])
        config = InnerBayRosterConfig(**{k: v for k, v in config_data.items() if k in InnerBayRosterConfig.__dataclass_fields__})
        decision_dicts = json.loads(row["decisions_json"])
        decisions = tuple(BaySegmentDecision(**d) for d in decision_dicts)
        warning_dicts = json.loads(row["warnings_json"])
        warnings = tuple(UpstreamBayWarning.from_dict(w) for w in warning_dicts)
        invalidation = None
        if row["invalidation_json"]:
            inv = json.loads(row["invalidation_json"])
            invalidation = RosterInvalidation(
                roster_id=inv["roster_id"],
                request_id=inv["request_id"],
                bulletin_id=inv.get("bulletin_id"),
                reason_code=inv["reason_code"],
                invalidated_leg_ids=tuple(inv["invalidated_leg_ids"]),
                trigger_warning_ids=tuple(inv["trigger_warning_ids"]),
                previous_eligible_ids=tuple(inv["previous_eligible_ids"]),
                invalidated_at=inv["invalidated_at"],
            )
        return BayRoster(
            roster_id=str(row["roster_id"]),
            request_id=str(row["request_id"]),
            skipper_id=str(row["skipper_id"]),
            idempotency_key=str(row["idempotency_key"]),
            evidence_hash=str(row["evidence_hash"]),
            status=str(row["status"]),
            as_of_utc=str(row["as_of_utc"]),
            slot_start_utc=str(row["slot_start_utc"]),
            slot_end_utc=str(row["slot_end_utc"]),
            config=config,
            decisions=decisions,
            warnings=warnings,
            warning_conflicts=(),
            created_at=str(row["created_at"]),
            ledger_entry_id=row["ledger_entry_id"],
            ledger_seq_no=row["ledger_seq_no"],
            invalidation=invalidation,
            replay=replay,
        )

    def _fetch_roster_by_key(self, idempotency_key: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM bay_rosters WHERE idempotency_key = ?", (idempotency_key,)
        ).fetchone()

    def get_roster(self, roster_id: str) -> BayRoster | None:
        row = self._conn.execute(
            "SELECT * FROM bay_rosters WHERE roster_id = ?", (roster_id,)
        ).fetchone()
        return self._row_to_roster(row) if row is not None else None

    def get_latest_roster_by_request(self, request_id: str) -> BayRoster | None:
        row = self._conn.execute(
            "SELECT * FROM bay_rosters WHERE request_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        return self._row_to_roster(row) if row is not None else None

    def list_rosters(
        self, status: str | None = None, request_id: str | None = None, limit: int = 50
    ) -> list[BayRoster]:
        sql = "SELECT * FROM bay_rosters WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status = ?"
            params.append(status.upper())
        if request_id:
            sql += " AND request_id = ?"
            params.append(request_id)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        return [self._row_to_roster(row) for row in self._conn.execute(sql, params).fetchall()]

    def list_usable_rosters(self, limit: int = 50) -> list[BayRoster]:
        """Training-team usable lists: only ACTIVE rosters with admitted legs."""
        return [r for r in self.list_rosters(status=ROSTER_ACTIVE, limit=limit) if r.eligible]

    def attach_ledger(self, roster_id: str, ledger_entry_id: str, ledger_seq_no: int) -> None:
        self._conn.execute(
            "UPDATE bay_rosters SET ledger_entry_id = ?, ledger_seq_no = ?, updated_at = ? "
            "WHERE roster_id = ?",
            (ledger_entry_id, int(ledger_seq_no), utc_now_iso(), roster_id),
        )

    # ------------------------------------------------------- warning updates
    def _effective_warnings(self) -> list[UpstreamBayWarning]:
        """Latest revision per warning_id from the upstream revision registry."""
        rows = self._conn.execute(
            """
            SELECT r.payload_json FROM bay_warning_revisions r
            JOIN (
                SELECT warning_id, MAX(revision) AS max_rev
                FROM bay_warning_revisions GROUP BY warning_id
            ) latest ON latest.warning_id = r.warning_id AND latest.max_rev = r.revision
            """
        ).fetchall()
        warnings: list[UpstreamBayWarning] = []
        for row in rows:
            try:
                warnings.append(UpstreamBayWarning.from_dict(json.loads(row["payload_json"])))
            except InnerBayRosterError:
                continue
        return warnings

    def apply_warning_update(self, payload: dict[str, Any]) -> WarningUpdateReceipt:
        """Merge an upstream bulletin/revision and invalidate rosters now hit by the bay."""
        if not isinstance(payload, dict):
            raise InnerBayRosterError("BAD_REQUEST", "Warning update payload must be a JSON object")

        bulletin_id = payload.get("bulletin_id") or payload.get("update_id") or payload.get("bulletin")
        bulletin_id = str(bulletin_id) if bulletin_id else None
        applied_at = utc_now_iso()
        items = self._extract_warning_items(payload)
        if not items:
            raise InnerBayRosterError(
                "EMPTY_WARNING_UPDATE", "Warning update requires at least one warning record"
            )
        warnings, _conflicts = self._normalize_warnings(items)
        if not warnings:
            raise InnerBayRosterError(
                "NO_VALID_WARNING_UPDATE", "Warning update contained no parseable valid windows"
            )

        update_key = str(
            payload.get("update_key")
            or bulletin_id
            or canonical_json_digest([w.canonical() for w in warnings])[:24]
        )

        existing_update = self._conn.execute(
            "SELECT receipt_json FROM bay_warning_updates WHERE update_key = ?", (update_key,)
        ).fetchone()
        if existing_update is not None:
            return self._receipt_from_json(existing_update["receipt_json"], already_applied=True)

        invalidations: list[RosterInvalidation] = []
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            for warning in warnings:
                self._conn.execute(
                    """
                    INSERT INTO bay_warning_revisions
                        (warning_id, revision, bulletin_id, payload_json, applied_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(warning_id, revision) DO UPDATE SET
                        bulletin_id = excluded.bulletin_id,
                        payload_json = excluded.payload_json,
                        applied_at = excluded.applied_at
                    """,
                    (
                        warning.warning_id,
                        warning.revision,
                        warning.bulletin_id or bulletin_id,
                        json.dumps(warning.raw, ensure_ascii=False, sort_keys=True, default=str),
                        applied_at,
                    ),
                )

            effective = self._effective_warnings()
            active_rows = self._conn.execute(
                "SELECT * FROM bay_rosters WHERE status = ? ORDER BY created_at ASC, rowid ASC",
                (ROSTER_ACTIVE,),
            ).fetchall()

            for row in active_rows:
                roster = self._row_to_roster(row)
                segments = [
                    BaySegmentInput.from_dict(seg_dict)
                    for seg_dict in json.loads(row["leg_evidence_json"])
                ]
                slot_start = parse_utc_instant(row["slot_start_utc"])
                slot_end = parse_utc_instant(row["slot_end_utc"])
                as_of = parse_utc_instant(row["as_of_utc"])
                new_decisions = self._evaluate(
                    segments, effective, as_of, slot_start, slot_end, roster.config
                )
                new_by_id = {d.leg_id: d for d in new_decisions}
                previous_eligible = [d.leg_id for d in roster.decisions if d.admitted]
                newly_lost = [
                    lid
                    for lid in previous_eligible
                    if lid in new_by_id and not new_by_id[lid].admitted
                ]
                if not newly_lost:
                    continue

                trigger_ids = sorted(
                    {
                        wid
                        for lid in newly_lost
                        for wid in new_by_id[lid].warning_ids
                        if wid
                    }
                    | {
                        wid
                        for lid in newly_lost
                        for wid in new_by_id[lid].threat_warning_ids
                    }
                )
                invalidation = RosterInvalidation(
                    roster_id=roster.roster_id,
                    request_id=roster.request_id,
                    bulletin_id=bulletin_id,
                    reason_code=RC_ROSTER_INVALIDATED,
                    invalidated_leg_ids=tuple(newly_lost),
                    trigger_warning_ids=tuple(trigger_ids),
                    previous_eligible_ids=tuple(previous_eligible),
                    invalidated_at=applied_at,
                )
                invalidations.append(invalidation)
                self._conn.execute(
                    """
                    UPDATE bay_rosters
                       SET status = ?, invalidation_json = ?, updated_at = ?
                     WHERE roster_id = ?
                    """,
                    (
                        ROSTER_INVALIDATED,
                        json.dumps(invalidation.to_dict(), ensure_ascii=False, sort_keys=True),
                        applied_at,
                        roster.roster_id,
                    ),
                )

            active_count = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM bay_rosters WHERE status = ?", (ROSTER_ACTIVE,)
            ).fetchone()["cnt"]

            cursor = self._conn.execute(
                """
                INSERT INTO bay_warning_updates
                    (update_key, bulletin_id, applied_at, warnings_json, receipt_json)
                VALUES (?, ?, ?, ?, '{}')
                """,
                (
                    update_key,
                    bulletin_id,
                    applied_at,
                    json.dumps([w.canonical() for w in warnings], ensure_ascii=False, sort_keys=True),
                ),
            )
            update_seq = int(cursor.lastrowid)
            receipt = WarningUpdateReceipt(
                update_seq=update_seq,
                update_key=update_key,
                bulletin_id=bulletin_id,
                applied_at=applied_at,
                warning_count=len(warnings),
                stored_warning_ids=tuple(w.warning_id for w in warnings),
                invalidated=tuple(invalidations),
                active_roster_count=int(active_count),
                already_applied=False,
            )
            self._conn.execute(
                "UPDATE bay_warning_updates SET receipt_json = ? WHERE update_seq = ?",
                (json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True), update_seq),
            )
            self._conn.execute("COMMIT")
        except sqlite3.IntegrityError:
            self._conn.execute("ROLLBACK")
            raced = self._conn.execute(
                "SELECT receipt_json FROM bay_warning_updates WHERE update_key = ?", (update_key,)
            ).fetchone()
            if raced is not None:
                return self._receipt_from_json(raced["receipt_json"], already_applied=True)
            raise
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

        return receipt

    @staticmethod
    def _receipt_from_json(raw_json: str, already_applied: bool = False) -> WarningUpdateReceipt:
        data = json.loads(raw_json)
        invalidated = tuple(
            RosterInvalidation(**item) for item in data.pop("invalidated_rosters", [])
        )
        fields = WarningUpdateReceipt.__dataclass_fields__
        kwargs = {key: value for key, value in data.items() if key in fields}
        kwargs["invalidated"] = invalidated
        kwargs["already_applied"] = already_applied
        return WarningUpdateReceipt(**kwargs)

    def list_warning_updates(self, limit: int = 20) -> list[WarningUpdateReceipt]:
        rows = self._conn.execute(
            "SELECT receipt_json FROM bay_warning_updates ORDER BY update_seq DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        ).fetchall()
        return [self._receipt_from_json(row["receipt_json"]) for row in rows]

    # ------------------------------------------------------- policy broadcast
    def invalidate_cache(self, new_config_hash: str, new_policy_version: int) -> int:
        """Broadcast hook compatibility: roster decisions are persisted, not cached."""
        return 0
