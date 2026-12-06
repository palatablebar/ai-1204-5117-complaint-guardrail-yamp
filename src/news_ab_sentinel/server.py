"""Pure stdlib ThreadingHTTPServer exposing news flash push mutex and guardrail APIs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from news_ab_sentinel.campaign_version_ctl import StaleEditionConflictError
from news_ab_sentinel.cli import build_runtime, load_policy
from news_ab_sentinel.complaint_rate_guard import ComplaintStreamFrame
from news_ab_sentinel.cuped_lift_estimator import CovariateLeakageError, ReaderMetricObservation
from news_ab_sentinel.mutex_slot_allocator import (
    CampaignSlotProposal,
    MutexConflictError,
    StaleRoutingCacheError,
)


ROUTE_CATALOG = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL journal check"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP diagnostic endpoints"},
    {"method": "GET", "path": "/api/channels/{channel_id}/edition", "summary": "Inspect active WAL edition and cache"},
    {"method": "GET", "path": "/api/channels/{channel_id}/history", "summary": "Inspect edition history, tickets, and audits"},
    {"method": "POST", "path": "/api/buckets/apportion", "summary": "M1 largest-remainder or logit quota apportionment"},
    {"method": "POST", "path": "/api/channels/allocate", "summary": "M2+M3 zero-overlap allocation with WAL CAS commit"},
    {"method": "POST", "path": "/api/channels/route", "summary": "M2 edition/hash-checked deterministic reader routing"},
    {"method": "POST", "path": "/api/guardrails/evaluate", "summary": "M4 negative complaint rate guardrail evaluation"},
    {"method": "POST", "path": "/api/cuped/estimate", "summary": "M5 strict pre-period CUPED lift estimation"},
    {"method": "POST", "path": "/api/kill-switch/execute", "summary": "M6 evaluate guardrail and trip rollback kill switch"},
    {"method": "POST", "path": "/api/audit/reconcile", "summary": "M7 zero-overlap & conservation audit reconciliation"},
]


class SentinelApplication:
    """Thread-safe container wiring M1..M7 services for HTTP request dispatch."""

    def __init__(self, db_path: str | Path, policy_path: str | Path | None = None) -> None:
        self.policy = load_policy(policy_path)
        self.runtime = build_runtime(db_path, self.policy)

    def handle_get(self, path: str) -> tuple[int, dict[str, Any]]:
        if path == "/healthz":
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "news_ab_sentinel",
                "wal_journal_mode": self.runtime["wal_store"].journal_mode(),
                "policy_id": self.policy.get("policy_id", "default"),
            }
        if path == "/routes":
            return HTTPStatus.OK, {"routes": ROUTE_CATALOG}

        parts = [seg for seg in path.strip("/").split("/") if seg]
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "channels":
            channel_id = parts[2]
            action = parts[3]
            if action == "edition":
                rec = self.runtime["version_ctl"].get_current_edition(channel_id)
                if rec is None:
                    return HTTPStatus.NOT_FOUND, {"error": f"channel '{channel_id}' not found"}
                return HTTPStatus.OK, {
                    "edition_record": rec.to_dict(),
                    "cache_stats": self.runtime["allocator"].get_cache_stats(channel_id),
                }
            if action == "history":
                history = [r.to_dict() for r in self.runtime["version_ctl"].get_edition_history(channel_id)]
                tickets = [t.to_dict() for t in self.runtime["kill_switch"].list_tickets(channel_id)]
                audits = self.runtime["audit"].list_persisted_audits(channel_id)
                return HTTPStatus.OK, {
                    "channel_id": channel_id,
                    "editions": history,
                    "tickets": tickets,
                    "audits": audits,
                }
        return HTTPStatus.NOT_FOUND, {"error": f"unknown GET route: {path}"}

    def handle_post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if path == "/api/buckets/apportion":
            total_slots = int(body.get("total_slots", 10000))
            if "logits" in body:
                logit_res = self.runtime["bucket"].convert_logits_to_weights(body["logits"])
                alloc = self.runtime["bucket"].apportion_from_mapping(logit_res.probabilities, total_slots=total_slots)
                return HTTPStatus.OK, {
                    "logit_weights": logit_res.to_dict(),
                    "allocation": alloc.to_dict(),
                }
            weights = body.get("weights", {})
            alloc = self.runtime["bucket"].apportion_from_mapping(weights, total_slots=total_slots)
            return HTTPStatus.OK, {"allocation": alloc.to_dict()}

        if path == "/api/channels/allocate":
            channel_id = str(body["channel_id"])
            expected_edition = int(body.get("expected_edition", 0))
            total_slots = int(body.get("total_slots", 10000))
            proposals = [
                CampaignSlotProposal(
                    campaign_id=str(p["campaign_id"]),
                    strategy_name=str(p["strategy_name"]),
                    start_ts=int(p["start_ts"]),
                    end_ts=int(p["end_ts"]),
                    weight=float(p.get("weight", 0.0)),
                    fixed_slot_start=(
                        None if p.get("fixed_slot_start") is None else int(p["fixed_slot_start"])
                    ),
                    fixed_slot_end=(
                        None if p.get("fixed_slot_end") is None else int(p["fixed_slot_end"])
                    ),
                    is_holdback=bool(p.get("is_holdback", False)),
                )
                for p in body.get("proposals", [])
            ]
            receipt = self.runtime["version_ctl"].commit_allocation(
                channel_id=channel_id,
                proposals=proposals,
                expected_edition=expected_edition,
                total_slots=total_slots,
                reason=str(body.get("reason", "http_allocate")),
            )
            return HTTPStatus.OK, receipt.to_dict()

        if path == "/api/channels/route":
            channel_id = str(body["channel_id"])
            reader_id = str(body["reader_id"])
            at_ts = int(body["at_ts"])
            if self.runtime["allocator"].get_cached_snapshot(channel_id) is None:
                self.runtime["version_ctl"].reload_cache_from_wal(channel_id)
            decision = self.runtime["allocator"].route_reader_in_channel(
                channel_id=channel_id,
                reader_id=reader_id,
                at_ts=at_ts,
                expected_edition=(
                    None if body.get("expected_edition") is None else int(body["expected_edition"])
                ),
                expected_config_hash=body.get("expected_config_hash"),
            )
            return HTTPStatus.OK, decision

        if path == "/api/guardrails/evaluate":
            channel_id = str(body["channel_id"])
            frames = [ComplaintStreamFrame.from_dict(item) for item in body.get("frames", [])]
            current = self.runtime["version_ctl"].get_current_edition(channel_id)
            edition = current.edition if current else int(body.get("edition", 1))
            config_hash = current.config_hash if current else str(body.get("config_hash", "0" * 64))
            report = self.runtime["guard"].evaluate_channel_stream(
                channel_id=channel_id,
                edition=edition,
                config_hash=config_hash,
                frames=frames,
                baseline_campaign_id=body.get("baseline_campaign_id"),
            )
            return HTTPStatus.OK, report.to_dict()

        if path == "/api/cuped/estimate":
            channel_id = str(body["channel_id"])
            current = self.runtime["version_ctl"].get_current_edition(channel_id)
            edition = current.edition if current else int(body.get("edition", 1))
            config_hash = current.config_hash if current else str(body.get("config_hash", "0" * 64))
            observations = [
                ReaderMetricObservation.from_dict(row) for row in body.get("observations", [])
            ]
            result = self.runtime["cuped"].estimate_lift(
                channel_id=channel_id,
                edition=edition,
                config_hash=config_hash,
                experiment_start_ts=int(body["experiment_start_ts"]),
                observations=observations,
            )
            return HTTPStatus.OK, result.to_dict()

        if path == "/api/kill-switch/execute":
            channel_id = str(body["channel_id"])
            frames = [ComplaintStreamFrame.from_dict(item) for item in body.get("frames", [])]
            current = self.runtime["version_ctl"].get_current_edition(channel_id)
            if current is None:
                return HTTPStatus.NOT_FOUND, {"error": f"channel '{channel_id}' has no active edition"}
            report = self.runtime["guard"].evaluate_for_edition(
                edition_record=current,
                frames=frames,
                baseline_campaign_id=body.get("baseline_campaign_id"),
            )
            outcome = self.runtime["kill_switch"].execute_for_report(
                guardrail_report=report,
                window_start_ts=int(body["window_start_ts"]),
                window_end_ts=int(body["window_end_ts"]),
                force=bool(body.get("force", False)),
            )
            return HTTPStatus.OK, {
                "guardrail_report": report.to_dict(),
                "kill_switch_outcome": outcome.to_dict(),
            }

        if path == "/api/audit/reconcile":
            channel_id = str(body["channel_id"])
            current = self.runtime["version_ctl"].get_current_edition(channel_id)
            if current is None:
                return HTTPStatus.NOT_FOUND, {"error": f"channel '{channel_id}' has no committed edition"}
            history = self.runtime["version_ctl"].get_edition_history(channel_id)
            tickets = self.runtime["kill_switch"].list_tickets(channel_id=channel_id)
            receipt = self.runtime["audit"].reconcile_channel(
                edition_record=current,
                edition_history=history,
                tickets=tickets,
                persist=True,
            )
            return HTTPStatus.OK, receipt.to_dict()

        return HTTPStatus.NOT_FOUND, {"error": f"unknown POST route: {path}"}


def _make_handler(app: SentinelApplication) -> type[BaseHTTPRequestHandler]:
    class SentinelRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            try:
                status, payload = app.handle_get(parsed.path)
            except Exception as exc:  # pragma: no cover - defensive fallback
                status, payload = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
            self._send_json(int(status), payload)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(content_len) if content_len > 0 else b"{}"
                data = json.loads(raw_body.decode("utf-8"))
                if not isinstance(data, dict):
                    self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "JSON body must be an object"})
                    return
                status, payload = app.handle_post(parsed.path, data)
            except (StaleEditionConflictError, MutexConflictError, StaleRoutingCacheError) as exc:
                status, payload = HTTPStatus.CONFLICT, {"error": str(exc)}
            except (CovariateLeakageError, ValueError, KeyError, json.JSONDecodeError) as exc:
                status, payload = HTTPStatus.BAD_REQUEST, {"error": str(exc)}
            except Exception as exc:  # pragma: no cover - defensive fallback
                status, payload = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
            self._send_json(int(status), payload)

    return SentinelRequestHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path = "/tmp/news_ab_sentinel.db",
    policy_path: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer bound to host:port (port=0 picks an ephemeral port)."""
    app = SentinelApplication(db_path=db_path, policy_path=policy_path)
    return ThreadingHTTPServer((host, port), _make_handler(app))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run news_ab_sentinel HTTP server")
    parser.add_argument("--host", default=os.environ.get("NEWS_AB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("NEWS_AB_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("NEWS_AB_DB_PATH", "/tmp/news_ab_sentinel.db"))
    parser.add_argument("--policy", default=os.environ.get("NEWS_AB_POLICY_PATH"))
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port, db_path=args.db, policy_path=args.policy)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
