#!/usr/bin/env python3
"""Only the opaque executor may retry; raw transport dispatch is single-attempt."""
from unittest.mock import patch
import smacx_mcp as m

calls = []
def bridge(operation, **arguments):
    calls.append((operation, arguments))
    assert operation == "semantic_command", "Transport helper must not enumerate/rebase"
    return {"ok": False, "error": {"code": "stale_state"}, "current_revision": "new-turn-r2"}

with patch.object(m, "_call", bridge), patch.object(m, "_match_briefing_gate", lambda *_: None), \
        patch.object(m, "_pending_capability_gap", lambda: None), \
        patch.object(m, "_turn_reconciliation_gate", lambda *_: None):
    for command in ("skip_unit", "hold_unit", "sentry_unit", "auto_explore_unit"):
        calls.clear()
        result = m.smac_command(command=command, match_id="m", session_id="s",
                                expected_revision="selected-turn-r1", unit_id=15,
                                choice_binding_id="original-native-binding")
        assert result["error"]["code"] == "stale_state", result
        assert result["native_action_executed"] is False
        assert len(calls) == 1 and calls[0][1]["expected_revision"] == "selected-turn-r1"
        assert calls[0][1]["choice_binding_id"] == "original-native-binding"
print("PASS: four formerly nested-retry commands now dispatch exactly once")
