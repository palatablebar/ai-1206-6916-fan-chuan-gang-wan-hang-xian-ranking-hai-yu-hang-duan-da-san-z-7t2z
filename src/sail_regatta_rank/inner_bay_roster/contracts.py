"""Contracts for the inner-bay training roster gate.

The gate resolves the harbor dispatch dilemma described in the task:

* an offshore gust warning may be published before inner-bay reports are
  complete -- waiting for the full report set misses the training slot;
* reusing stale inner-bay reports may miss a storm entering the bay.

Every candidate segment receives one of two decisions:

* ``ELIGIBLE``  -- the segment may enter single-pass Welford standardization
  and LegSafetyRanker airworthiness scoring;
* ``EXCLUDED``  -- the segment is barred from scoring and is written into the
  hash-chained ledger exclusion items (including whole-order rejection).

The decision combines the formal upstream warning scope (sector / exact leg /
coverage list / bay-ingress watch) with the bay report timeliness
(fresh SLA vs hard expiry, completeness).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


INNER_BAY_SECTOR = "INNER_BAY"

# Roster lifecycle statuses.
ROSTER_ACTIVE = "ACTIVE"
ROSTER_REJECTED = "REJECTED"
ROSTER_INVALIDATED = "INVALIDATED"

# Per-segment gate decisions.
DECISION_ELIGIBLE = "ELIGIBLE"
DECISION_EXCLUDED = "EXCLUDED"

# Canonical reason codes (also registered in docs/SPEC.md).
RC_ELIGIBLE_FRESH = "BAY_REPORT_FRESH"
RC_ELIGIBLE_AGED = "BAY_REPORT_AGED"
RC_ELIGIBLE_PARTIAL = "BAY_REPORT_PARTIAL"
RC_WARNING_SCOPE_HIT = "BAY_WARNING_SCOPE_HIT"
RC_STALE_UNDER_THREAT = "BAY_STALE_REPORT_UNDER_INGRESS_WARNING"
RC_REPORT_EXPIRED = "BAY_REPORT_EXPIRED"
RC_REPORT_MISSING = "BAY_REPORT_MISSING"
RC_TELEMETRY_MISSING = "BAY_TELEMETRY_MISSING"
RC_OUT_OF_BAY_SCOPE = "BAY_SECTOR_OUT_OF_SCOPE"
RC_ROSTER_INVALIDATED = "BAY_ROSTER_INVALIDATED_BY_UPSTREAM_UPDATE"
RC_WARNING_MALFORMED = "BAY_WARNING_MALFORMED"

# Report completeness normalization.
COMPLETE = "COMPLETE"
PARTIAL = "PARTIAL"
MISSING = "MISSING"

_COMPLETE_TOKENS = frozenset(
    {
        "complete", "completed", "full", "fresh", "ok", "ready", "reported",
        "已补齐", "完整", "齐全", "正常", "已更新",
    }
)
_PARTIAL_TOKENS = frozenset(
    {
        "partial", "partially_complete", "incomplete", "pending",
        "部分", "部分补齐", "未补齐", "不完整", "残缺",
    }
)
_MISSING_TOKENS = frozenset(
    {
        "missing", "none", "null", "unknown", "n/a", "na", "-", "--",
        "未知", "暂无", "无", "缺测",
    }
)

# Timestamp keys accepted on a segment/report evidence record.
REPORT_TS_KEYS = (
    "report_updated_at",
    "reported_at",
    "observed_at",
    "report_time",
    "observed_forecast_at",
    "forecast_updated_at",
    "updated_at",
    "timestamp",
)

# Candidate list keys accepted by the roster request payload.
LEG_LIST_KEYS = ("legs", "segments", "bay_legs", "candidates", "bay_segments")
REPORT_LIST_KEYS = ("bay_reports", "reports", "observations")

# Warning scope list keys (in addition to the scalar ``sector``).
SCOPE_LIST_KEYS = (
    "affected_sectors",
    "coverage_sectors",
    "scope_sectors",
    "affected_areas",
    "coverage",
    "scope",
    "areas",
)
BAY_THREAT_KEYS = (
    "bay_ingress_risk",
    "bay_ingress",
    "propagates_to_bay",
    "reaches_inner_bay",
    "inner_bay_threat",
    "storm_into_bay",
    "bay_reach",
)


class InnerBayRosterError(ValueError):
    """Raised when an inner-bay roster request or warning update is invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class InnerBayRosterConfig:
    """Versioned freshness SLA and gating thresholds for the bay roster gate."""

    fresh_max_age_hours: float = 2.0
    hard_max_age_hours: float = 6.0
    half_life_hours: float = 4.0
    bay_sectors: tuple[str, ...] = (INNER_BAY_SECTOR,)
    require_complete_under_threat: bool = True
    config_hash: str = "inner-bay-roster-seed"

    @classmethod
    def from_payload(cls, payload: dict[str, Any] | None) -> "InnerBayRosterConfig":
        data: dict[str, Any] = {}
        if isinstance(payload, dict):
            nested = payload.get("roster_policy") or payload.get("config") or payload.get("policy")
            sources = [payload]
            if isinstance(nested, dict):
                sources.append(nested)
            request_envelope = payload.get("request")
            if isinstance(request_envelope, dict):
                sources.append(request_envelope)
            for source in sources:
                for key in (
                    "fresh_max_age_hours",
                    "max_report_age_hours",
                    "freshness_max_age_hours",
                    "hard_max_age_hours",
                    "report_hard_max_age_hours",
                    "half_life_hours",
                    "require_complete_under_threat",
                    "config_hash",
                ):
                    if key in source and source[key] is not None:
                        data[key] = source[key]
            sectors = payload.get("bay_sectors")
            if isinstance(sectors, str):
                data["bay_sectors"] = tuple(
                    s.strip().upper().replace("-", "_") for s in sectors.split(",") if s.strip()
                )
            elif isinstance(sectors, (list, tuple)):
                data["bay_sectors"] = tuple(
                    str(s).strip().upper().replace("-", "_") for s in sectors if str(s).strip()
                )
        fresh = float(data.get("fresh_max_age_hours", cls.fresh_max_age_hours))
        hard = float(data.get("hard_max_age_hours", cls.hard_max_age_hours))
        if fresh <= 0 or hard <= 0:
            raise InnerBayRosterError(
                "INVALID_FRESHNESS_CONFIG", "freshness age thresholds must be positive hours"
            )
        if hard < fresh:
            raise InnerBayRosterError(
                "INVALID_FRESHNESS_CONFIG",
                "hard_max_age_hours must be >= fresh_max_age_hours",
            )
        half_life = float(data.get("half_life_hours", cls.half_life_hours))
        if half_life <= 0:
            raise InnerBayRosterError("INVALID_FRESHNESS_CONFIG", "half_life_hours must be positive")
        bay_sectors = tuple(data.get("bay_sectors", cls.bay_sectors)) or (INNER_BAY_SECTOR,)
        return cls(
            fresh_max_age_hours=fresh,
            hard_max_age_hours=hard,
            half_life_hours=half_life,
            bay_sectors=bay_sectors,
            require_complete_under_threat=bool(
                data.get("require_complete_under_threat", True)
            ),
            config_hash=str(data.get("config_hash", cls.config_hash)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "fresh_max_age_hours": self.fresh_max_age_hours,
            "hard_max_age_hours": self.hard_max_age_hours,
            "half_life_hours": self.half_life_hours,
            "bay_sectors": list(self.bay_sectors),
            "require_complete_under_threat": self.require_complete_under_threat,
        }


@dataclass(frozen=True)
class BaySegmentInput:
    """Normalized candidate bay segment with its latest report evidence."""

    leg_id: str
    sector: str
    report_updated_at: str | None
    completeness: str | None  # COMPLETE / PARTIAL / MISSING / None(unknown treated complete)
    swell_height_m: float | None
    gust_knots: float | None
    source_report_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def _normalize_completeness(raw: Any) -> str | None:
        if raw is None:
            return None
        text = str(raw).strip().lower()
        if not text:
            return None
        if text in _MISSING_TOKENS or any(token in text for token in ("缺测", "无报告")):
            return MISSING
        if text in _PARTIAL_TOKENS or any(token in text for token in ("partial", "incomplete", "部分", "未补齐")):
            return PARTIAL
        if text in _COMPLETE_TOKENS or any(token in text for token in ("complete", "full", "完整", "已补齐", "齐全")):
            return COMPLETE
        # Unknown explicit status: preserve as partial-ish evidence rather than
        # silently claiming a complete report.
        return PARTIAL

    @classmethod
    def from_dict(cls, item: dict[str, Any], report_override: dict[str, Any] | None = None) -> "BaySegmentInput":
        merged: dict[str, Any] = dict(item)
        if report_override:
            for key, value in report_override.items():
                if value is not None or key not in merged:
                    merged[key] = value
        leg_id = str(merged.get("leg_id") or merged.get("segment_id") or merged.get("id") or "")
        if not leg_id:
            raise InnerBayRosterError("MISSING_LEG_ID", "Every bay segment requires a non-empty leg_id")
        sector = str(merged.get("sector") or INNER_BAY_SECTOR).strip().upper().replace("-", "_")

        ts_raw: Any = None
        for key in REPORT_TS_KEYS:
            if merged.get(key) not in (None, ""):
                ts_raw = merged.get(key)
                break
        report_ts = str(ts_raw) if ts_raw is not None else None

        status_raw = merged.get("report_status", merged.get("completeness", merged.get("status")))
        completeness = cls._normalize_completeness(status_raw)

        def _opt_float(*keys: str) -> float | None:
            for key in keys:
                value = merged.get(key)
                if isinstance(value, bool) or value is None or value == "":
                    continue
                try:
                    return float(value)
                except (TypeError, ValueError):
                    continue
            return None

        swell = _opt_float("swell_height_m", "swell", "sig_wave_height_m")
        gust = _opt_float("gust_knots", "peak_gust_knots", "gust_kt", "wind_gust_knots")
        report_id = merged.get("report_id") or merged.get("observation_id")
        return cls(
            leg_id=leg_id,
            sector=sector,
            report_updated_at=report_ts,
            completeness=completeness,
            swell_height_m=swell,
            gust_knots=gust,
            source_report_id=str(report_id) if report_id else None,
            raw=dict(item),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "leg_id": self.leg_id,
            "sector": self.sector,
            "report_updated_at": self.report_updated_at,
            "completeness": self.completeness,
            "swell_height_m": self.swell_height_m,
            "gust_knots": self.gust_knots,
            "source_report_id": self.source_report_id,
        }


@dataclass(frozen=True)
class UpstreamBayWarning:
    """Upstream gust warning with formal scope coverage and bay-ingress watch flag."""

    warning_id: str
    sector: str
    gale_start: str
    gale_end: str
    peak_gust_knots: float = 30.0
    leg_id: str | None = None
    severity: str = "GALE_WARNING"
    revision: int = 1
    bulletin_id: str | None = None
    issued_at: str | None = None
    status: str = "ACTIVE"
    scope_sectors: tuple[str, ...] = ()
    bay_ingress_risk: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "UpstreamBayWarning":
        warning_id = str(payload.get("warning_id") or payload.get("id") or "")
        if not warning_id:
            raise InnerBayRosterError("MISSING_WARNING_ID", "Every upstream warning requires warning_id")
        gale_start = payload.get("gale_start") or payload.get("start") or payload.get("valid_from")
        gale_end = payload.get("gale_end") or payload.get("end") or payload.get("valid_to")
        if not gale_start or not gale_end:
            raise InnerBayRosterError(
                "MISSING_WARNING_WINDOW", f"Warning {warning_id} requires gale_start and gale_end"
            )

        sector = str(payload.get("sector") or "*").strip().upper().replace("-", "_")
        scope: list[str] = []
        for key in SCOPE_LIST_KEYS:
            value = payload.get(key)
            if value is None:
                continue
            if isinstance(value, str):
                scope.extend(s.strip().upper().replace("-", "_") for s in value.split(",") if s.strip())
            elif isinstance(value, (list, tuple)):
                scope.extend(
                    str(s).strip().upper().replace("-", "_") for s in value if str(s).strip()
                )
            if scope:
                break
        if not scope:
            scope = [sector]
        # Deduplicate while preserving order.
        scope_sectors = tuple(dict.fromkeys(scope))

        bay_threat = any(bool(payload.get(key)) for key in BAY_THREAT_KEYS)
        # A formal scope that already lists the inner bay is itself bay coverage.
        if INNER_BAY_SECTOR in scope_sectors:
            bay_threat = True

        revision_raw = payload.get("revision", payload.get("version", 1))
        try:
            revision = max(1, int(revision_raw))
        except (TypeError, ValueError):
            revision = 1

        status = str(payload.get("status") or "ACTIVE").strip().upper()
        leg_id = payload.get("leg_id")
        return cls(
            warning_id=warning_id,
            sector=sector,
            gale_start=str(gale_start),
            gale_end=str(gale_end),
            peak_gust_knots=float(payload.get("peak_gust_knots", 30.0) or 30.0),
            leg_id=str(leg_id) if leg_id else None,
            severity=str(payload.get("severity") or "GALE_WARNING"),
            revision=revision,
            bulletin_id=str(payload["bulletin_id"]) if payload.get("bulletin_id") else None,
            issued_at=str(payload["issued_at"]) if payload.get("issued_at") else None,
            status=status,
            scope_sectors=scope_sectors,
            bay_ingress_risk=bay_threat,
            raw=dict(payload),
        )

    def formal_covers(self, segment: BaySegmentInput) -> bool:
        """True when the warning's formal range covers the segment exactly or by sector."""
        if self.status not in ("ACTIVE", "ISSUED", "UPGRADED", "REVISED"):
            return False
        if self.leg_id is not None:
            return self.leg_id == segment.leg_id
        return "*" in self.scope_sectors or segment.sector in self.scope_sectors

    def canonical(self) -> dict[str, Any]:
        return {
            "warning_id": self.warning_id,
            "revision": self.revision,
            "bulletin_id": self.bulletin_id,
            "issued_at": self.issued_at,
            "sector": self.sector,
            "scope_sectors": list(self.scope_sectors),
            "gale_start": self.gale_start,
            "gale_end": self.gale_end,
            "peak_gust_knots": self.peak_gust_knots,
            "leg_id": self.leg_id,
            "severity": self.severity,
            "status": self.status,
            "bay_ingress_risk": self.bay_ingress_risk,
        }


@dataclass(frozen=True)
class BaySegmentDecision:
    """Per-segment gate verdict; eligible decisions are the only scoring inputs."""

    leg_id: str
    sector: str
    admitted: bool
    decision: str
    reason_code: str
    reason_detail: str
    warning_ids: tuple[str, ...] = ()
    threat_warning_ids: tuple[str, ...] = ()
    report_updated_at: str | None = None
    report_age_hours: float | None = None
    report_complete: bool = True
    freshness_weight: float = 0.0
    gust_knots: float | None = None
    swell_height_m: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "leg_id": self.leg_id,
            "sector": self.sector,
            "admitted": self.admitted,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "warning_ids": list(self.warning_ids),
            "threat_warning_ids": list(self.threat_warning_ids),
            "report_updated_at": self.report_updated_at,
            "report_age_hours": self.report_age_hours,
            "report_complete": self.report_complete,
            "freshness_weight": round(self.freshness_weight, 8),
            "gust_knots": self.gust_knots,
            "swell_height_m": self.swell_height_m,
        }

    def to_ledger_exclusion(self) -> dict[str, Any]:
        """Audit record shape consumed by SailRankLedgerService.excluded_legs."""
        return {
            "leg_id": self.leg_id,
            "sector": self.sector,
            "reason_code": self.reason_code,
            "decision": self.decision,
            "warning_ids": list(self.warning_ids),
            "threat_warning_ids": list(self.threat_warning_ids),
            "report_age_hours": self.report_age_hours,
            "report_updated_at": self.report_updated_at,
            "detail": self.reason_detail,
        }


@dataclass(frozen=True)
class RosterInvalidation:
    """Audit record for one issued roster invalidated by an upstream warning update."""

    roster_id: str
    request_id: str
    bulletin_id: str | None
    reason_code: str
    invalidated_leg_ids: tuple[str, ...]
    trigger_warning_ids: tuple[str, ...]
    previous_eligible_ids: tuple[str, ...]
    invalidated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "roster_id": self.roster_id,
            "request_id": self.request_id,
            "bulletin_id": self.bulletin_id,
            "reason_code": self.reason_code,
            "invalidated_leg_ids": list(self.invalidated_leg_ids),
            "trigger_warning_ids": list(self.trigger_warning_ids),
            "previous_eligible_ids": list(self.previous_eligible_ids),
            "invalidated_at": self.invalidated_at,
        }


@dataclass(frozen=True)
class BayRoster:
    """Persisted inner-bay roster issue result (idempotent by request + evidence)."""

    roster_id: str
    request_id: str
    skipper_id: str
    idempotency_key: str
    evidence_hash: str
    status: str
    as_of_utc: str
    slot_start_utc: str
    slot_end_utc: str
    config: InnerBayRosterConfig
    decisions: tuple[BaySegmentDecision, ...]
    warnings: tuple[UpstreamBayWarning, ...]
    warning_conflicts: tuple[str, ...]
    created_at: str
    ledger_entry_id: str | None = None
    ledger_seq_no: int | None = None
    invalidation: RosterInvalidation | None = None
    replay: bool = False

    @property
    def eligible(self) -> tuple[BaySegmentDecision, ...]:
        return tuple(d for d in self.decisions if d.admitted)

    @property
    def excluded(self) -> tuple[BaySegmentDecision, ...]:
        return tuple(d for d in self.decisions if not d.admitted)

    def to_dict(self) -> dict[str, Any]:
        return {
            "roster_id": self.roster_id,
            "request_id": self.request_id,
            "skipper_id": self.skipper_id,
            "idempotency_key": self.idempotency_key,
            "evidence_hash": self.evidence_hash,
            "status": self.status,
            "as_of_utc": self.as_of_utc,
            "slot_start_utc": self.slot_start_utc,
            "slot_end_utc": self.slot_end_utc,
            "config": self.config.to_dict(),
            "eligible_legs": [d.to_dict() for d in self.eligible],
            "excluded_legs": [d.to_dict() for d in self.excluded],
            "decisions": [d.to_dict() for d in self.decisions],
            "warning_conflicts": list(self.warning_conflicts),
            "warnings": [w.canonical() for w in self.warnings],
            "counts": {
                "candidates": len(self.decisions),
                "eligible": len(self.eligible),
                "excluded": len(self.excluded),
                "warned": sum(
                    1 for d in self.decisions if d.reason_code == RC_WARNING_SCOPE_HIT
                ),
            },
            "created_at": self.created_at,
            "ledger_entry_id": self.ledger_entry_id,
            "ledger_seq_no": self.ledger_seq_no,
            "invalidation": self.invalidation.to_dict() if self.invalidation else None,
            "replay": self.replay,
        }


@dataclass(frozen=True)
class WarningUpdateReceipt:
    """Result of applying an upstream warning revision/bulletin."""

    update_seq: int
    update_key: str
    bulletin_id: str | None
    applied_at: str
    warning_count: int
    stored_warning_ids: tuple[str, ...]
    invalidated: tuple[RosterInvalidation, ...]
    active_roster_count: int
    already_applied: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "update_seq": self.update_seq,
            "update_key": self.update_key,
            "bulletin_id": self.bulletin_id,
            "applied_at": self.applied_at,
            "warning_count": self.warning_count,
            "stored_warning_ids": list(self.stored_warning_ids),
            "invalidated_rosters": [item.to_dict() for item in self.invalidated],
            "invalidated_count": len(self.invalidated),
            "active_roster_count": self.active_roster_count,
            "already_applied": self.already_applied,
        }
