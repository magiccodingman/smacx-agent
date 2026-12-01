#!/usr/bin/env python3
"""Exercise the real MCP executor against adversarial native response timing.

Native array predicates are compiled separately by native_action_binding_test.
These controlled adapters verify transport, one-retry, receipts and persistence;
they do not claim that a mocked disband response proves native deletion.
"""
from contextlib import ExitStack
from pathlib import Path
import tempfile
from unittest.mock import patch

import smacx_mcp as m
from smacx_controller import BridgeUnavailable
from smacx_native_outcome import NativeOutcomeFence


def reset():
    for name in ("DECISION_CACHE", "ACTION_PROGRESS", "RUNTIME_CIRCUITS",
                 "FAILED_CHOICE_ATTEMPTS", "TURN_HANDOFF_STATE", "RUNTIME_EPISODE_TURNS"):
        getattr(m, name).clear()


def decision(session="session", command="skip_unit"):
    identity = {"match_id": "audit-boundary", "session_id": session, "revision": "r1"}
    choice = {"command": command, "unit_id": 15}
    did, choices = m._cache_decision_choices(
        identity, [choice], choice_kind="unit_actions", choice_arguments={"unit_id": 15},
        native_binding_id="binding-original", turn=10, year=2110, phase="turn",
        semantic_context={"reverse_units": {15: "own-unit-100"}})
    return identity, did, choices[0]["choice_id"]


with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
    stack.enter_context(patch.object(m, "MANAGED_ATTACHED", False))
    stack.enter_context(patch.object(m, "_match_briefing_gate", lambda *_: None))
    stack.enter_context(patch.object(m, "_pending_capability_gap", lambda: None))
    stack.enter_context(patch.object(m, "_turn_reconciliation_gate", lambda *_: None))
    stack.enter_context(patch.object(m, "NATIVE_OUTCOME_FENCE", NativeOutcomeFence(Path(directory))))
    events = []
    def journal(_match, _session, event, **kwargs):
        events.append(event)
        return {"ok": True}
    stack.enter_context(patch.object(m, "controller_record_campaign_action", journal))
    original_call = m._call

    # The initial enumeration join also rejects same-revision row substitution.
    context = {"native_unit_handles": {15: 100, 20: 300, 25: 400},
               "native_base_handles": {4: 500, 5: 600}}
    catalog = {"choice_binding_id": "binding-original", "choice_binding_turn": 10,
               "choice_entity_bindings": {"units": {"15": 100, "20": 300, "25": 400},
                                          "bases": {"4": 500, "5": 600}},
               "choices": [{"command": "board_transport", "unit_id": 15,
                            "target_unit_id": 20, "transport_unit_id": 25,
                            "base_id": 4, "destination_base_id": 5}]}
    assert m._catalog_binding_error(catalog, context, {"unit_id": 15}, 10) is None
    for family, row in (("units", "15"), ("units", "20"), ("units", "25"),
                        ("bases", "4"), ("bases", "5")):
        changed = {**catalog, "choice_entity_bindings": {
            key: dict(value) for key, value in catalog["choice_entity_bindings"].items()}}
        changed["choice_entity_bindings"][family][row] += 999
        assert m._catalog_binding_error(changed, context, {"unit_id": 15}, 10)["error"]["code"] \
            == "choice_frame_revision_changed"

    # The adapter enforces the native binding, while production MCP owns the
    # selected token, retry budget, selected turn and resulting public receipt.
    for mode in ("unchanged_revision_actor_swap", "actor_swap_during_rebase",
                 "turn_before_rebase", "turn_at_second_dispatch", "still_stale", "valid_rebase"):
        reset(); events.clear()
        identity, did, cid = decision(mode)
        calls = []; command_calls = []; effects = []
        state = {"turn": 10, "handle_at_15": 100}
        m.TURN_HANDOFF_STATE[(identity["match_id"], identity["session_id"])] = {
            "observed_turn": 10, "handed_off_through": 9}

        def bridge(operation, **arguments):
            calls.append((operation, dict(arguments)))
            if operation == "semantic_command":
                command_calls.append(dict(arguments))
                attempt = len(command_calls)
                assert arguments["choice_binding_id"] == "binding-original"
                if mode == "unchanged_revision_actor_swap":
                    state["handle_at_15"] = 200
                if mode == "turn_at_second_dispatch" and attempt == 2:
                    state["turn"] = 11
                if state["turn"] != 10:
                    return {"ok": False, "error": {"code": "choice_turn_changed"}}
                if state["handle_at_15"] != 100:
                    return {"ok": False, "error": {"code": "choice_entity_changed"}}
                if attempt == 1 or mode == "still_stale":
                    if mode == "actor_swap_during_rebase":
                        state["handle_at_15"] = 200
                    if mode == "turn_before_rebase":
                        state["turn"] = 11
                    return {"ok": False, "error": {"code": "stale_state"}}
                effects.append("own-unit-100")
                return {"ok": True, "command": "skip_unit", "completed": True}
            if operation == "semantic_choices":
                return {"ok": True, **identity, "revision": "r2",
                        "choice_binding_id": "new-catalog-token-must-not-replace-original",
                        "choices": [{"command": "skip_unit", "unit_id": 15}]}
            if operation == "semantic_snapshot":
                return {"ok": True, "snapshot": {**identity, "revision": "r2",
                        "turn": state["turn"], "year": 2100 + state["turn"]}}
            raise AssertionError(operation)

        with patch.object(m, "_call", bridge):
            result = m.smac_execute_choice(did, cid)
        assert len(command_calls) <= 2, (mode, result, command_calls)
        if mode == "valid_rebase":
            assert result["ok"] and result["guard_revalidated"] and effects == ["own-unit-100"], result
            assert result["executed_choice"]["own_unit_ref"] == "own-unit-100"
        else:
            assert not effects and result.get("native_action_executed") is False, (mode, result)
        if mode in {"unchanged_revision_actor_swap", "turn_before_rebase"}:
            assert len(command_calls) == 1, (mode, command_calls)
        if mode in {"turn_before_rebase", "turn_at_second_dispatch"}:
            assert result.get("turn_handoff_required"), (mode, result)
        if mode == "still_stale":
            assert len(command_calls) == 2 and result["error"]["code"] == "decision_conflict"

    # Use the real _call transport wrapper and durable marker for these cases.
    for mode in ("before_send", "reply_lost", "reply_lost_after_rebase", "queued_receipt_lost", "queued_partial_effect"):
        reset(); events.clear()
        identity, did, cid = decision(mode)
        native_calls = []

        def adapter(operation, **arguments):
            if operation == "semantic_command":
                native_calls.append(dict(arguments))
                if mode == "reply_lost_after_rebase" and len(native_calls) == 1:
                    return {"ok": False, "error": {"code": "stale_state"}}
                if mode in {"queued_receipt_lost", "queued_partial_effect"}:
                    return {"ok": True, "command": "skip_unit", "queued": True, "action_id": 73}
                raise BridgeUnavailable("controlled lost transport",
                                        request_may_have_executed=mode != "before_send")
            if operation == "action_status":
                if mode == "queued_partial_effect":
                    return {"ok": True, "action": {"action_id": 73, "status": "outcome_unknown",
                            "native_call_attempted": True, "resolution": "choice_turn_changed_after_order_sync"}}
                raise BridgeUnavailable("receipt connection refused", request_may_have_executed=False)
            if operation == "semantic_choices":
                return {"ok": True, **identity, "revision": "r2",
                        "choices": [{"command": "skip_unit", "unit_id": 15}]}
            if operation == "semantic_snapshot":
                return {"ok": True, "snapshot": {**identity, "revision": "r2", "turn": 10, "year": 2110}}
            raise AssertionError(operation)

        with patch.object(m, "_call", original_call), patch.object(m, "bridge_request", adapter):
            result = m.smac_execute_choice(did, cid)
            assert m.DECISION_CACHE[did]["consumed"] is True
            assert len(native_calls) == (2 if mode == "reply_lost_after_rebase" else 1), result
            if mode == "before_send":
                assert result["error"]["code"] == "game_not_connected" and result["native_action_executed"] is False
                assert m.NATIVE_OUTCOME_FENCE.pending(identity) is None
                assert events[-1]["outcome"] == "native_rejected"
            else:
                assert result["error"]["code"] == "native_outcome_unknown", result
                assert result["execution_status"] == "outcome_unknown"
                assert result["native_action_executed"] is None and result["required_next"]["stop_after"]
                assert events[-1]["outcome"] == "native_outcome_unknown"
                assert m.NATIVE_OUTCOME_FENCE.pending(identity)
                # A restarted in-memory circuit cannot erase the durable fence.
                m.RUNTIME_CIRCUITS.clear()
                with patch.object(m, "NATIVE_OUTCOME_FENCE", NativeOutcomeFence(Path(directory))):
                    before = len(native_calls)
                    blocked = m.smac_execute_choice(did, cid)
                    assert blocked["error"]["code"] == "native_outcome_unknown"
                    assert len(native_calls) == before
                if mode in {"queued_receipt_lost", "queued_partial_effect"}:
                    assert result["accepted_action_id"] == 73

reset()
print("PASS: stable actor/catalog joins, cross-turn races, one retry, truthful unknown outcomes, restart-safe non-replay")
