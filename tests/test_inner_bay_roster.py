"""Tests for the inner-bay training roster gate.

Covers the task invariants:
* warning scope x report timeliness decides admission to Welford/scoring;
* warned segments are hard-excluded and never scored;
* whole-order rejection still writes every exclusion into the hash ledger;
* identical request + original evidence retries do not double-book;
* upstream warning revisions reaching the inner bay invalidate issued rosters.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from sail_regatta_rank import SailRegattaOrchestrator
from sail_regatta_rank.cli import main as cli_main
from sail_regatta_rank.http_api import create_http_server
from sail_regatta_rank.inner_bay_roster import (
    RC_ELIGIBLE_FRESH,
    RC_REPORT_EXPIRED,
    RC_STALE_UNDER_THREAT,
    RC_WARNING_SCOPE_HIT,
    ROSTER_ACTIVE,
    ROSTER_INVALIDATED,
    ROSTER_REJECTED,
    InnerBayRosterError,
    InnerBayRosterService,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_ROSTER = json.loads(
    (PROJECT_ROOT / "sample_data" / "inner_bay_roster_request.json").read_text(encoding="utf-8")
)
SAMPLE_UPDATE = json.loads(
    (PROJECT_ROOT / "sample_data" / "inner_bay_warning_update.json").read_text(encoding="utf-8")
)


def roster_payload(**overrides: object) -> dict:
    payload = json.loads(json.dumps(SAMPLE_ROSTER))
    payload.update(overrides)
    return payload


class TestInnerBayRosterGate(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = InnerBayRosterService(":memory:")

    def tearDown(self) -> None:
        self.svc.close()

    def test_sample_scenario_matrix(self) -> None:
        roster = self.svc.issue_roster(roster_payload())
        self.assertEqual(roster.status, ROSTER_ACTIVE)
        self.assertEqual([d.leg_id for d in roster.eligible], ["LEG-IB-101", "LEG-IB-102"])
        by_id = {d.leg_id: d for d in roster.decisions}

        self.assertEqual(by_id["LEG-IB-101"].reason_code, RC_ELIGIBLE_FRESH)
        self.assertTrue(by_id["LEG-IB-101"].admitted)
        self.assertGreater(by_id["LEG-IB-101"].freshness_weight, 0.85)

        # 2h10m old under an active bay-ingress watch exceeds the 2h fresh SLA.
        self.assertEqual(by_id["LEG-IB-103"].reason_code, RC_STALE_UNDER_THREAT)
        self.assertFalse(by_id["LEG-IB-103"].admitted)
        self.assertIn("W-OUTER-GUST-0707", by_id["LEG-IB-103"].threat_warning_ids)

        # 3.5h complete report still too old for the strict threat regime.
        self.assertEqual(by_id["LEG-IB-104"].reason_code, RC_STALE_UNDER_THREAT)

        # 7h old is beyond the hard 6h expiry regardless of the warning.
        self.assertEqual(by_id["LEG-IB-105"].reason_code, RC_REPORT_EXPIRED)

        # Partial report under ingress threat cannot clear the segment.
        self.assertEqual(by_id["LEG-IB-106"].reason_code, RC_STALE_UNDER_THREAT)
        self.assertFalse(by_id["LEG-IB-106"].report_complete)

        # The inverted dirty warning is quarantined as a conflict, not a crash.
        self.assertTrue(any("W-BAY-MALFORMED-0707" in c for c in roster.warning_conflicts))
        # The valid outer warning is registered with its revision.
        self.assertIn("W-OUTER-GUST-0707", {w.warning_id for w in roster.warnings})

    def test_warned_segment_is_excluded_even_with_fresh_report(self) -> None:
        payload = {
            "request_id": "UNIT-WARN-1",
            "skipper_id": "SKP-U",
            "as_of": "2026-12-07T08:30:00Z",
            "slot_start": "2026-12-07T09:00:00Z",
            "slot_end": "2026-12-07T11:00:00Z",
            "legs": [
                {
                    "leg_id": "LEG-BAY-FRESH",
                    "sector": "INNER_BAY",
                    "report_status": "COMPLETE",
                    "report_updated_at": "2026-12-07T08:55:00Z",
                    "swell_height_m": 0.5,
                    "gust_knots": 12.0,
                }
            ],
            "warnings": [
                {
                    "warning_id": "W-BAY-DIRECT",
                    "sector": "INNER_BAY",
                    "gale_start": "2026-12-07T08:30:00Z",
                    "gale_end": "2026-12-07T11:30:00Z",
                    "peak_gust_knots": 34.0,
                }
            ],
        }
        roster = self.svc.issue_roster(payload)
        self.assertEqual(roster.status, ROSTER_REJECTED)
        self.assertEqual(len(roster.eligible), 0)
        decision = roster.excluded[0]
        self.assertEqual(decision.reason_code, RC_WARNING_SCOPE_HIT)
        self.assertEqual(decision.warning_ids, ("W-BAY-DIRECT",))

    def test_half_open_boundary_and_timezone_scope(self) -> None:
        base = {
            "request_id": "UNIT-BOUNDARY",
            "skipper_id": "SKP-U",
            "as_of": "2026-12-07T09:30:00Z",
            "slot_start": "2026-12-07T10:00:00Z",
            "slot_end": "2026-12-07T12:00:00Z",
            "legs": [
                {
                    "leg_id": "LEG-Touch",
                    "sector": "INNER_BAY",
                    "report_updated_at": "2026-12-07T09:40:00Z",
                    "swell_height_m": 0.6,
                    "gust_knots": 13.0,
                }
            ],
        }
        # Warning [08:00+08, 10:00+08) == [00:00Z, 02:00Z)? No: 16:00+08 == 08:00Z.
        # Here [16:00+08,18:00+08) == [08:00Z,10:00Z) touches slot start at 10:00Z.
        touching_start = dict(
            base,
            warnings=[
                {
                    "warning_id": "W-TOUCH-START",
                    "sector": "INNER_BAY",
                    "gale_start": "2026-12-07T16:00:00+08:00",
                    "gale_end": "2026-12-07T18:00:00+08:00",
                }
            ],
        )
        roster = self.svc.issue_roster(touching_start)
        self.assertEqual(roster.eligible[0].reason_code, RC_ELIGIBLE_FRESH)

        # Warning [12:00Z, 14:00Z) touches slot end at 12:00Z -> no overlap.
        touching_end = dict(
            base,
            request_id="UNIT-BOUNDARY-END",
            warnings=[
                {
                    "warning_id": "W-TOUCH-END",
                    "sector": "INNER_BAY",
                    "gale_start": "2026-12-07T12:00:00Z",
                    "gale_end": "2026-12-07T14:00:00Z",
                }
            ],
        )
        roster2 = self.svc.issue_roster(touching_end)
        self.assertTrue(roster2.eligible)

        # Strict overlap (one second inside) must exclude.
        overlapping = dict(
            base,
            request_id="UNIT-BOUNDARY-OVERLAP",
            warnings=[
                {
                    "warning_id": "W-OVERLAP",
                    "sector": "INNER_BAY",
                    "gale_start": "2026-12-07T11:59:00Z",
                    "gale_end": "2026-12-07T12:01:00Z",
                }
            ],
        )
        roster3 = self.svc.issue_roster(overlapping)
        self.assertEqual(roster3.excluded[0].reason_code, RC_WARNING_SCOPE_HIT)

    def test_aged_report_without_threat_is_admitted_with_decay(self) -> None:
        payload = {
            "request_id": "UNIT-AGED",
            "skipper_id": "SKP-U",
            "as_of": "2026-12-07T11:00:00Z",
            "slot_start": "2026-12-07T12:00:00Z",
            "slot_end": "2026-12-07T14:00:00Z",
            "fresh_max_age_hours": 1.0,
            "hard_max_age_hours": 6.0,
            "legs": [
                {
                    "leg_id": "LEG-AGED",
                    "sector": "INNER_BAY",
                    "report_status": "COMPLETE",
                    "report_updated_at": "2026-12-07T09:00:00Z",
                    "swell_height_m": 0.7,
                    "gust_knots": 14.0,
                }
            ],
            "warnings": [],
        }
        roster = self.svc.issue_roster(payload)
        decision = roster.eligible[0]
        self.assertEqual(decision.reason_code, "BAY_REPORT_AGED")
        self.assertAlmostEqual(decision.report_age_hours, 3.0, places=4)
        self.assertLess(decision.freshness_weight, 1.0)
        self.assertGreater(decision.freshness_weight, 0.0)

    def test_missing_report_and_telemetry_are_excluded(self) -> None:
        payload = {
            "request_id": "UNIT-MISSING",
            "skipper_id": "SKP-U",
            "slot_start": "2026-12-07T09:00:00Z",
            "slot_end": "2026-12-07T11:00:00Z",
            "legs": [
                {"leg_id": "LEG-NO-TS", "sector": "INNER_BAY", "gust_knots": 12.0},
                {
                    "leg_id": "LEG-NO-METEO",
                    "sector": "INNER_BAY",
                    "report_updated_at": "2026-12-07T08:50:00Z",
                },
            ],
        }
        roster = self.svc.issue_roster(payload)
        by_id = {d.leg_id: d for d in roster.decisions}
        self.assertEqual(by_id["LEG-NO-TS"].reason_code, "BAY_REPORT_MISSING")
        self.assertEqual(by_id["LEG-NO-METEO"].reason_code, "BAY_TELEMETRY_MISSING")
        self.assertEqual(roster.status, ROSTER_REJECTED)

    def test_idempotent_retry_same_evidence(self) -> None:
        payload = roster_payload()
        first = self.svc.issue_roster(payload)
        second = self.svc.issue_roster(json.loads(json.dumps(payload)))
        self.assertTrue(second.replay)
        self.assertEqual(first.roster_id, second.roster_id)
        self.assertEqual(first.idempotency_key, second.idempotency_key)
        count = self.svc._conn.execute("SELECT COUNT(*) AS c FROM bay_rosters").fetchone()["c"]
        self.assertEqual(count, 1)

        # Changed evidence (newer report) is a new decision, not a replay.
        changed = roster_payload()
        changed["legs"][0]["report_updated_at"] = "2026-12-07T08:25:00Z"
        third = self.svc.issue_roster(changed)
        self.assertFalse(third.replay)
        self.assertNotEqual(third.roster_id, first.roster_id)
        count = self.svc._conn.execute("SELECT COUNT(*) AS c FROM bay_rosters").fetchone()["c"]
        self.assertEqual(count, 2)

    def test_warning_update_reaching_bay_invalidates_issued_roster(self) -> None:
        roster = self.svc.issue_roster(roster_payload())
        self.assertEqual(roster.status, ROSTER_ACTIVE)

        receipt = self.svc.apply_warning_update(json.loads(json.dumps(SAMPLE_UPDATE)))
        self.assertEqual(len(receipt.invalidated), 1)
        invalidation = receipt.invalidated[0]
        self.assertEqual(invalidation.roster_id, roster.roster_id)
        self.assertEqual(
            invalidation.invalidated_leg_ids, ("LEG-IB-101", "LEG-IB-102")
        )
        self.assertEqual(invalidation.trigger_warning_ids, ("W-OUTER-GUST-0707",))
        self.assertEqual(invalidation.reason_code, "BAY_ROSTER_INVALIDATED_BY_UPSTREAM_UPDATE")

        refreshed = self.svc.get_roster(roster.roster_id)
        self.assertEqual(refreshed.status, ROSTER_INVALIDATED)
        self.assertIsNotNone(refreshed.invalidation)
        self.assertEqual(self.svc.list_usable_rosters(), [])

        # Re-applying the same bulletin is an idempotent no-op receipt.
        again = self.svc.apply_warning_update(json.loads(json.dumps(SAMPLE_UPDATE)))
        self.assertTrue(again.already_applied)
        self.assertEqual(len(self.svc.list_warning_updates()), 1)

        # The original request retried with original evidence replays the now
        # invalidated roster and creates no second roster row.
        replay = self.svc.issue_roster(roster_payload())
        self.assertTrue(replay.replay)
        self.assertEqual(replay.status, ROSTER_INVALIDATED)
        count = self.svc._conn.execute("SELECT COUNT(*) AS c FROM bay_rosters").fetchone()["c"]
        self.assertEqual(count, 1)

    def test_unrelated_warning_update_keeps_roster_active(self) -> None:
        payload = {
            "request_id": "UNIT-UNRELATED",
            "skipper_id": "SKP-U",
            "slot_start": "2026-12-07T09:00:00Z",
            "slot_end": "2026-12-07T11:00:00Z",
            "legs": [
                {
                    "leg_id": "LEG-BAY-OK",
                    "sector": "INNER_BAY",
                    "report_updated_at": "2026-12-07T08:50:00Z",
                    "swell_height_m": 0.6,
                    "gust_knots": 13.0,
                }
            ],
            "warnings": [
                {
                    "warning_id": "W-OUTER-WATCH",
                    "sector": "OUTER_CHANNEL",
                    "propagates_to_bay": True,
                    "gale_start": "2026-12-07T08:00:00Z",
                    "gale_end": "2026-12-07T12:00:00Z",
                }
            ],
        }
        roster = self.svc.issue_roster(payload)
        self.assertEqual(len(roster.eligible), 1)

        receipt = self.svc.apply_warning_update(
            {
                "bulletin_id": "BUL-UNRELATED",
                "warnings": [
                    {
                        "warning_id": "W-OPENSOUND-NEW",
                        "sector": "OPEN_SOUND",
                        "gale_start": "2026-12-07T09:30:00Z",
                        "gale_end": "2026-12-07T11:30:00Z",
                        "peak_gust_knots": 36.0,
                    }
                ],
            }
        )
        self.assertEqual(len(receipt.invalidated), 0)
        self.assertEqual(
            self.svc.get_roster(roster.roster_id).status, ROSTER_ACTIVE
        )

    def test_missing_candidates_raises(self) -> None:
        with self.assertRaises(InnerBayRosterError) as ctx:
            self.svc.issue_roster({"request_id": "X", "legs": []})
        self.assertEqual(ctx.exception.code, "EMPTY_BAY_CANDIDATES")

    def test_nested_request_envelope_is_supported(self) -> None:
        inner = {
            "request_id": "UNIT-NESTED",
            "skipper_id": "SKP-U",
            "slot_start": "2026-12-07T09:00:00Z",
            "slot_end": "2026-12-07T11:00:00Z",
            "legs": [
                {
                    "leg_id": "LEG-NESTED-1",
                    "sector": "INNER_BAY",
                    "report_updated_at": "2026-12-07T08:50:00Z",
                    "swell_height_m": 0.6,
                    "gust_knots": 13.0,
                }
            ],
            "warnings": [],
        }
        roster = self.svc.issue_roster({"request": inner})
        self.assertEqual(roster.request_id, "UNIT-NESTED")
        self.assertEqual([d.leg_id for d in roster.eligible], ["LEG-NESTED-1"])


class TestInnerBayRosterOrchestrator(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "bay_roster_e2e.db"
        self.orch = SailRegattaOrchestrator(
            db_path=self.db_path, config_dir=PROJECT_ROOT / "configs"
        )

    def tearDown(self) -> None:
        self.orch.close()
        self._tmpdir.cleanup()

    def test_ledger_records_all_exclusions_and_retry_does_not_double_book(self) -> None:
        first = self.orch.issue_inner_bay_roster(roster_payload())
        self.assertEqual(first["status"], ROSTER_ACTIVE)
        self.assertFalse(first["replay"])
        entry = first["ledger_entry"]
        self.assertEqual(entry["selected_leg_ids"], ["LEG-IB-101", "LEG-IB-102"])
        excluded_ids = {item["leg_id"] for item in entry["excluded_legs"]}
        self.assertEqual(
            excluded_ids, {"LEG-IB-103", "LEG-IB-104", "LEG-IB-105", "LEG-IB-106"}
        )
        self.assertTrue(all(item["reason_code"] for item in entry["excluded_legs"]))

        second = self.orch.issue_inner_bay_roster(roster_payload())
        self.assertTrue(second["replay"])
        self.assertEqual(second["ledger_entry"]["seq_no"], entry["seq_no"])
        self.assertEqual(
            len(self.orch.ledger.list_entries(limit=100)), 1
        )
        report = self.orch.ledger.verify_hash_chain()
        self.assertTrue(report.valid)
        self.assertEqual(report.total_entries, 1)

    def test_whole_order_rejection_still_writes_exclusion_ledger(self) -> None:
        payload = {
            "request_id": "ORCH-REJECT-1",
            "skipper_id": "SKP-TRAIN-BASE",
            "cert_level": "RYA_COASTAL",
            "vessel_class": "J70_KEELBOAT",
            "slot_start": "2026-12-07T09:00:00Z",
            "slot_end": "2026-12-07T11:00:00Z",
            "legs": [
                {
                    "leg_id": "LEG-BAY-A",
                    "sector": "INNER_BAY",
                    "report_updated_at": "2026-12-07T08:50:00Z",
                    "swell_height_m": 0.6,
                    "gust_knots": 13.0,
                },
                {
                    "leg_id": "LEG-BAY-B",
                    "sector": "INNER_BAY",
                    "report_updated_at": "2026-12-07T08:55:00Z",
                    "swell_height_m": 0.7,
                    "gust_knots": 14.0,
                },
            ],
            "warnings": [
                {
                    "warning_id": "W-ALL-BAY",
                    "sector": "INNER_BAY",
                    "gale_start": "2026-12-07T08:00:00Z",
                    "gale_end": "2026-12-07T12:00:00Z",
                    "peak_gust_knots": 35.0,
                }
            ],
        }
        result = self.orch.issue_inner_bay_roster(payload)
        self.assertEqual(result["status"], ROSTER_REJECTED)
        self.assertEqual(result["eligible_legs"], [])
        self.assertIsNone(result["scoring"])
        self.assertIsNotNone(result["ledger_entry"])
        ledger_entry = result["ledger_entry"]
        self.assertEqual(ledger_entry["selected_leg_ids"], [])
        self.assertEqual(
            {item["leg_id"] for item in ledger_entry["excluded_legs"]},
            {"LEG-BAY-A", "LEG-BAY-B"},
        )
        self.assertTrue(
            all(item["reason_code"] == RC_WARNING_SCOPE_HIT for item in ledger_entry["excluded_legs"])
        )
        self.assertTrue(self.orch.ledger.verify_hash_chain().valid)

        # Retry the rejected order with the same evidence: still one ledger row.
        self.orch.issue_inner_bay_roster(payload)
        self.assertEqual(len(self.orch.ledger.list_entries(limit=100)), 1)

    def test_only_eligible_legs_enter_normalization_and_scoring(self) -> None:
        result = self.orch.issue_inner_bay_roster(roster_payload())
        eligible_ids = [item["leg_id"] for item in result["eligible_legs"]]
        self.assertEqual(eligible_ids, ["LEG-IB-101", "LEG-IB-102"])

        scoring = result["scoring"]
        self.assertIsNotNone(scoring)
        norm_ids = {item["leg_id"] for item in scoring["welford"]["normalized_legs"]}
        ranked_ids = {item["leg_id"] for item in scoring["safety_ranking"]["ranked_legs"]}
        self.assertEqual(norm_ids, set(eligible_ids))
        self.assertEqual(ranked_ids, set(eligible_ids))
        excluded_ids = {item["leg_id"] for item in result["excluded_legs"]}
        self.assertFalse(excluded_ids & norm_ids)
        self.assertFalse(excluded_ids & ranked_ids)

    def test_warning_update_invalidates_issued_roster(self) -> None:
        issued = self.orch.issue_inner_bay_roster(roster_payload())
        receipt = self.orch.apply_inner_bay_warning_update(json.loads(json.dumps(SAMPLE_UPDATE)))
        self.assertEqual(receipt["invalidated_count"], 1)

        view = self.orch.get_inner_bay_roster(roster_id=issued["roster_id"])
        self.assertEqual(view["status"], ROSTER_INVALIDATED)
        self.assertEqual(
            view["invalidation"]["invalidated_leg_ids"], ["LEG-IB-101", "LEG-IB-102"]
        )
        active = self.orch.list_inner_bay_rosters(status=ROSTER_ACTIVE)
        self.assertEqual(active["rosters"], [])
        # Invalidation is an roster-store audit event; the original decision ledger
        # entry remains the single booked accounting record.
        self.assertEqual(len(self.orch.ledger.list_entries(limit=100)), 1)

    def test_ledger_idempotency_key_dedupes_direct_appends(self) -> None:
        first = self.orch.ledger.append_decision(
            request_id="IDEM-LEDGER",
            skipper_id="SKP",
            config_hash="cfg-x",
            policy_version=1,
            selected_leg_ids=["L1"],
            excluded_legs=[{"leg_id": "L2", "reason_code": "BAY_WARNING_SCOPE_HIT"}],
            ood_rejected=False,
            ood_reasons=(),
            quota_summary={"INNER_BAY": 1},
            idempotency_key="inner-bay-roster:idem-key-1",
        )
        second = self.orch.ledger.append_decision(
            request_id="IDEM-LEDGER",
            skipper_id="SKP",
            config_hash="cfg-x",
            policy_version=1,
            selected_leg_ids=["L1"],
            excluded_legs=[{"leg_id": "L2", "reason_code": "BAY_WARNING_SCOPE_HIT"}],
            ood_rejected=False,
            ood_reasons=(),
            quota_summary={"INNER_BAY": 1},
            idempotency_key="inner-bay-roster:idem-key-1",
        )
        self.assertEqual(first.seq_no, second.seq_no)
        self.assertEqual(first.entry_id, second.entry_id)
        self.assertEqual(len(self.orch.ledger.list_entries(limit=100)), 1)
        self.assertTrue(self.orch.ledger.verify_hash_chain().valid)

    def test_http_api_roster_lifecycle(self) -> None:
        server, _ = create_http_server(host="127.0.0.1", port=0, orchestrator=self.orch)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps(roster_payload()).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/inner-bay/roster",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                first = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(first["status"], ROSTER_ACTIVE)
            roster_id = first["roster_id"]

            with urllib.request.urlopen(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/inner-bay/roster",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                ),
                timeout=5,
            ) as resp:
                retry = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(retry["replay"])
            self.assertEqual(retry["ledger_entry"]["seq_no"], first["ledger_entry"]["seq_no"])

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/inner-bay/rosters?status=ACTIVE", timeout=5
            ) as resp:
                listing = json.loads(resp.read().decode("utf-8"))
            self.assertEqual([r["roster_id"] for r in listing["rosters"]], [roster_id])

            update_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/inner-bay/warnings/update",
                data=json.dumps(SAMPLE_UPDATE).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(update_req, timeout=5) as resp:
                update = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(update["invalidated_count"], 1)

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/inner-bay/roster?roster_id={roster_id}",
                timeout=5,
            ) as resp:
                fetched = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(fetched["status"], ROSTER_INVALIDATED)

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/inner-bay/rosters?status=ACTIVE", timeout=5
            ) as resp:
                active_listing = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(active_listing["rosters"], [])

            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/inner-bay/roster?roster_id=NOPE", timeout=5
                )
                self.fail("expected 404")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 404)

            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/inner-bay/roster",
                data=json.dumps({"request_id": "BAD", "legs": []}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(bad_req, timeout=5)
                self.fail("expected 400 for empty candidates")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 400)
                payload_error = json.loads(exc.read().decode("utf-8"))
                self.assertEqual(payload_error["error"], "EMPTY_BAY_CANDIDATES")
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_bay_roster_and_update_exit_zero(self) -> None:
        db_path = self._tmpdir.name + "/cli_bay.db"
        rc_roster = cli_main(
            [
                "--db-path",
                db_path,
                "--config-dir",
                str(PROJECT_ROOT / "configs"),
                "bay-roster",
                "--input",
                str(PROJECT_ROOT / "sample_data" / "inner_bay_roster_request.json"),
            ]
        )
        self.assertEqual(rc_roster, 0)
        rc_update = cli_main(
            [
                "--db-path",
                db_path,
                "--config-dir",
                str(PROJECT_ROOT / "configs"),
                "bay-warning-update",
                "--input",
                str(PROJECT_ROOT / "sample_data" / "inner_bay_warning_update.json"),
            ]
        )
        self.assertEqual(rc_update, 0)


if __name__ == "__main__":
    unittest.main()
