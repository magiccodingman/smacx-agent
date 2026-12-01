#pragma once

// Private command guards. Native array rows are addresses, not identities.
// This ABI-independent predicate is also compiled in adversarial regressions.
#include <map>
#include <string>
#include <vector>

namespace agent_action_guard {
struct Entity {
    int handle;
    int faction;
    int public_ref;
    Entity(int identity = 0, int owner = -1, int reference = 0)
        : handle(identity), faction(owner), public_ref(reference) {}
};
struct State {
    std::string match;
    std::string session;
    std::string revision;
    int turn = -1;
    int faction = -1;
    int active_faction = -1;
    std::map<int, Entity> units;
    std::map<int, Entity> bases;
};
struct Selection {
    bool base;
    int row;
    Selection(bool is_base, int native_row) : base(is_base), row(native_row) {}
};
inline const char* validate(const State& selected, const State& current,
const std::vector<Selection>& selectors, bool require_revision) {
    if (selected.match != current.match || selected.session != current.session)
        return "wrong_game_identity";
    if (selected.turn != current.turn || selected.faction != current.faction
    || selected.active_faction != current.active_faction)
        return "choice_turn_changed";
    for (const Selection& selector : selectors) {
        const auto& before = selector.base ? selected.bases : selected.units;
        const auto& after = selector.base ? current.bases : current.units;
        const auto a = before.find(selector.row), b = after.find(selector.row);
        if (a == before.end() || b == after.end() || a->second.handle <= 0
        || a->second.handle != b->second.handle || a->second.faction != b->second.faction)
            return "choice_entity_changed";
    }
    if (require_revision && selected.revision != current.revision)
        return "stale_state";
    return "";
}
} // namespace agent_action_guard
