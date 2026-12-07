"""Inner-bay training roster gate: warning scope x report timeliness admission.

Produces the usable inner-bay list for the training team: warned segments are
barred from Welford standardization and airworthiness scoring, whole-order
rejections still write every exclusion into the hash-chained ledger, identical
request+evidence retries are idempotent, and upstream warning revisions that
reach the inner bay invalidate previously issued rosters.
"""

from .contracts import (
    INNER_BAY_SECTOR,
    ROSTER_ACTIVE,
    ROSTER_INVALIDATED,
    ROSTER_REJECTED,
    DECISION_ELIGIBLE,
    DECISION_EXCLUDED,
    InnerBayRosterConfig,
    InnerBayRosterError,
    BaySegmentInput,
    BaySegmentDecision,
    UpstreamBayWarning,
    BayRoster,
    RosterInvalidation,
    WarningUpdateReceipt,
    RC_ELIGIBLE_FRESH,
    RC_ELIGIBLE_AGED,
    RC_ELIGIBLE_PARTIAL,
    RC_WARNING_SCOPE_HIT,
    RC_STALE_UNDER_THREAT,
    RC_REPORT_EXPIRED,
    RC_REPORT_MISSING,
    RC_TELEMETRY_MISSING,
    RC_OUT_OF_BAY_SCOPE,
    RC_ROSTER_INVALIDATED,
    RC_WARNING_MALFORMED,
)
from .service import InnerBayRosterService, parse_utc_instant, half_open_overlap

__all__ = [
    "INNER_BAY_SECTOR",
    "ROSTER_ACTIVE",
    "ROSTER_REJECTED",
    "ROSTER_INVALIDATED",
    "DECISION_ELIGIBLE",
    "DECISION_EXCLUDED",
    "InnerBayRosterConfig",
    "InnerBayRosterError",
    "InnerBayRosterService",
    "BaySegmentInput",
    "BaySegmentDecision",
    "UpstreamBayWarning",
    "BayRoster",
    "RosterInvalidation",
    "WarningUpdateReceipt",
    "RC_ELIGIBLE_FRESH",
    "RC_ELIGIBLE_AGED",
    "RC_ELIGIBLE_PARTIAL",
    "RC_WARNING_SCOPE_HIT",
    "RC_STALE_UNDER_THREAT",
    "RC_REPORT_EXPIRED",
    "RC_REPORT_MISSING",
    "RC_TELEMETRY_MISSING",
    "RC_OUT_OF_BAY_SCOPE",
    "RC_ROSTER_INVALIDATED",
    "RC_WARNING_MALFORMED",
    "parse_utc_instant",
    "half_open_overlap",
]
