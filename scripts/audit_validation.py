#!/usr/bin/env python3
"""Bounded deterministic regression suite for the November 2026 reliability audit.

This runner does not start Docker, a game, an external graph service, or a model.
Native compilation and .NET tests run as separate CI jobs.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
PYTHON_SCRIPTS = (
    "ai_memory_checkpoint_test.py",
    "attention_lease_expiry_test.py",
    "automatic_notification_test.py",
    "base_selector_feedback_test.py",
    "bookkeeping_continuation_test.py",
    "campaign_journal_test.py",
    "capability_gap_context_test.py",
    "capability_gap_latch_test.py",
    "capability_incident_contract_test.py",
    "capability_manifest_test.py",
    "checkpoint_fallback_contract_test.py",
    "checkpoint_peer_consistency_test.py",
    "checkpoint_slot_atomicity_test.py",
    "checkpoint_transition_test.py",
    "choice_transport_error_test.py",
    "citizen_context_delivery_test.py",
    "contact_loss_epistemic_test.py",
    "continuation_retention_test.py",
    "control_http_test.py",
    "control_plane_test.py",
    "counterfactual_choice_contract_test.py",
    "decision_frame_test.py",
    "decision_recovery_test.py",
    "development_receipt_test.py",
    "disband_opaque_contract_test.py",
    "failed_choice_budget_test.py",
    "fair_play_world_test.py",
    "former_automation_attention_test.py",
    "generation_settings_test.py",
    "graphiti_projection_test.py",
    "graphiti_recovery_boundary_test.py",
    "graphiti_worker_contract_test.py",
    "harness_audit_regression_test.py",
    "harness_continuation_contract_test.py",
    "harness_maintenance_gate_test.py",
    "harness_manager_contract_test.py",
    "hermes_adapter_test.py",
    "human_hosted_lan_contract_test.py",
    "incident_recovery_test.py",
    "intent_managed_guard_test.py",
    "journal_ancestry_contract_test.py",
    "journal_idempotency_index_test.py",
    "journal_internal_crash_test.py",
    "knowledge_reference_guard_test.py",
    "managed_action_path_contract_test.py",
    "managed_mcp_contract_test.py",
    "managed_runtime_readiness_test.py",
    "managed_tool_surface_test.py",
    "match_briefing_contract_test.py",
    "mcp_action_boundary_regression_test.py",
    "mcp_argument_validation_test.py",
    "mcp_command_schema_test.py",
    "memory_contract_test.py",
    "memory_guard_discovery_test.py",
    "memory_repair_context_test.py",
    "memory_scope_feedback_test.py",
    "memory_status_feedback_test.py",
    "milestone_contract_test.py",
    "movement_preview_scope_test.py",
    "movement_receipt_delivery_test.py",
    "multiplayer_wait_receipt_test.py",
    "native_action_binding_test.py",
    "native_live_guard_contract_test.py",
    "native_observation_contract_test.py",
    "native_popup_prefix_contract_test.py",
    "native_transport_outcome_test.py",
    "opaque_choice_execution_test.py",
    "operations_contract_test.py",
    "persistent_order_attention_test.py",
    "post_action_decision_test.py",
    "production_context_delivery_test.py",
    "production_flow_context_test.py",
    "production_queue_context_test.py",
    "production_support_surplus_test.py",
    "provider_content_liveness_test.py",
    "provider_drain_window_test.py",
    "provider_request_state_test.py",
    "provider_schema_budget_test.py",
    "publication_visibility_test.py",
    "retired_backup_test.py",
    "rollback_world_contract_test.py",
    "runtime_collection_retry_contract_test.py",
    "runtime_context_fetch_failure_test.py",
    "runtime_context_slow_response_test.py",
    "runtime_deferral_contract_test.py",
    "runtime_invalid_location_recollection_test.py",
    "semantic_choice_binding_test.py",
    "semantic_consumer_contract_test.py",
    "semantic_progress_contract_test.py",
    "semantic_ref_matrix_test.py",
    "settlement_facade_test.py",
    "sovereign_hardening_contract_test.py",
    "sovereign_lease_lifecycle_test.py",
    "spatial_scope_contract_test.py",
    "specialist_provider_meter_test.py",
    "stale_opaque_rebase_test.py",
    "stale_revision_recovery_test.py",
    "strict_prompt_contract_test.py",
    "terminal_receipt_retention_test.py",
    "turn_episode_fence_test.py",
    "wait_interaction_contract_test.py",
    "worker_contract_test.py",
    "worker_lifecycle_serialization_test.py",
    "world_model_contract_test.py",
)
NODE_SCRIPTS = ("pwa_install_test.mjs", "incident_actions_test.mjs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "runtime" / "audit-validation")
    parser.add_argument("--only", action="append", help="Run an exact listed script name; repeatable.")
    parser.add_argument("--timeout", type=float, default=90)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Python assertions must be enabled")
    if not 1 <= args.timeout <= 300:
        parser.error("--timeout must be between 1 and 300 seconds")
    known = set(PYTHON_SCRIPTS) | set(NODE_SCRIPTS)
    if args.only and set(args.only) - known:
        parser.error("Unknown scripts: " + ", ".join(sorted(set(args.only) - known)))
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in os.environ.items() if not key.startswith("SMACX_")}
    env["PYTHONPATH"] = os.pathsep.join(str(ROOT / path) for path in ("src", "harness", "scripts"))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    results = []
    selected = args.only or [*PYTHON_SCRIPTS, *NODE_SCRIPTS]
    for name in selected:
        command = [sys.executable if name.endswith(".py") else "node", str(ROOT / "scripts" / name)]
        started = time.monotonic()
        timed_out = False
        log = output / (name + ".log")
        with log.open("w", encoding="utf-8") as stream:
            try:
                with subprocess.Popen(command, cwd=ROOT, env=env, stdout=stream,
                                      stderr=subprocess.STDOUT, start_new_session=os.name == "posix") as child:
                    try:
                        returncode = child.wait(timeout=args.timeout)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        if os.name == "posix":
                            os.killpg(child.pid, signal.SIGKILL)
                        else:
                            child.kill()
                        child.wait()
                        returncode = 124
            except OSError as exc:
                stream.write(str(exc) + "\n")
                returncode = 127
        row = {"script": name, "returncode": returncode, "timed_out": timed_out,
               "seconds": round(time.monotonic() - started, 3), "log": log.name}
        results.append(row)
        print(json.dumps(row), flush=True)
        if returncode:
            print(f"--- {name}: last 120 log lines ---", flush=True)
            print("\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]), flush=True)
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
                              text=True, capture_output=True, check=False).stdout.strip()
    summary = {"source_commit": revision, "passed": sum(row["returncode"] == 0 for row in results),
               "failed": sum(row["returncode"] != 0 for row in results), "results": results}
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return int(bool(summary["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
