#!/usr/bin/env python3
"""Unit regression for ordered and revision-stable MCP decision frames."""

from __future__ import annotations

import smacx_mcp

NATIVE_BINDING = {"choice_binding_id": "fixture-native-binding", "choice_binding_turn": 4,
                  "choice_entity_bindings": {"units": {"7": 19}, "bases": {}}}


def snapshot(phase: str, revision: str = "r1", ready: list[dict] | None = None) -> dict:
    return {
        "ok": True,
        "snapshot": {
            "match_id": "match-test", "session_id": "session-test",
            "revision": revision, "turn": 4, "year": 2104,
            "interaction": {"popup_label": "PLANETFALL" if phase == "interaction" else ""},
            "protocol": {"phase": phase, "required_action": f"required_{phase}"},
            "ready_unit_refs": ready or [],
        },
    }


def main() -> int:
    original = smacx_mcp._call
    original_chat_attention = smacx_mcp.controller_chat_attention
    original_briefing_context = smacx_mcp.controller_match_briefing_context
    original_briefing_acknowledged = smacx_mcp.controller_match_briefing_is_acknowledged
    original_briefing_status = smacx_mcp.controller_match_briefing_acknowledgement_status
    calls: list[tuple[str, dict]] = []
    try:
        smacx_mcp.controller_match_briefing_context = lambda match_id, session_id: {
            "ok": True,
            "scope": {
                "agent_id": "agent-test", "perspective_id": "perspective-test",
            },
            "match": {"display_name": "Test", "mode": "solo", "ruleset_id": "smacx"},
            "seat": {"seat_index": 0, "controller_kind": "agent"},
            "policy": {}, "requested_settings": None, "game_source": None,
            "reference_topics": [], "reference_status": "ready",
        }
        smacx_mcp.controller_match_briefing_is_acknowledged = \
            lambda match_id, session_id, briefing_hash: True
        smacx_mcp.controller_match_briefing_acknowledgement_status = \
            lambda match_id, session_id, briefing_hash: {
                "ok": True, "acknowledged": True, "current_session": True,
                "previous_briefing_hash": briefing_hash,
            }
        smacx_mcp.controller_chat_attention = lambda match_id, session_id: {
            "ok": True, "messages": [], "participants": [],
        }
        def turn_call(operation: str, **arguments: object) -> dict:
            calls.append((operation, dict(arguments)))
            if operation == "semantic_snapshot":
                return snapshot("turn", ready=[{
                    "own_unit_ref": "own-unit-19", "location_ref": "location-42",
                    "name": "Scout Patrol", "roles": {"combat": True},
                }])
            if operation == "perspective_world_page":
                if arguments.get("domain") == "summary":
                    return {"ok": True, "action_revision": "r1"}
                if arguments.get("domain") == "bases":
                    return {"ok": True, "items": [], "next_cursor": None}
                return {"ok": True, "items": [{
                    "id": 7, "own_unit_ref": "own-unit-19", "owned": True,
                    "native_identity_handle": 19,
                }],
                        "next_cursor": None}
            return {
                "ok": True, "match_id": "match-test", "session_id": "session-test",
                "revision": "r1", **NATIVE_BINDING, "unit_name": "Scout Patrol", "ready": False,
                "reason": "unit_not_ready", "roles": {"artifact": False},
                "movement_budget": {"movement_points": 3, "movement_scale": 3,
                                    "moves_remaining": 0},
                "lifecycle": {"strategic_purpose_complete": None},
                "choices": [{"command": "skip_unit", "unit_id": 7}],
            }

        smacx_mcp._call = turn_call
        frame = smacx_mcp.smac_decision()
        if not frame.get("ok") \
                or frame.get("focus", {}).get("unit", {}).get("own_unit_ref") != "own-unit-19" \
                or "id" in frame.get("focus", {}).get("unit", {}) \
                or frame.get("required_next", {}).get("tool") != "smac_execute_choice" \
                or frame.get("required_next", {}).get("decision_id") != frame.get("decision_id") \
                or "snapshot" in frame \
                or calls[-1] != ("semantic_choices", {
                    "kind": "unit_actions", "unit_id": 7,
                }):
            raise AssertionError(f"bad ready-unit frame: {frame}, calls={calls}")
        if frame.get("choice_scope", {}).get("family") != "unit_actions" \
                or frame["choice_scope"].get("all_management_actions_enumerated") is not False:
            raise AssertionError("ready-unit frame implied exhaustive management choices")
        unit_context = frame.get("unit_action_context", {})
        assert unit_context.get("reason") == "unit_not_ready", unit_context
        assert unit_context.get("ready") is False, unit_context
        assert unit_context.get("lifecycle", {}).get("strategic_purpose_complete") is None
        assert "strategic purpose completion" in unit_context["catalog_scope"]["not_evidence_of"]

        unavailable = smacx_mcp.smac_decision(own_unit_ref="own-unit-spent")
        assert unavailable["error"]["code"] == "unit_not_ready_in_decision_frame"
        assert unavailable["required_next"]["arguments"] == {
            "kind": "unit_actions", "own_unit_ref": "own-unit-spent"}
        assert unavailable["required_next"]["tool"] == "smac_choices"

        full_frame = smacx_mcp.smac_decision(detail="full")
        if full_frame.get("snapshot", {}).get("revision") != "r1":
            raise AssertionError(f"full detail omitted snapshot: {full_frame}")

        smacx_mcp._call = lambda operation, **arguments: (
            {"ok": True, "action_revision": "stale"}
            if operation == "perspective_world_page" and arguments.get("domain") == "summary"
            else turn_call(operation, **arguments))
        stale_frame = smacx_mcp.smac_decision()
        assert stale_frame.get("error", {}).get("code") == "ready_unit_reference_unresolved", stale_frame
        assert stale_frame["error"]["detail"] == "semantic_reference_native_revision_changed", stale_frame
        smacx_mcp._call = turn_call

        captured_chat: list[tuple[str, str]] = []
        def capture_chat(match_id: str, session_id: str) -> dict:
            captured_chat.append((match_id, session_id))
            return {
                "ok": True,
                "messages": [{"content": "Let us coordinate.", "sender_faction_id": 2}],
                "participants": [{"player_name": "MorganPlayer", "faction_id": 2}],
            }
        smacx_mcp.controller_chat_attention = capture_chat
        chat_frame = smacx_mcp.smac_decision()
        if captured_chat[-1] != ("match-test", "session-test") \
                or "chat_attention" in chat_frame:
            raise AssertionError(
                f"chat was not captured exclusively for request-time attention: {chat_frame}"
            )
        smacx_mcp.controller_chat_attention = lambda match_id, session_id: {
            "ok": True, "messages": [], "participants": [],
        }

        calls.clear()
        finish_frame = smacx_mcp.smac_decision(finish_ready_units=True)
        if finish_frame.get("focus", {}).get("purpose") != "finish_ready_units" \
                or finish_frame.get("focus", {}).get("ready_unit_count") != 1 \
                or [call for call in calls if call[0] == "semantic_choices"] != [
                    ("semantic_choices", {"kind": "game_management"})]:
            raise AssertionError(f"bad finish-ready frame: {finish_frame}, calls={calls}")
        conflict = smacx_mcp.smac_decision(
            own_unit_ref="own-unit-19", finish_ready_units=True,
        )
        if conflict.get("error", {}).get("code") != "conflicting_decision_focus":
            raise AssertionError(f"finish/unit focus conflict was not rejected: {conflict}")
        calls.clear()
        def no_ready_call(operation, **arguments):
            calls.append((operation, arguments))
            return snapshot("turn", ready=[]) if operation == "semantic_snapshot" else {
                "ok": True, "match_id": "match-test", "session_id": "session-test",
                "revision": "r1", **NATIVE_BINDING, "choices": [{"command": "end_turn"}],
            }
        smacx_mcp._call = no_ready_call
        management = smacx_mcp.smac_decision()
        scope = management.get("choice_scope", {})
        if scope.get("family") != "game_management" \
                or scope.get("all_management_actions_enumerated") is not False \
                or scope.get("other_management_queries", {}).get("kinds") != [
                    "production", "base_citizens", "research"] \
                or len(management.get("choices", [])) != 1 \
                or [name for name, _ in calls] != ["semantic_snapshot", "semantic_choices"]:
            raise AssertionError(f"end-turn-only frame hid its query scope or enumerated extra native actions: {management}")

        compact_moves = smacx_mcp._compact_decision_choices([{
            "id": "move:12", "command": "move_unit", "unit_id": 7,
            "target_tile_id": 12, "direction_id": 3, "known": True,
            "visible_now": True, "is_ocean": False, "features": [],
            "may_initiate_combat_or_contact": False, "boards_transport": False,
        }, {
            "id": "move:13", "command": "move_unit", "unit_id": 7,
            "target_tile_id": 13, "direction_id": 4, "known": True,
            "visible_now": True, "is_ocean": False, "features": ["vehicle"],
            "may_initiate_combat_or_contact": True, "boards_transport": False,
        }, {
            "id": "move:14", "command": "move_unit", "unit_id": 7,
            "target_tile_id": 14, "direction_id": 5, "known": False,
            "visible_now": False, "is_ocean": True, "features": [],
            "may_initiate_combat_or_contact": False, "boards_transport": False,
        }])
        if set(compact_moves[0]) != {"id", "command", "unit_id", "target_tile_id"} \
                or compact_moves[1].get("may_initiate_combat_or_contact") is not True \
                or compact_moves[1].get("features") != ["vehicle"] \
                or compact_moves[2].get("known") is not False \
                or compact_moves[2].get("visible_now") is not False \
                or compact_moves[2].get("is_ocean") is not True:
            raise AssertionError(f"unsafe move compaction: {compact_moves}")

        calls.clear()
        smacx_mcp._call = lambda operation, **arguments: (
            snapshot("interaction") if operation == "semantic_snapshot" else {
                "ok": True, "match_id": "match-test", "session_id": "session-test",
                "revision": "r1", **NATIVE_BINDING, "choices": [{"command": "acknowledge_popup"}],
            }
        )
        frame = smacx_mcp.smac_decision()
        if "choice_scope" in frame:
            raise AssertionError("blocking interaction advertised unrelated management")
        if frame.get("focus", {}).get("kind") != "interaction" \
                or frame.get("choices", [{}])[0].get("label") != "Acknowledge popup" \
                or "action" in frame.get("choices", [{}])[0] \
                or not str(frame.get("choices", [{}])[0].get("choice_id", "")).startswith("choice-"):
            raise AssertionError(f"bad interaction frame: {frame}")

        smacx_mcp._call = lambda operation, **arguments: snapshot("wait")
        waiting = smacx_mcp.smac_decision()
        if waiting.get("required_next", {}).get("tool") != "smac_wait" \
                or waiting.get("choices") != []:
            raise AssertionError(f"bad wait frame: {waiting}")

        smacx_mcp._call = lambda operation, **arguments: snapshot("capability_gap")
        gap = smacx_mcp.smac_decision()
        if gap.get("required_next", {}).get("tool") != "smac_report_capability_gap" \
                or gap.get("required_next", {}).get("stop_after") is not True:
            raise AssertionError(f"bad gap frame: {gap}")

        unstable_calls = 0
        def unstable(operation: str, **arguments: object) -> dict:
            nonlocal unstable_calls
            if operation == "semantic_snapshot":
                unstable_calls += 1
                return snapshot("turn", revision=f"r{unstable_calls}")
            return {
                "ok": True, "match_id": "match-test", "session_id": "session-test",
                "revision": "different", "choices": [],
            }
        smacx_mcp._call = unstable
        unstable_frame = smacx_mcp.smac_decision()
        if unstable_frame.get("error", {}).get("code") != "decision_frame_unstable" \
                or unstable_calls != 3:
            raise AssertionError(f"bad unstable guard: {unstable_frame}")

        # A bridge failure is not a successful unchanged observation. The
        # caller must stop immediately so supervision can recover it instead
        # of entering an invisible smac_wait loop.
        smacx_mcp._call = lambda operation, **arguments: {
            "ok": False, "error": "game_not_connected",
            "message": "bridge unavailable",
        }
        wait_failure = smacx_mcp.smac_wait(seconds=2)
        if wait_failure.get("ok") is not False \
                or wait_failure.get("wait_stage") != "initial_observation" \
                or "STOP issuing gameplay actions" not in wait_failure.get("instruction", ""):
            raise AssertionError(f"bridge failure was hidden by smac_wait: {wait_failure}")
    finally:
        smacx_mcp._call = original
        smacx_mcp.controller_chat_attention = original_chat_attention
        smacx_mcp.controller_match_briefing_context = original_briefing_context
        smacx_mcp.controller_match_briefing_is_acknowledged = original_briefing_acknowledged
        smacx_mcp.controller_match_briefing_acknowledgement_status = original_briefing_status
        smacx_mcp.MATCH_BRIEFING_CACHE.clear()
        smacx_mcp.MATCH_CONFIGURATION_CACHE.clear()
        smacx_mcp.MATCH_BRIEFING_RESUME_NOTICES.clear()
        smacx_mcp.DECISION_CACHE.clear()
    print("decision frame tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
