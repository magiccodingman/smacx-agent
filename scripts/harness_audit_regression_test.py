#!/usr/bin/env python3
"""Exercise installed provider hooks with controlled upstream Hermes module seams."""
from __future__ import annotations
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "harness")]


def install_hermes_fixture():
    agent = ModuleType("agent")
    agent.__path__ = []
    prompt = ModuleType("agent.system_prompt")
    prompt.build_system_prompt = lambda *_args, **_kwargs: "upstream"
    prompt.build_system_prompt_parts = lambda *_args, **_kwargs: {"stable": "upstream"}
    turn = ModuleType("agent.turn_context")
    turn.estimate_request_tokens_rough = lambda messages, tools=None: len(json.dumps(messages)) // 4
    loop = ModuleType("agent.conversation_loop")
    loop._compression_deferred_result = lambda reason="locked": {"deferred": reason}
    run = ModuleType("run_agent")

    class AIAgent:
        @staticmethod
        def _sanitize_api_messages(messages):
            # A shallow upstream copy must not mutate durable history.
            return [dict(row) for row in messages]

        def _strip_think_blocks(self, content):
            return content

        def _build_assistant_message(self, message, finish_reason):
            return dict(message)

    run.AIAgent = AIAgent
    sys.modules.update({"agent": agent, "agent.system_prompt": prompt,
                        "agent.turn_context": turn, "agent.conversation_loop": loop,
                        "run_agent": run})
    return AIAgent


def call(identifier, args, *, dispatcher):
    name = "mcp__smacx__smac_memory_update"
    return {"id": identifier, "type": "function", "function": {
        "name": "tool_call" if dispatcher else name,
        "arguments": json.dumps({"name": name, "arguments": args} if dispatcher else args),
    }}


def verify_cognition_arguments(wire, agent_type):
    from smacx_memory_contract import validate_record

    def forbid_runtime(_messages):
        raise AssertionError("preflight fetched runtime state")

    wire._fetch_runtime_context = forbid_runtime
    wire._append_runtime_context = lambda rows: rows
    for conservative in (None, "0"):
        if conservative is None:
            os.environ.pop("SMACX_CONSERVATIVE_CONTINUATION", None)
        else:
            os.environ["SMACX_CONSERVATIVE_CONTINUATION"] = conservative
        for dispatcher in (False, True):
            rows = [{"role": "user", "content": "Play this turn."}]
            for index in range(8):
                record = {"section": "situation", "content": (f"review-state-{index} " * 940)}
                assert not validate_record("summary", record, 4)
                args = {"action": "summary", "match_id": "match-audit", "session_id": "session-audit",
                        "revision": str(index), "record_json": json.dumps(record)}
                rows.extend([
                    {"role": "assistant", "content": "", "tool_calls": [call(str(index), args, dispatcher=dispatcher)]},
                    {"role": "tool", "tool_call_id": str(index), "content": json.dumps({
                        "ok": True, "journal_event_id": f"journal-{index}",
                        "memory_receipt": {"status": "persisted"},
                    })},
                ])
            original = copy.deepcopy(rows)
            projected = agent_type._sanitize_api_messages(rows)
            arguments = {c["id"]: wire._managed_tool_arguments(c)
                         for row in projected for c in row.get("tool_calls", [])}
            results = {row["tool_call_id"]: wire._managed_tool_result(row["content"])
                       for row in projected if row.get("role") == "tool"}
            assert set(arguments) == set(results) == {str(i) for i in range(8)}
            for index in range(8):
                args, result = arguments[str(index)], results[str(index)]
                assert result["journal_event_id"] == f"journal-{index}"
                if index < 4:
                    assert args.get("semantic_gc_receipt") is True
                    assert "record_json" not in args
                    assert result["semantic_gc"] == "durable_cognition_receipt"
                else:
                    assert args == wire._managed_tool_arguments(rows[1 + index * 2]["tool_calls"][0])
                    assert "semantic_gc_receipt" not in args
            assert wire._request_tokens(projected) <= wire._semantic_ceiling(65536)[0]
            assert rows == original
            from agent import turn_context
            preflight = turn_context._preflight_request_tokens(SimpleNamespace(tools=[]), rows, "audit prompt")
            assert preflight > 0 and rows == original
            failed = copy.deepcopy(rows)
            for row in failed:
                if row.get("role") == "tool":
                    row["content"] = json.dumps({"ok": False, "error": {"code": "uncertain_commit"}})
            frozen = copy.deepcopy(failed)
            try:
                agent_type._sanitize_api_messages(failed)
            except RuntimeError as exc:
                assert str(exc) == "context_budget_exhausted:durable_provider_history"
            else:
                raise AssertionError("uncertain writes were compacted as durable receipts")
            assert failed == frozen


def verify_specialist(wire, agent_type):
    def forbidden_runtime(_rows):
        raise AssertionError("specialist acquired sovereign runtime context")

    wire._append_runtime_context = forbidden_runtime
    receipt = {"ok": True, "record": {"content": "duplicate payload"},
               "memory_receipt": {"status": "saved", "journal_event_id": "event-specialist"},
               "persistence": {"journal_committed": True}}
    rows = [{"role": "user", "content": "Investigate."},
            {"role": "assistant", "content": "<think>old reasoning</think>Evidence remains conditional.",
             "reasoning_content": "old reasoning", "tool_calls": [call("a", {}, dispatcher=False)]},
            {"role": "tool", "tool_call_id": "a", "content": json.dumps(receipt)},
            {"role": "assistant", "content": "<think>new reasoning</think>", "reasoning_content": "new reasoning",
             "tool_calls": [call("b", {}, dispatcher=False)]},
            {"role": "tool", "tool_call_id": "b", "content": json.dumps(receipt)}]
    frozen = copy.deepcopy(rows)
    projected = agent_type._sanitize_api_messages(rows)
    assert rows == frozen
    assert sum(row.get("role") == "system" for row in projected) == 1
    assistants = [row for row in projected if row.get("role") == "assistant"]
    assert "reasoning_content" not in assistants[0]
    assert "Evidence remains conditional." in assistants[0]["content"]
    assert "old reasoning" not in assistants[0]["content"]
    assert assistants[-1]["reasoning_content"] == "new reasoning"
    for row in projected:
        if row.get("role") == "tool":
            result = json.loads(row["content"])
            assert "record" not in result and result["memory_receipt"] == receipt["memory_receipt"]
    text_only = agent_type._sanitize_api_messages(rows[:1])
    assert [row["role"] for row in text_only] == ["system", "user"]
    failed = json.dumps({"ok": False, "error": "uncertain_commit", "record": {"content": "keep"}})
    unchanged_failure = agent_type._sanitize_api_messages([
        rows[0], rows[1], {"role": "tool", "tool_call_id": "a", "content": failed}])
    assert unchanged_failure[-1]["content"] == failed


def probe(mode):
    for key in list(os.environ):
        if key.startswith("SMACX_"):
            os.environ.pop(key)
    agent_type = install_hermes_fixture()
    with tempfile.TemporaryDirectory(prefix="smacx-harness-audit-") as temporary:
        prompt = Path(temporary) / "SYSTEM.md"
        prompt.write_text("Audit provider projection.\n", encoding="utf-8")
        os.environ.update({
            "SMACX_SYSTEM_PROMPT_FILE": str(prompt),
            "SMACX_SYSTEM_PROMPT_SHA256": hashlib.sha256(prompt.read_bytes()).hexdigest(),
            "SMACX_CONTEXT_LENGTH": "65536",
            "SMACX_SPECIALIST_STRICT_PROMPT" if mode == "specialist" else "SMACX_STRICT_SYSTEM_PROMPT": "1",
        })
        import smacx_strict_prompt as wire
        if mode == "specialist":
            verify_specialist(wire, agent_type)
        else:
            verify_cognition_arguments(wire, agent_type)
            from agent import conversation_loop
            outcome = Path(temporary) / "runtime-deferral.json"
            os.environ.update({"SMACX_HARNESS_RUN_ID": "run-audit",
                               "SMACX_HARNESS_INVOCATION_ID": "a" * 32,
                               "SMACX_RUNTIME_DEFERRAL_FILE": str(outcome)})
            for upstream_reason, expected in (("locked", "compression_lock_contended"),
                                               ("transient_block", "compression_transient_block")):
                result = conversation_loop._compression_deferred_result(upstream_reason)
                assert result == {"deferred": upstream_reason}
                recorded = json.loads(outcome.read_text())
                assert recorded["reason"] == expected
                assert recorded["run_id"] == "run-audit"
                assert recorded["invocation_id"] == "a" * 32
            assert not list(Path(temporary).glob("*.tmp"))
    print(json.dumps({"event": "pass", "mode": mode,
                      "production_startup_hook": True, "durable_history_unchanged": True}))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        probe(sys.argv[2])
    else:
        for mode in ("sovereign", "specialist"):
            subprocess.run([sys.executable, __file__, "--probe", mode], check=True, timeout=30)
