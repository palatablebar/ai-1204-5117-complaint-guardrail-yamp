"""Command-line interface for news flash push mutex routing and complaint kill switch."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from news_ab_sentinel.campaign_version_ctl import CampaignVersionControlService
from news_ab_sentinel.complaint_rate_guard import (
    ComplaintRateGuardService,
    ComplaintStreamFrame,
    GuardrailThresholds,
)
from news_ab_sentinel.core import PushWalStore
from news_ab_sentinel.cuped_lift_estimator import (
    CupedLiftEstimatorService,
    CupedPolicyConfig,
    ReaderMetricObservation,
)
from news_ab_sentinel.kill_switch_executor import (
    KillSwitchExecutorService,
    KillSwitchPolicy,
)
from news_ab_sentinel.mutex_slot_allocator import (
    CampaignSlotProposal,
    MutexSlotAllocatorService,
)
from news_ab_sentinel.push_ab_audit_store import PushAbAuditStoreService
from news_ab_sentinel.reader_bucket_assign import ReaderBucketAssignService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_policy(policy_path: str | Path | None = None) -> dict[str, Any]:
    path = Path(policy_path) if policy_path else _project_root() / "configs" / "push_mutex_policy.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def build_runtime(db_path: str | Path, policy: dict[str, Any]) -> dict[str, Any]:
    defaults = policy.get("channel_defaults", {})
    total_slots = int(defaults.get("total_slots", 10000))
    hash_salt = str(defaults.get("hash_salt", "news-flash-layer-salt-2026"))
    fallback_strategy = str(defaults.get("default_fallback_strategy", "editorial_digest_safe_v0"))

    wal_store = PushWalStore(db_path)
    bucket_svc = ReaderBucketAssignService(default_total_slots=total_slots, default_salt=hash_salt)
    allocator_svc = MutexSlotAllocatorService(
        bucket_service=bucket_svc,
        default_total_slots=total_slots,
        default_salt=hash_salt,
        default_fallback_strategy=fallback_strategy,
    )
    version_svc = CampaignVersionControlService(wal_store=wal_store, slot_allocator=allocator_svc)
    guard_svc = ComplaintRateGuardService(thresholds=GuardrailThresholds.from_policy(policy))
    cuped_svc = CupedLiftEstimatorService(config=CupedPolicyConfig.from_policy(policy))
    kill_svc = KillSwitchExecutorService(
        wal_store=wal_store,
        version_ctl=version_svc,
        guard_service=guard_svc,
        slot_allocator=allocator_svc,
        policy=KillSwitchPolicy.from_policy(policy),
    )
    audit_svc = PushAbAuditStoreService(wal_store=wal_store)
    return {
        "wal_store": wal_store,
        "bucket": bucket_svc,
        "allocator": allocator_svc,
        "version_ctl": version_svc,
        "guard": guard_svc,
        "cuped": cuped_svc,
        "kill_switch": kill_svc,
        "audit": audit_svc,
    }


def _parse_proposals(raw_items: list[dict[str, Any]]) -> list[CampaignSlotProposal]:
    return [
        CampaignSlotProposal(
            campaign_id=str(item["campaign_id"]),
            strategy_name=str(item["strategy_name"]),
            start_ts=int(item["start_ts"]),
            end_ts=int(item["end_ts"]),
            weight=float(item.get("weight", 0.0)),
            fixed_slot_start=(
                None if item.get("fixed_slot_start") is None else int(item["fixed_slot_start"])
            ),
            fixed_slot_end=(
                None if item.get("fixed_slot_end") is None else int(item["fixed_slot_end"])
            ),
            is_holdback=bool(item.get("is_holdback", False)),
        )
        for item in raw_items
    ]


def run_scenario_pipeline(
    scenario_path: Path,
    policy: dict[str, Any],
    db_path: str | Path | None = None,
    export_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute full M1->M7 pipeline on a scenario JSON fixture."""
    payload = json.loads(scenario_path.read_text(encoding="utf-8"))
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="news_ab_cli_")
        effective_db = Path(temp_dir.name) / "sentinel_wal.db"
    else:
        effective_db = Path(db_path)

    try:
        rt = build_runtime(effective_db, policy)
        channel_id = str(payload["channel_id"])
        total_slots = int(payload.get("total_slots", 10000))
        window_start = int(payload["window_start_ts"])
        window_end = int(payload["window_end_ts"])
        exp_start = int(payload.get("experiment_start_ts", window_start))
        proposals = _parse_proposals(payload["proposals"])

        logit_summary = None
        if payload.get("priority_logits"):
            logit_summary = rt["bucket"].convert_logits_to_weights(payload["priority_logits"]).to_dict()

        commit_receipt = rt["version_ctl"].commit_allocation(
            channel_id=channel_id,
            proposals=proposals,
            expected_edition=0,
            total_slots=total_slots,
            reason=f"scenario:{payload.get('scenario_name', 'unnamed')}",
        )

        sample_readers = [str(r) for r in payload.get("sample_readers", ["reader_001", "reader_002"])]
        pre_routes = [
            rt["allocator"].route_reader_in_channel(
                channel_id=channel_id,
                reader_id=rid,
                at_ts=window_start + 60,
                expected_edition=commit_receipt.record.edition,
                expected_config_hash=commit_receipt.record.config_hash,
            )
            for rid in sample_readers
        ]

        frames = [ComplaintStreamFrame.from_dict(f) for f in payload.get("complaint_frames", [])]
        baseline_cid = payload.get("baseline_campaign_id")
        guard_report, rollback_outcome = rt["kill_switch"].monitor_and_protect(
            channel_id=channel_id,
            frames=frames,
            window_start_ts=window_start,
            window_end_ts=window_end,
            baseline_campaign_id=baseline_cid,
            now_ts=window_start + 600,
        )

        observations = [
            ReaderMetricObservation.from_dict(row) for row in payload.get("cuped_observations", [])
        ]
        cuped_result = rt["cuped"].estimate_lift(
            channel_id=channel_id,
            edition=commit_receipt.record.edition,
            config_hash=commit_receipt.record.config_hash,
            experiment_start_ts=exp_start,
            observations=observations,
        )

        latest_edition = rt["version_ctl"].get_current_edition(channel_id)
        history = rt["version_ctl"].get_edition_history(channel_id)
        tickets = rt["kill_switch"].list_tickets(channel_id=channel_id)

        post_routes = [
            rt["allocator"].route_reader_in_channel(
                channel_id=channel_id,
                reader_id=rid,
                at_ts=window_start + 900,
                expected_edition=latest_edition.edition,
                expected_config_hash=latest_edition.config_hash,
            )
            for rid in sample_readers
        ]

        audit_receipt = rt["audit"].reconcile_channel(
            edition_record=latest_edition,
            edition_history=history,
            tickets=tickets,
            guardrail_report=guard_report,
            cuped_result=cuped_result,
            persist=True,
        )
        export_report = None
        if export_path is not None:
            export_report = rt["audit"].export_receipt_atomic(audit_receipt, export_path).to_dict()

        return {
            "scenario": payload.get("scenario_name", scenario_path.stem),
            "channel_id": channel_id,
            "wal_journal_mode": rt["wal_store"].journal_mode(),
            "logit_weights": logit_summary,
            "initial_commit": commit_receipt.to_dict(),
            "pre_guardrail_routes": pre_routes,
            "guardrail_report": guard_report.to_dict(),
            "kill_switch_outcome": rollback_outcome.to_dict(),
            "cuped_estimate": cuped_result.to_dict(),
            "post_action_routes": post_routes,
            "cache_stats": rt["allocator"].get_cache_stats(channel_id),
            "audit_receipt": audit_receipt.to_dict(),
            "export_report": export_report,
        }
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def _cmd_allocate(args: argparse.Namespace, policy: dict[str, Any]) -> dict[str, Any]:
    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    channel_id = args.channel or str(raw["channel_id"])
    proposals = _parse_proposals(raw["proposals"])
    rt = build_runtime(args.db, policy)
    expected = args.expected_edition
    if expected is None:
        current = rt["version_ctl"].get_current_edition(channel_id)
        expected = current.edition if current else 0
    receipt = rt["version_ctl"].commit_allocation(
        channel_id=channel_id,
        proposals=proposals,
        expected_edition=expected,
        total_slots=int(raw.get("total_slots", 10000)),
        reason=args.reason,
    )
    return receipt.to_dict()


def _cmd_evaluate_guardrail(args: argparse.Namespace, policy: dict[str, Any]) -> dict[str, Any]:
    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    channel_id = args.channel or str(raw["channel_id"])
    frames = [ComplaintStreamFrame.from_dict(item) for item in raw.get("complaint_frames", [])]
    rt = build_runtime(args.db, policy)
    current = rt["version_ctl"].get_current_edition(channel_id)
    edition = current.edition if current else int(raw.get("edition", 1))
    config_hash = current.config_hash if current else str(raw.get("config_hash", "0" * 64))
    report = rt["guard"].evaluate_channel_stream(
        channel_id=channel_id,
        edition=edition,
        config_hash=config_hash,
        frames=frames,
        baseline_campaign_id=raw.get("baseline_campaign_id"),
    )
    return report.to_dict()


def _cmd_trip_kill_switch(args: argparse.Namespace, policy: dict[str, Any]) -> dict[str, Any]:
    raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
    channel_id = args.channel or str(raw["channel_id"])
    frames = [ComplaintStreamFrame.from_dict(item) for item in raw.get("complaint_frames", [])]
    rt = build_runtime(args.db, policy)
    current = rt["version_ctl"].get_current_edition(channel_id)
    if current is None:
        raise SystemExit(f"Channel '{channel_id}' has no active edition in {args.db}")
    report = rt["guard"].evaluate_for_edition(
        edition_record=current,
        frames=frames,
        baseline_campaign_id=raw.get("baseline_campaign_id"),
    )
    outcome = rt["kill_switch"].execute_for_report(
        guardrail_report=report,
        window_start_ts=int(raw["window_start_ts"]),
        window_end_ts=int(raw["window_end_ts"]),
        force=bool(args.force),
    )
    latest = rt["version_ctl"].get_current_edition(channel_id)
    history = rt["version_ctl"].get_edition_history(channel_id)
    tickets = rt["kill_switch"].list_tickets(channel_id=channel_id)
    audit = rt["audit"].reconcile_channel(
        edition_record=latest,
        edition_history=history,
        tickets=tickets,
        guardrail_report=report,
        persist=True,
    )
    export_res = None
    if args.export:
        export_res = rt["audit"].export_receipt_atomic(audit, args.export).to_dict()
    return {
        "guardrail_report": report.to_dict(),
        "kill_switch_outcome": outcome.to_dict(),
        "audit_receipt": audit.to_dict(),
        "export_report": export_res,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="news-ab-sentinel",
        description="News flash push mutex experiment routing and negative complaint circuit breaker",
    )
    parser.add_argument("--policy", default=None, help="Path to push_mutex_policy.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end normal flash push experiment demo")
    p_demo.add_argument("--db", default=None, help="Optional SQLite WAL path")
    p_demo.add_argument("--export", default=None, help="Optional atomic JSON export path")

    p_deg = sub.add_parser("degraded", help="Run degraded complaint spike + leakage scenario")
    p_deg.add_argument("--db", default=None, help="Optional SQLite WAL path")
    p_deg.add_argument("--export", default=None, help="Optional atomic JSON export path")

    p_alloc = sub.add_parser("allocate", help="Allocate zero-overlap mutex slots and commit WAL edition")
    p_alloc.add_argument("--db", required=True, help="SQLite WAL database path")
    p_alloc.add_argument("--input", required=True, help="JSON file with channel proposals")
    p_alloc.add_argument("--channel", default=None, help="Override channel_id")
    p_alloc.add_argument("--expected-edition", type=int, default=None, help="Optimistic lock edition")
    p_alloc.add_argument("--reason", default="cli_allocate", help="Commit reason")

    p_guard = sub.add_parser("evaluate-guardrail", help="Evaluate negative complaint telemetry stream")
    p_guard.add_argument("--db", required=True, help="SQLite WAL database path")
    p_guard.add_argument("--input", required=True, help="JSON file with complaint_frames")
    p_guard.add_argument("--channel", default=None, help="Override channel_id")

    p_ks = sub.add_parser("trip-kill-switch", help="Evaluate guardrail and trip kill switch rollback")
    p_ks.add_argument("--db", required=True, help="SQLite WAL database path")
    p_ks.add_argument("--input", required=True, help="JSON file with complaint_frames & window")
    p_ks.add_argument("--channel", default=None, help="Override channel_id")
    p_ks.add_argument("--force", action="store_true", help="Force rollback regardless of thresholds")
    p_ks.add_argument("--export", default=None, help="Optional atomic JSON audit export path")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    policy = load_policy(args.policy)
    root = _project_root()

    if args.command == "demo":
        result = run_scenario_pipeline(
            scenario_path=root / "sample_data" / "flash_push_normal_window.json",
            policy=policy,
            db_path=args.db,
            export_path=args.export,
        )
    elif args.command == "degraded":
        result = run_scenario_pipeline(
            scenario_path=root / "sample_data" / "flash_push_degraded_spike.json",
            policy=policy,
            db_path=args.db,
            export_path=args.export,
        )
    elif args.command == "allocate":
        result = _cmd_allocate(args, policy)
    elif args.command == "evaluate-guardrail":
        result = _cmd_evaluate_guardrail(args, policy)
    elif args.command == "trip-kill-switch":
        result = _cmd_trip_kill_switch(args, policy)
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
