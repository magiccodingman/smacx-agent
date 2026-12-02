#!/usr/bin/env python3
"""Verified inherited history, restart-safe cursors, and bounded journal caches."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
from pathlib import Path
import tempfile
import time

from smacx_journal import CampaignJournal, JournalError, MAX_REPLAY_CACHE_ENTRIES
from smacx_store import MemoryScope


SCOPE = MemoryScope("match-ancestry", "agent-ancestry", "perspective-ancestry")


def expect_journal_error(action) -> None:
    try:
        action()
    except JournalError:
        return
    raise AssertionError("invalid or out-of-lineage history was accepted")


def belief(journal, topic, *, timeline="timeline-main"):
    return journal.append(SCOPE, "memory.belief", {
        "record": {"topic": topic, "content": topic},
    }, timeline_id=timeline)


def fork(journal, name, parent, event):
    return journal.fork_timeline(SCOPE, name, native_save_sha256="a" * 64,
                                 parent_timeline_id=parent,
                                 from_event_hash=event["event_hash"])


def event_path(journal, timeline, event):
    return journal.perspective_root(SCOPE, timeline) / "events" / (
        f"{event['sequence']:012d}-{event['event_id']}.json")


def ancestry_contract(root: Path) -> None:
    journal = CampaignJournal(root)
    past = belief(journal, "inherited-root")
    checkpoint = journal.append(SCOPE, "checkpoint.native", {})
    future = belief(journal, "discarded-root-future")
    fork(journal, "timeline-child-one", "timeline-main", checkpoint)
    child = belief(journal, "inherited-child", timeline="timeline-child-one")
    child_checkpoint = journal.append(SCOPE, "checkpoint.native", {},
                                      timeline_id="timeline-child-one")
    child_future = belief(journal, "discarded-child-future", timeline="timeline-child-one")
    fork(journal, "timeline-child-two", "timeline-child-one", child_checkpoint)
    newest = belief(journal, "current-child", timeline="timeline-child-two")
    expected = [past, checkpoint, child, child_checkpoint, newest]
    boundary = journal.effective_head(SCOPE, timeline_id="timeline-child-two")
    assert boundary["event_id"] == newest["event_id"] and boundary["events"] == len(expected)

    # Recreate the reader between pages, including while its durable cursor is
    # in an ancestor. Sequence numbers restart in each child; event IDs do not.
    cursor = None
    collected = []
    while True:
        fresh = CampaignJournal(root)
        page = fresh.events_after(SCOPE, cursor, timeline_id="timeline-child-two", limit=2)
        if not page:
            break
        collected.extend(page)
        cursor = page[-1]["event_id"]
    assert [item["event_id"] for item in collected] == [item["event_id"] for item in expected]
    assert [item["timeline_id"] for item in collected] == [item["timeline_id"] for item in expected]

    appended = belief(journal, "after-rebuild-boundary", timeline="timeline-child-two")
    frozen = journal.events_after(SCOPE, timeline_id="timeline-child-two", limit=50,
                                 through_event_id=boundary["event_id"])
    assert [item["event_id"] for item in frozen] == [item["event_id"] for item in expected]
    expect_journal_error(lambda: journal.events_after(
        SCOPE, future["event_id"], timeline_id="timeline-child-two"))
    expect_journal_error(lambda: journal.events_after(
        SCOPE, child_future["event_id"], timeline_id="timeline-child-two"))
    expect_journal_error(lambda: journal.events_after(
        SCOPE, appended["event_id"], timeline_id="timeline-child-two",
        through_event_id=boundary["event_id"]))

    # An empty child still owns the entire effective prefix of its parent.
    fork(journal, "timeline-empty-child", "timeline-child-two", appended)
    empty = CampaignJournal(root)
    assert empty.effective_head(SCOPE, timeline_id="timeline-empty-child")["event_id"] == appended["event_id"]
    assert len(empty.events_after(SCOPE, timeline_id="timeline-empty-child", limit=50)) == 6

    path = event_path(journal, "timeline-main", past)
    original = path.read_text(encoding="utf-8")
    mutations = {
        "payload": lambda value: value["payload"]["record"].update(content="corrupted"),
        "scope": lambda value: value.update(perspective_id="perspective-other"),
        "sequence": lambda value: value.update(sequence=100),
        "hash": lambda value: value.update(event_hash="f" * 64),
    }
    for name, mutate in mutations.items():
        modified = json.loads(original)
        mutate(modified)
        path.write_text(json.dumps(modified), encoding="utf-8")
        fresh = CampaignJournal(root)
        expect_journal_error(lambda: fresh.replay(SCOPE, "timeline-child-two"))
        assert not fresh.verify(SCOPE, "timeline-child-two")["ok"], name
        expect_journal_error(lambda: fresh.events_after(SCOPE, timeline_id="timeline-child-two"))
        expect_journal_error(lambda: fork(fresh, "timeline-rejected-" + name,
                                          "timeline-child-two", appended))
        path.write_text(original, encoding="utf-8")

    # A concurrent parent writer must finish before validation can inspect its
    # bytes. This temporary invalid value is invisible outside the parent lock.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with journal._locked(journal.perspective_root(SCOPE, "timeline-main")):
            path.write_text("{}", encoding="utf-8")
            pending = pool.submit(CampaignJournal(root).verify, SCOPE, "timeline-child-two")
            time.sleep(.03)
            assert not pending.done(), "verification did not hold the ancestor lock"
            path.write_text(original, encoding="utf-8")
        assert pending.result(timeout=5)["ok"]

    # Only required prefixes are authority for a restored branch. Corruption
    # in discarded future events must not prevent valid replay or evidence use.
    event_path(journal, "timeline-main", future).write_text("{}", encoding="utf-8")
    event_path(journal, "timeline-child-one", child_future).write_text("{}", encoding="utf-8")
    fresh = CampaignJournal(root, timeline_resolver=lambda _scope: "timeline-child-two")
    replay = fresh.replay(SCOPE)
    assert set(replay["beliefs"]) == {
        "inherited-root", "inherited-child", "current-child", "after-rebuild-boundary"}
    assert fresh.verify(SCOPE)["ok"] and not fresh.verify(SCOPE, "timeline-main")["ok"]
    assert fresh.evidence_event(SCOPE, past["event_id"])["payload"] == past["payload"]
    expect_journal_error(lambda: fresh.evidence_event(SCOPE, future["event_id"]))
    fork(fresh, "timeline-valid-prefix", "timeline-child-two", appended)
    assert fresh.replay(SCOPE, "timeline-valid-prefix")["beliefs"] == replay["beliefs"]


class CountingJournal(CampaignJournal):
    event_reads = 0

    def _load(self, path, default):
        if path.parent.name == "events":
            self.event_reads += 1
        return super()._load(path, default)


def cache_contract(root: Path) -> dict:
    writer = CampaignJournal(root)
    for index in range(250):
        last = belief(writer, f"poll-{index}")
    reader = CountingJournal(root)
    assert len(reader.events_after(SCOPE, limit=500)) == 250
    reader.event_reads = 0
    assert reader.events_after(SCOPE, last["event_id"]) == []
    idle_reads = reader.event_reads
    assert idle_reads == 0, idle_reads
    appended = belief(writer, "external-append")
    reader.event_reads = 0
    assert [item["event_id"] for item in reader.events_after(SCOPE, last["event_id"])] == [appended["event_id"]]
    append_reads = reader.event_reads
    assert append_reads <= 2, append_reads
    reader.event_reads = 0
    assert reader.events_after(SCOPE, appended["event_id"]) == []
    assert reader.event_reads == 0

    # Full replay states are detached and LRU-bounded across long-lived scopes.
    cache = CampaignJournal(root / "lru")
    scopes = [MemoryScope(f"match-cache-{index:03}", "agent-cache", "perspective-cache")
              for index in range(MAX_REPLAY_CACHE_ENTRIES + 2)]
    for scope in scopes[:MAX_REPLAY_CACHE_ENTRIES]:
        cache.append(scope, "memory.belief", {"record": {"topic": "kept", "content": "stable"}})
        cache.replay(scope)
    first_key = str(cache.perspective_root(scopes[0]))
    detached = cache.replay(scopes[0])
    detached["beliefs"].clear()
    for scope in scopes[MAX_REPLAY_CACHE_ENTRIES:]:
        cache.append(scope, "memory.belief", {"record": {"topic": "new", "content": "new"}})
        cache.replay(scope)
    assert len(cache._replay_cache) == MAX_REPLAY_CACHE_ENTRIES
    assert first_key in cache._replay_cache
    assert str(cache.perspective_root(scopes[1])) not in cache._replay_cache
    assert "kept" in cache.replay(scopes[0])["beliefs"]
    return {"historical_events": 250, "idle_event_json_reads": idle_reads,
            "one_external_append_event_json_reads": append_reads,
            "max_replay_cache_entries": MAX_REPLAY_CACHE_ENTRIES}


def concurrent_lineage_contract(root: Path) -> None:
    writer = CampaignJournal(root)
    checkpoint = belief(writer, "stable-checkpoint")
    fork(writer, "timeline-concurrent-child", "timeline-main", checkpoint)

    def append_work():
        journal = CampaignJournal(root)
        for index in range(20):
            belief(journal, f"concurrent-{index}")

    def replay_work():
        journal = CampaignJournal(root)
        for _ in range(20):
            assert "stable-checkpoint" in journal.replay(SCOPE)["beliefs"]
            assert set(journal.replay(SCOPE, "timeline-concurrent-child")["beliefs"]) == {"stable-checkpoint"}

    def fork_work():
        journal = CampaignJournal(root)
        for index in range(4):
            fork(journal, f"timeline-concurrent-{index:03}", "timeline-main", checkpoint)
            # An existing ancestor cannot be repurposed as its descendant.
            expect_journal_error(lambda: journal.fork_timeline(
                SCOPE, "timeline-main", parent_timeline_id="timeline-concurrent-child",
                native_save_sha256="a" * 64, from_event_hash="0" * 64))

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(action) for action in (append_work, replay_work, fork_work)]
        for future in futures:
            future.result(timeout=10)

    def opposing(name, parent):
        try:
            CampaignJournal(root).fork_timeline(
                SCOPE, name, parent_timeline_id=parent,
                native_save_sha256="a" * 64, from_event_hash="0" * 64)
            return True
        except JournalError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(opposing, "timeline-opposing-one", "timeline-opposing-two")
        second = pool.submit(opposing, "timeline-opposing-two", "timeline-opposing-one")
        assert sum((first.result(timeout=5), second.result(timeout=5))) == 1

    # A resolver activation during a call cannot move replay to a different
    # directory from the one whose lock it acquired.
    calls = 0
    def changing_resolver(_scope):
        nonlocal calls
        calls += 1
        return "timeline-main" if calls == 1 else "timeline-concurrent-child"
    captured = CampaignJournal(root, timeline_resolver=changing_resolver)
    assert "concurrent-19" in captured.replay(SCOPE)["beliefs"]
    assert calls == 1


def bounded_lineage_contract(root: Path) -> None:
    # An implementation deadlock must fail the test, not hang the test runner.
    process = multiprocessing.get_context("spawn").Process(
        target=concurrent_lineage_contract, args=(root,))
    process.start()
    process.join(20)
    if process.is_alive():
        process.terminate()
        process.join(5)
        raise AssertionError("fork/append/replay overlap deadlocked")
    assert process.exitcode == 0, process.exitcode


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="smacx-ancestry-contract-") as temporary:
        root = Path(temporary)
        ancestry_contract(root / "ancestry")
        measured = cache_contract(root / "cache")
        bounded_lineage_contract(root / "concurrency")
    print(json.dumps({"event": "pass", "payload": {
        "nested_ancestor_prefixes_preserved": True,
        "paginated_cursor_survives_reader_restart": True,
        "captured_endpoint_excludes_new_appends": True,
        "discarded_future_cursor_rejected": True,
        "required_ancestor_corruption_rejected": True,
        "ancestor_validation_locked": True,
        "irrelevant_future_corruption_ignored": True,
        "inherited_evidence_verified": True,
        "replay_cache_detached_and_bounded": True,
        "conflicting_forks_and_append_replay_bounded": True,
        "replay_timeline_captured_once": True,
        **measured,
    }}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
