"""End-to-end integration tests covering CLI, HTTP server, WAL propagation, and degraded scenarios."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from news_ab_sentinel import cli
from news_ab_sentinel.server import create_server


def _http_request(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestEndToEndPipeline(unittest.TestCase):
    """End-to-end tests across CLI, ThreadingHTTPServer, SQLite WAL, and M1..M7 invariants."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_e2e_news_ab_")
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_returns_valid_json_with_zero_overlap_and_cuped_reduction(self) -> None:
        """CLI `demo` runs full M1..M7 pipeline on normal window with exact slot conservation."""
        buf = io.StringIO()
        export_path = self.tmp_dir / "demo_audit.json"
        with redirect_stdout(buf):
            code = cli.main(["demo", "--export", str(export_path)])
        self.assertEqual(code, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["wal_journal_mode"], "wal")
        self.assertEqual(out["guardrail_report"]["overall_status"], "HEALTHY")
        self.assertFalse(out["kill_switch_outcome"]["executed"])
        self.assertTrue(out["audit_receipt"]["all_invariants_passed"])
        self.assertGreater(out["cuped_estimate"]["variance_reduction_ratio"], 0.9)
        self.assertTrue(out["export_report"]["verified"])
        self.assertEqual(out["audit_receipt"]["allocated_slots"], 10000)

    def test_cli_degraded_trips_kill_switch_quarantines_dirty_frames_and_blocks_leakage(self) -> None:
        """CLI `degraded` exercises /32/42/43/54 end-to-end and rolls back to safe fallback."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["degraded"])
        self.assertEqual(code, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["guardrail_report"]["overall_status"], "CRITICAL_BREACH")
        self.assertGreaterEqual(out["guardrail_report"]["total_quarantined_frames"], 2)
        self.assertTrue(out["kill_switch_outcome"]["executed"])
        self.assertEqual(out["kill_switch_outcome"]["rollback_edition"], 2)
        self.assertEqual(out["cuped_estimate"]["leakage_audit"]["leaked_rows_blocked"], 2)
        self.assertEqual(out["cache_stats"]["eviction_count"], 1)
        self.assertTrue(out["audit_receipt"]["all_invariants_passed"])
        # Post-action routes must all land on editorial_digest_safe_v0
        for route in out["post_action_routes"]:
            self.assertEqual(route["strategy_name"], "editorial_digest_safe_v0")
            self.assertEqual(route["edition"], 2)

    def test_cli_stateful_allocate_guardrail_and_trip_commands(self) -> None:
        """CLI allocate -> evaluate-guardrail -> trip-kill-switch persists state across invocations."""
        db_file = self.tmp_dir / "stateful.db"
        fixture = Path(__file__).resolve().parents[1] / "sample_data" / "flash_push_degraded_spike.json"
        export_file = self.tmp_dir / "trip_audit.json"

        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            self.assertEqual(cli.main(["allocate", "--db", str(db_file), "--input", str(fixture)]), 0)
        alloc_out = json.loads(buf1.getvalue())
        self.assertEqual(alloc_out["record"]["edition"], 1)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            self.assertEqual(cli.main(["evaluate-guardrail", "--db", str(db_file), "--input", str(fixture)]), 0)
        guard_out = json.loads(buf2.getvalue())
        self.assertTrue(guard_out["should_trip_kill_switch"])

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            self.assertEqual(
                cli.main(
                    [
                        "trip-kill-switch",
                        "--db",
                        str(db_file),
                        "--input",
                        str(fixture),
                        "--export",
                        str(export_file),
                    ]
                ),
                0,
            )
        trip_out = json.loads(buf3.getvalue())
        self.assertTrue(trip_out["kill_switch_outcome"]["executed"])
        self.assertEqual(trip_out["kill_switch_outcome"]["rollback_edition"], 2)
        self.assertTrue(trip_out["export_report"]["verified"])

    def test_http_server_full_lifecycle_and_conflict_status_codes(self) -> None:
        """ThreadingHTTPServer on ephemeral port 0 handles M1..M7 routes and returns 409 on stale locks."""
        db_file = self.tmp_dir / "http_wal.db"
        server = create_server(host="127.0.0.1", port=0, db_path=db_file)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            st, health = _http_request(f"{base}/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["wal_journal_mode"], "wal")

            st, routes = _http_request(f"{base}/routes")
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(routes["routes"]), 10)

            # M1 logit apportionment via HTTP
            st, app_res = _http_request(
                f"{base}/api/buckets/apportion",
                method="POST",
                body={"total_slots": 997, "logits": {"a": 1100.0, "b": 1100.0, "c": 1100.0}},
            )
            self.assertEqual(st, 200)
            self.assertEqual(sum(app_res["allocation"]["allocated_slots"].values()), 997)

            # M2+M3 allocate edition 1
            alloc_body = {
                "channel_id": "flash_http",
                "expected_edition": 0,
                "total_slots": 10000,
                "proposals": [
                    {"campaign_id": "ctrl", "strategy_name": "safe_v0", "start_ts": 1000, "end_ts": 5000, "weight": 0.5},
                    {"campaign_id": "exp_hot", "strategy_name": "burst_v9", "start_ts": 1000, "end_ts": 5000, "weight": 0.5},
                ],
            }
            st, r1 = _http_request(f"{base}/api/channels/allocate", method="POST", body=alloc_body)
            self.assertEqual(st, 200)
            v1_hash = r1["record"]["config_hash"]

            # Stale expected_edition=0 must return HTTP 409 Conflict
            st, _ = _http_request(f"{base}/api/channels/allocate", method="POST", body=alloc_body)
            self.assertEqual(st, 409)

            # Route with valid v1 hash succeeds
            st, route_ok = _http_request(
                f"{base}/api/channels/route",
                method="POST",
                body={
                    "channel_id": "flash_http",
                    "reader_id": "rdr_http_1",
                    "at_ts": 2000,
                    "expected_config_hash": v1_hash,
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(route_ok["edition"], 1)

            # M6 kill switch execution via HTTP trips rollback to edition 2
            st, ks_out = _http_request(
                f"{base}/api/kill-switch/execute",
                method="POST",
                body={
                    "channel_id": "flash_http",
                    "window_start_ts": 1000,
                    "window_end_ts": 5000,
                    "frames": [
                        {
                            "campaign_id": "exp_hot",
                            "window_ts": 1500,
                            "delivered_count": 2000,
                            "dismiss_count": 600,
                            "unsubscribe_count": 70,
                            "report_count": 40,
                        }
                    ],
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(ks_out["kill_switch_outcome"]["executed"])
            self.assertEqual(ks_out["kill_switch_outcome"]["rollback_edition"], 2)

            # Stale v1_hash routing MUST now fail with HTTP 409
            st, _ = _http_request(
                f"{base}/api/channels/route",
                method="POST",
                body={
                    "channel_id": "flash_http",
                    "reader_id": "rdr_http_1",
                    "at_ts": 2000,
                    "expected_config_hash": v1_hash,
                },
            )
            self.assertEqual(st, 409)

            # M7 audit reconciliation via HTTP
            st, aud = _http_request(
                f"{base}/api/audit/reconcile",
                method="POST",
                body={"channel_id": "flash_http"},
            )
            self.assertEqual(st, 200)
            self.assertTrue(aud["all_invariants_passed"])

            # GET edition & history endpoints
            st, ed = _http_request(f"{base}/api/channels/flash_http/edition")
            self.assertEqual(st, 200)
            self.assertEqual(ed["edition_record"]["edition"], 2)

            st, hist = _http_request(f"{base}/api/channels/flash_http/history")
            self.assertEqual(st, 200)
            self.assertEqual(len(hist["editions"]), 2)
            self.assertEqual(len(hist["tickets"]), 1)
            self.assertEqual(len(hist["audits"]), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_http_mutex_overlap_returns_409_conflict(self) -> None:
        """HTTP allocate endpoint rejects overlapping fixed slot bands with HTTP 409."""
        db_file = self.tmp_dir / "http_conflict.db"
        server = create_server(host="127.0.0.1", port=0, db_path=db_file)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            st, err = _http_request(
                f"{base}/api/channels/allocate",
                method="POST",
                body={
                    "channel_id": "flash_overlap",
                    "expected_edition": 0,
                    "total_slots": 10000,
                    "proposals": [
                        {
                            "campaign_id": "c_a",
                            "strategy_name": "s1",
                            "start_ts": 100,
                            "end_ts": 500,
                            "fixed_slot_start": 0,
                            "fixed_slot_end": 6000,
                        },
                        {
                            "campaign_id": "c_b",
                            "strategy_name": "s2",
                            "start_ts": 200,
                            "end_ts": 600,
                            "fixed_slot_start": 5000,
                            "fixed_slot_end": 9000,
                        },
                    ],
                },
            )
            self.assertEqual(st, 409)
            self.assertIn("conflict", err["error"].lower())
        finally:
            server.shutdown()
            server.server_close()

    def test_http_cuped_endpoint_blocks_leaked_rows(self) -> None:
        """HTTP /api/cuped/estimate quarantines leaked rows and returns clean variance-reduced lift."""
        db_file = self.tmp_dir / "http_cuped.db"
        server = create_server(host="127.0.0.1", port=0, db_path=db_file)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            fixture = json.loads(
                (Path(__file__).resolve().parents[1] / "sample_data" / "flash_push_degraded_spike.json").read_text(
                    encoding="utf-8"
                )
            )
            st, cuped = _http_request(
                f"{base}/api/cuped/estimate",
                method="POST",
                body={
                    "channel_id": fixture["channel_id"],
                    "experiment_start_ts": fixture["experiment_start_ts"],
                    "observations": fixture["cuped_observations"],
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(cuped["leakage_audit"]["leaked_rows_blocked"], 2)
            self.assertEqual(cuped["status"], "COMPLETED_WITH_LEAKAGE_QUARANTINED")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
