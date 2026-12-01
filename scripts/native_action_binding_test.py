#!/usr/bin/env python3
"""Compile production guard predicates and check their actual native call sites."""
from pathlib import Path
import re
import subprocess
import tempfile

root = Path(__file__).resolve().parents[1]
native = (root / "bridge/src/agent_bridge.cpp").read_text()
normalizer = re.search(r"std::string normalized_choice_terms\(.*?\n}", native, re.S).group()
program = r'''
#include "agent_action_guard.h"
#include <cassert>
#include <cstring>
using namespace agent_action_guard;
''' + normalizer + r'''
int main() {
    State selected;
    selected.match = "match"; selected.session = "session";
    selected.turn = 10; selected.faction = 1; selected.revision = "fair-r1";
    selected.active_faction = 1;
    selected.units[15] = Entity(100, 1);
    selected.units[16] = Entity(200, 1);
    selected.units[20] = Entity(300, 2);
    selected.units[25] = Entity(400, 1);
    selected.bases[4] = Entity(500, 1, 801);
    selected.bases[5] = Entity(600, 1, 901);
    std::vector<Selection> subjects = {
        Selection(false, 15), Selection(false, 20), Selection(false, 25),
        Selection(true, 4), Selection(true, 5)};
    assert(!*validate(selected, selected, subjects, true));
    // Same public revision, same row and owner, different stable entity.
    // This models hidden lower-row destruction and slot reuse.
    for (const Selection& subject : subjects) {
        State current = selected;
        auto& entities = subject.base ? current.bases : current.units;
        entities[subject.row].handle += 999;
        int native_dispatches = 0;
        if (!*validate(selected, current, subjects, true)) ++native_dispatches;
        assert(native_dispatches == 0);
        assert(current.revision == selected.revision);
        assert(!strcmp(validate(selected, current, subjects, false), "choice_entity_changed"));
    }
    State compacted = selected;
    compacted.units[14] = selected.units[15];
    compacted.units[15] = selected.units[16];
    assert(!strcmp(validate(selected, compacted, subjects, true), "choice_entity_changed"));
    State changed = selected; changed.turn = 11;
    assert(!strcmp(validate(selected, changed, subjects, false), "choice_turn_changed"));
    changed = selected; changed.faction = 2;
    assert(!strcmp(validate(selected, changed, subjects, false), "choice_turn_changed"));
    changed = selected; changed.active_faction = 2;
    assert(!strcmp(validate(selected, changed, subjects, false), "choice_turn_changed"));
    changed = selected; changed.session = "recovered";
    assert(!strcmp(validate(selected, changed, subjects, false), "wrong_game_identity"));
    changed = selected; changed.units[20].faction = 1;
    assert(!strcmp(validate(selected, changed, subjects, false), "choice_entity_changed"));
    // The same predicate protects a deferred dispatch after the request returns.
    State queued = selected; queued.revision = "post-queue-r2";
    changed = queued; changed.revision = "changed-price-r3";
    assert(!strcmp(validate(queued, changed, subjects, true), "stale_state"));
    changed = queued; changed.units[25].handle = 444;
    assert(!strcmp(validate(queued, changed, subjects, true), "choice_entity_changed"));
    changed = queued; changed.turn = 11;
    assert(!strcmp(validate(queued, changed, subjects, true), "choice_turn_changed"));
    assert(!*validate(queued, queued, subjects, true));
    const std::string a = "{\"revision\":\"r1\",\"choices\":[{\"cost\":40}]}";
    const std::string b = "{\"revision\":\"r2\",\"choices\":[{\"cost\":40}]}";
    const std::string c = "{\"revision\":\"r1\",\"choices\":[{\"cost\":50}]}";
    assert(normalized_choice_terms(a) == normalized_choice_terms(b));
    assert(normalized_choice_terms(a) != normalized_choice_terms(c));
}
'''
with tempfile.TemporaryDirectory() as tmp:
    source = Path(tmp) / "guard.cpp"
    binary = Path(tmp) / "guard"
    source.write_text(program)
    subprocess.run(["g++", "-std=c++11", "-Wall", "-Wextra", "-Werror",
                    "-iquote", str(root / "bridge/src"), str(source), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)

command = native[native.index("std::string semantic_command_response("):]
assert command.index("validate_semantic_guard(request)") < command.index('std::string command =')
guard = native[native.index("std::string validate_semantic_guard("):]
guard = guard[:guard.index("\n}")]
assert "agent_action_guard::validate(binding.state, current_state, selectors, false)" in guard
assert "normalized_choice_terms(semantic_choices_response(binding.catalog_request))" in guard
assert 'binding.attempts >= 2' in guard and '++binding.attempts' in guard
timer = native[native.index("void CALLBACK deferred_end_turn_timer_proc("):]
timer = timer[:timer.index("\n}")]
assert timer.index("validate_deferred_choice_binding()") < timer.index("Console_on_key_click(")
messages = native[native.index("bool agent_bridge_handle_message("):]
assert messages.index("validate_deferred_choice_binding()") < messages.index("if (deferred_destroy_unit_id >= 0)")
deferred = native[native.index("bool validate_deferred_choice_binding() {"):]
deferred = deferred[:deferred.index("\n}")]
assert "deferred_choice_context_error(true, true)" in deferred
continuation = native[native.index("const char* deferred_choice_context_error("):]
continuation = continuation[:continuation.index("\n}")]
assert "current_choice_binding_state(), deferred_action.selectors, require_revision" in continuation
assert "semantic_choices_response(deferred_action.catalog_request)" in continuation
development = messages[messages.index("if (deferred_development_unit_id >= 0)"):]
development = development[:development.index("if (deferred_disband_unit_id >= 0)")]
lock = development.index("NetDaemon_lock_veh(")
order = development.index("Vehs[id].order =")
assert lock < development.index("deferred_choice_context_error(false, true)", lock) < order
synch = development.index("NetDaemon_await_synch(")
assert synch < development.index("deferred_choice_context_error(false, true)", synch) < development.index("NetDaemon_action(")
assert 'deferred_action.status = "outcome_unknown"' in development
assert 'deferred_action.native_call_attempted = 0' in deferred
revision = native[native.index("std::string semantic_revision() {"):]
revision = revision[:revision.index("\n}")]
assert "semantic_base_handle(" not in revision
assert "queued_unit_ref_token(deferred_move_unit_id)" in revision
assert "queued_base_ref_token(deferred_probe_base_id)" in revision
assert "unit_ref_token(deferred_destroy_former_id)" not in revision
assert "mix(static_cast<uint32_t>(*VehCount))" not in revision
base_hook = native[native.index("void agent_observe_base_destroyed("):]
base_hook = base_hook[:base_hook.index("\n}")]
assert base_hook.index("semantic_base_handles.erase(") < base_hook.index("square->is_visible(")
assert 'if (op == "semantic_choices") return bind_semantic_choices(request, semantic_choices_response(request));' in native
print("PASS: compiled actor/target/transport/base identity, turn/session, deferred, consent-term and privacy contracts")
