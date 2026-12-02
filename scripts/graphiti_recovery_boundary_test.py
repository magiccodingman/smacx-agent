#!/usr/bin/env python3
"""Adversarial recovery boundaries for the optional Graphiti projector.

All graph/provider calls are local fakes. The real journal, cursor transactions,
world publication barrier, and durable rebuild queue remain in use.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
from pathlib import Path
import tempfile
from types import SimpleNamespace

from smacx_control import ControlPlane
from smacx_graphiti import GraphitiCoreSink, GraphitiProjector
from smacx_graphiti_worker import RecallBroker, _claim_rebuild, _finish_rebuild
from smacx_journal import CampaignJournal
from smacx_store import MemoryScope, SmacxStore, ScopeViolation
from smacx_world_store import WorldStore
from smacx_world_types import WorldIdentity


class FakeSink:
    def __init__(self):
        self.by_uuid = {}
        self.cleared = []
        self.on_add = None
        self.on_clear = None

    @property
    def episodes(self):
        return list(self.by_uuid.values())

    async def add_episode(self, episode):
        await asyncio.sleep(0)
        self.by_uuid[episode.episode_uuid] = episode
        if self.on_add:
            await self.on_add(episode)

    async def clear_group(self, namespace):
        await asyncio.sleep(0)
        self.cleared.append(namespace)
        self.by_uuid = {key: value for key, value in self.by_uuid.items()
                        if value.group_id != namespace}
        if self.on_clear:
            await self.on_clear(namespace)

    async def search(self, namespace, query, limit):
        await asyncio.sleep(0)
        return []

    async def close(self):
        return None


def setup(root):
    root.mkdir(parents=True, exist_ok=True)
    store = SmacxStore(root / "smacx.sqlite3")
    store.ensure_agent("agent-boundary", "Boundary")
    store.create_match(match_id="match-boundary", display_name="Boundary", mode="solo")
    store.create_perspective("match-boundary", "agent-boundary",
                             perspective_id="perspective-boundary")
    scope = MemoryScope("match-boundary", "agent-boundary", "perspective-boundary")
    journal = CampaignJournal(root / "campaigns", timeline_resolver=store.active_timeline_id)
    return store, scope, journal


def activate(store, scope, timeline):
    with store.transaction() as connection:
        connection.execute(
            "UPDATE matches SET metadata_json=json_set(metadata_json, "
            "'$.active_memory_timeline', ?) WHERE match_id=?", (timeline, scope.match_id))


def fork(journal, scope, name, parent, event):
    journal.fork_timeline(scope, name, parent_timeline_id=parent,
                          from_event_hash=event["event_hash"], native_save_sha256="b" * 64)


def belief(journal, scope, topic, *, timeline=None, observation_sequence=0):
    return journal.append(scope, "memory.belief", {
        "record": {"topic": topic, "content": topic},
        "observation_sequence": observation_sequence,
    }, timeline_id=timeline or "")


def episode_ids(sink, namespace):
    return [json.loads(episode.body)["event_id"] for episode in sink.episodes
            if episode.group_id == namespace]


async def inherited_projection(root):
    store, scope, journal = setup(root)
    past = belief(journal, scope, "old-promise")
    checkpoint = journal.append(scope, "checkpoint.native", {})
    future = belief(journal, scope, "discarded-betrayal")
    sink = FakeSink()
    projector = GraphitiProjector(store, sink)
    assert (await projector.rebuild(scope))["projected"] == 2
    retired = store.graph_namespace(scope)
    fork(journal, scope, "timeline-branch-one", "timeline-main", checkpoint)
    child = belief(journal, scope, "child-promise", timeline="timeline-branch-one")
    child_checkpoint = journal.append(scope, "checkpoint.native", {}, timeline_id="timeline-branch-one")
    child_future = belief(journal, scope, "discarded-child-future", timeline="timeline-branch-one")
    fork(journal, scope, "timeline-branch-two", "timeline-branch-one", child_checkpoint)
    activate(store, scope, "timeline-branch-two")
    current = belief(journal, scope, "current-plan")
    namespace = store.graph_namespace(scope)

    first = await projector.run_once(scope, limit=1)
    assert first["status"] == "progress" and first["projected"] == 1
    assert first["cursor"]["last_event_id"] == past["event_id"]
    # Restart midway through an ancestor prefix, using the real saved cursor.
    projector = GraphitiProjector(store, sink)
    second = await projector.run_once(scope, limit=2)
    assert second["projected"] == 1 and second["skipped"] == 1
    assert second["cursor"]["last_event_id"] == child["event_id"]
    while not (await projector.run_once(scope, limit=2))["complete"]:
        pass
    assert set(episode_ids(sink, namespace)) == {
        past["event_id"], child["event_id"], current["event_id"]}

    late = None
    async def append_during_extract(_episode):
        nonlocal late
        if late is None:
            late = belief(journal, scope, "arrived-after-captured-head")
    sink.on_add = append_during_extract
    result = await projector.replace_timeline(scope, retired_namespaces=[retired], limit=2)
    assert result["ok"] and result["complete"] and result["projected"] == 3
    assert result["through_event_id"] == current["event_id"]
    assert result["retired_namespaces_cleared"] == [retired]
    assert set(episode_ids(sink, namespace)) == {
        past["event_id"], child["event_id"], current["event_id"]}
    assert all(item.group_id == namespace for item in sink.episodes)
    assert future["event_id"] not in episode_ids(sink, namespace)
    assert child_future["event_id"] not in episode_ids(sink, namespace)
    assert late is not None and late["event_id"] not in episode_ids(sink, namespace)
    sink.on_add = None
    assert (await projector.run_once(scope))["projected"] == 1
    assert late["event_id"] in episode_ids(sink, namespace)


async def extraction_generation_fence(root, *, fail):
    store, scope, journal = setup(root)
    checkpoint = journal.append(scope, "checkpoint.native", {})
    first = belief(journal, scope, "future-one")
    second = belief(journal, scope, "future-two")
    fork(journal, scope, "timeline-recovered", "timeline-main", checkpoint)
    old_namespace = store.graph_namespace(scope)
    sink = FakeSink()
    changed = False
    restored_event = None

    async def switch(_episode):
        nonlocal changed, restored_event
        if not changed:
            changed = True
            activate(store, scope, "timeline-recovered")
            restored_event = journal.append(scope, "recovery.timeline_activated", {})
            if fail:
                raise RuntimeError("provider failed after recovery")
    sink.on_add = switch
    projector = GraphitiProjector(store, sink)
    result = await projector.run_once(scope)
    new_namespace = store.graph_namespace(scope)
    assert not result["ok"] and result["status"] == "superseded"
    assert result["namespace"] == old_namespace
    assert episode_ids(sink, old_namespace) == [first["event_id"]]
    assert second["event_id"] not in episode_ids(sink, new_namespace)
    assert store.projection_cursor(scope, projector.projector_name)["last_event_id"] is None
    assert store.projection_cursor(scope, projector.projector_name,
                                   timeline_id="timeline-main")["last_event_id"] == checkpoint["event_id"]

    for action in (
        lambda: store.advance_projection_cursor(scope, projector.projector_name, None,
                                                 expected_timeline_id="timeline-main"),
        lambda: store.reset_projection_cursor(scope, projector.projector_name,
                                               expected_timeline_id="timeline-main"),
    ):
        try:
            action()
        except ScopeViolation as error:
            assert str(error) == "projection_timeline_changed"
        else:
            raise AssertionError("stale cursor transaction was accepted")

    resumed = await projector.run_once(scope)
    assert resumed["ok"] and resumed["complete"]
    assert episode_ids(sink, new_namespace) == [restored_event["event_id"]]
    clear_count = len(sink.cleared)
    obsolete = await projector.replace_timeline(
        scope, retired_namespaces=[old_namespace], timeline_id="timeline-main")
    assert obsolete["status"] == "superseded" and len(sink.cleared) == clear_count

    # A recall awaiting old graph data must not return it under the new scope.
    fork(journal, scope, "timeline-recovered-again", "timeline-recovered", restored_event)
    class SwitchingSearch(FakeSink):
        async def search(self, namespace, query, limit):
            await asyncio.sleep(0)
            activate(store, scope, "timeline-recovered-again")
            return [{"fact": "discarded generation fact"}]
    broker = RecallBroker(store, asyncio.get_running_loop())
    broker.sink = SwitchingSearch()
    recalled = await broker.recall({
        "match_id": scope.match_id, "agent_id": scope.agent_id,
        "perspective_id": scope.perspective_id, "query": "old promises"})
    assert not recalled["ok"] and recalled["facts"] == []
    assert recalled["error"] == "graphiti_timeline_changed"


async def clear_generation_fence(root):
    store, scope, journal = setup(root)
    past = belief(journal, scope, "before-clear")
    fork(journal, scope, "timeline-clear-new", "timeline-main", past)
    sink = FakeSink()
    projector = GraphitiProjector(store, sink)
    await projector.run_once(scope)
    old_namespace = store.graph_namespace(scope)

    async def switch(_namespace):
        activate(store, scope, "timeline-clear-new")
    sink.on_clear = switch
    result = await projector.replace_timeline(
        scope, retired_namespaces=["smacx_" + "c" * 48])
    assert result["status"] == "superseded" and not result["complete"]
    assert sink.cleared == [old_namespace]
    assert store.projection_cursor(scope, projector.projector_name)["status"] == "new"
    assert store.projection_cursor(scope, projector.projector_name,
                                   timeline_id="timeline-main")["last_event_id"] == past["event_id"]


async def publication_barrier(root, count):
    store, scope, journal = setup(root)
    events = [belief(journal, scope, f"pending-{index}", observation_sequence=1)
              for index in range(count)]
    sink = FakeSink()
    projector = GraphitiProjector(store, sink)
    retired = "smacx_" + "d" * 48
    control = ControlPlane(store, root / "secrets")
    request = control.request_graphiti_rebuild(
        scope.match_id, scope.agent_id, scope.perspective_id,
        retired_namespaces=[retired], reason="checkpoint_restore")
    claimed = _claim_rebuild(store)
    assert claimed["rebuild_id"] == request["rebuild_id"]

    result = await asyncio.wait_for(projector.replace_timeline(
        scope, retired_namespaces=[retired], limit=50, timeout_seconds=1), timeout=2)
    assert result["status"] == "blocked" and result["blocked"]
    assert not result["ok"] and not result["complete"]
    assert result["blocked_event_id"] == events[0]["event_id"]
    assert result["processed"] == 0 and result["remaining_hint"]
    assert result["cursor"]["last_event_id"] is None
    assert retired not in sink.cleared and not sink.episodes
    result["request"] = json.loads(claimed["result_json"])["request"]
    _finish_rebuild(store, request["rebuild_id"], result, retry_delay=30)
    with store.transaction() as connection:
        queued = connection.execute(
            "SELECT * FROM graphiti_rebuild_requests WHERE rebuild_id=?",
            (request["rebuild_id"],)).fetchone()
    assert queued["status"] == "queued" and queued["started_unix"] is None
    assert queued["completed_unix"] is None
    assert json.loads(queued["result_json"])["request"]["reason"] == "checkpoint_restore"
    assert _claim_rebuild(store) is None, "blocked work was immediately reclaimed"

    # A deferred oldest request must not starve other eligible work.
    other = control.request_graphiti_rebuild(scope.match_id, scope.agent_id, scope.perspective_id)
    claimed_other = _claim_rebuild(store)
    assert claimed_other["rebuild_id"] == other["rebuild_id"]
    _finish_rebuild(store, other["rebuild_id"], {"ok": True, "status": "progress", "complete": False})
    with store.transaction() as connection:
        assert connection.execute(
            "SELECT status FROM graphiti_rebuild_requests WHERE rebuild_id=?",
            (other["rebuild_id"],)).fetchone()[0] == "failed"

    timeline = store.active_timeline_id(scope)
    WorldStore(store).replace_projection(
        scope, WorldIdentity(scope.match_id, scope.perspective_id, timeline, "world-boundary"),
        [], observation_cursor=1, action_revision="revision-1",
        continuity="complete", journal_head_hash=events[-1]["event_hash"])
    with store.transaction() as connection:
        connection.execute(
            "UPDATE graphiti_rebuild_requests SET result_json=json_set("
            "result_json, '$.retry_after_unix', 0) WHERE rebuild_id=?", (request["rebuild_id"],))
    assert _claim_rebuild(store)["rebuild_id"] == request["rebuild_id"]
    complete = await projector.replace_timeline(scope, retired_namespaces=[retired], limit=50)
    assert complete["ok"] and complete["complete"] and complete["projected"] == count
    assert complete["retired_namespaces_cleared"] == [retired]
    assert set(episode_ids(sink, store.graph_namespace(scope))) == {item["event_id"] for item in events}
    complete["request"] = result["request"]
    _finish_rebuild(store, request["rebuild_id"], complete)
    with store.transaction() as connection:
        assert connection.execute(
            "SELECT status FROM graphiti_rebuild_requests WHERE rebuild_id=?",
            (request["rebuild_id"],)).fetchone()[0] == "completed"


async def failed_clear_requires_rebuild(root):
    for mode in ("timeout", "exception"):
        store, scope, journal = setup(root / mode)
        event = belief(journal, scope, "must-repopulate-after-clear")
        sink = FakeSink()
        projector = GraphitiProjector(store, sink)
        assert (await projector.run_once(scope))["complete"]
        namespace = store.graph_namespace(scope)
        assert episode_ids(sink, namespace) == [event["event_id"]]

        async def fail_after_delete(_namespace):
            if mode == "exception":
                raise RuntimeError("clear response failed after deletion")
            await asyncio.Event().wait()
        sink.on_clear = fail_after_delete
        if mode == "timeout":
            result = await asyncio.wait_for(
                projector.rebuild(scope, timeout_seconds=.2), timeout=2)
            assert result["error"] == "graphiti_rebuild_timeout"
        else:
            try:
                await projector.rebuild(scope)
            except RuntimeError as error:
                assert str(error) == "clear response failed after deletion"
            else:
                raise AssertionError("clear failure was swallowed")
        assert sink.episodes == [], "test did not delete the graph before failing"
        cursor = store.projection_cursor(scope, projector.projector_name)
        assert cursor["status"] == "rebuild_required"
        assert cursor["last_event_id"] == event["event_id"]

        # The invalidation survives a projector restart and cannot be mistaken
        # for an unchanged-head success by ordinary background polling.
        restarted = GraphitiProjector(store, sink)
        result = await restarted.run_once(scope)
        assert not result["ok"] and not result["complete"]
        assert result["error"] == "graphiti_rebuild_required"
        assert sink.episodes == []

        sink.on_clear = None
        complete = await restarted.rebuild(scope)
        assert complete["complete"] and complete["projected"] == 1
        assert episode_ids(sink, namespace) == [event["event_id"]]
        assert store.projection_cursor(scope, restarted.projector_name)["status"] == "ready"


async def bounded_deadline_and_yield(root):
    store, scope, journal = setup(root)
    belief(journal, scope, "provider-stall")

    class HangingSink(FakeSink):
        async def clear_group(self, namespace):
            await asyncio.Event().wait()

    hanging = GraphitiProjector(store, HangingSink())
    result = await asyncio.wait_for(hanging.rebuild(scope, timeout_seconds=.02), timeout=1)
    assert not result["ok"] and result["error"] == "graphiti_rebuild_timeout"
    task = asyncio.create_task(hanging.rebuild(scope, timeout_seconds=10))
    await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("external cancellation was swallowed")

    # Rebuilds containing only skipped events still yield between batches.
    store, scope, journal = setup(root / "skip")
    for index in range(120):
        journal.append(scope, "unit.moved", {"unit": index})
    ticks = 0
    stopping = asyncio.Event()
    async def heartbeat():
        nonlocal ticks
        while not stopping.is_set():
            ticks += 1
            await asyncio.sleep(0)
    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        result = await asyncio.wait_for(
            GraphitiProjector(store, FakeSink()).rebuild(scope, limit=10), timeout=5)
        assert result["complete"] and result["projected"] == 0 and result["skipped"] == 120
        assert ticks >= 3, "skipped-only rebuild starved other tasks"
    finally:
        stopping.set()
        await heartbeat_task


async def recall_selects_falkor_database():
    class Driver:
        def __init__(self):
            self.client = self

        async def list_graphs(self):
            return ["smacx_retained", "smacx_other"]

        async def build_indices(self):
            raise AssertionError("recall started graph initialization")

        def clone(self, *, database):
            return SimpleNamespace(
                database=database, _init_task=asyncio.create_task(self.build_indices()),
            )

    class Client:
        def __init__(self):
            self.driver = Driver()

        async def search(self, *, query, group_ids, num_results, driver):
            assert group_ids == [driver.database]
            assert num_results == 20
            await asyncio.sleep(0)
            assert driver._init_task.cancelled()
            return [SimpleNamespace(fact=f"{driver.database}: {query}")]

    sink = GraphitiCoreSink(Client(), None, None)
    assert await sink.search("smacx_retired", "treaty", 50) == []
    recalled = await sink.search("smacx_retained", "treaty", 50)
    assert [row["fact"] for row in recalled] == ["smacx_retained: treaty"]

async def embedding_space_replay(root):
    store, scope, journal = setup(root)
    retained = belief(journal, scope, "retained")
    checkpoint = journal.append(scope, "checkpoint.native", {})
    future = belief(journal, scope, "discarded")
    old = FakeSink()
    assert (await GraphitiProjector(store, old).rebuild(scope))["ok"]
    old_cursor = store.projection_cursor(scope, "graphiti-v1")
    assert old_cursor["last_event_id"] == future["event_id"]

    fork(journal, scope, "timeline-space-child", "timeline-main", checkpoint)
    activate(store, scope, "timeline-space-child")
    child = belief(journal, scope, "child")
    current = FakeSink()
    current.embedding_space = "2048:v2"
    current.by_uuid = old.by_uuid
    projector = GraphitiProjector(store, current)
    broker = RecallBroker(store, asyncio.get_running_loop())
    broker.sink = current
    body = {"match_id": scope.match_id, "agent_id": scope.agent_id,
            "perspective_id": scope.perspective_id, "query": "treaty"}
    assert (await broker.recall(body))["error"] == "graphiti_space_replay_pending"
    first = await projector.run_once(scope, limit=1)
    assert first["cursor"]["status"] == "building"
    assert (await broker.recall(body))["error"] == "graphiti_space_replay_pending"
    completed = await GraphitiProjector(store, current).replace_timeline(
        scope, retired_namespaces=[old_cursor["namespace"]], limit=1)
    assert completed["complete"] and completed["cursor"]["status"] == "ready"
    retired_in_space = store.graph_embedding_namespace(old_cursor["namespace"], current.embedding_space)
    assert completed["retired_namespaces_cleared"] == [retired_in_space]
    assert old_cursor["namespace"] not in current.cleared
    assert episode_ids(current, completed["namespace"]) == [retained["event_id"], child["event_id"]]
    assert episode_ids(old, old_cursor["namespace"]) == [retained["event_id"], future["event_id"]]
    assert store.projection_cursor(scope, "graphiti-v1", timeline_id="timeline-main") == old_cursor

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_search(_namespace, _query, _limit):
        entered.set()
        await release.wait()
        return [{"fact": "old reply"}]

    current.search = slow_search
    pending = asyncio.create_task(broker.recall(body))
    await entered.wait()
    broker.sink = old
    release.set()
    result = await pending
    assert result["error"] == "graphiti_space_changed" and result["facts"] == []


async def exercise(root):
    await recall_selects_falkor_database()
    await embedding_space_replay(root / "embedding-space")
    await inherited_projection(root / "inherited")
    await extraction_generation_fence(root / "late-success", fail=False)
    await extraction_generation_fence(root / "late-failure", fail=True)
    await clear_generation_fence(root / "clear")
    await publication_barrier(root / "short-barrier", 1)
    await publication_barrier(root / "full-barrier", 50)
    await bounded_deadline_and_yield(root / "deadline")
    await failed_clear_requires_rebuild(root / "failed-clear")


def run_exercise(root):
    asyncio.run(exercise(Path(root)))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="smacx-graph-boundaries-") as temporary:
        # A non-yielding regression defeats asyncio.wait_for; bound it from a
        # separate process as well so this contract cannot hang hosted CI.
        process = multiprocessing.get_context("spawn").Process(
            target=run_exercise, args=(temporary,))
        process.start()
        process.join(30)
        if process.is_alive():
            process.terminate()
            process.join(5)
            raise AssertionError("Graphiti rebuild stopped yielding or failed to finish")
        assert process.exitcode == 0, process.exitcode
    print(json.dumps({"event": "pass", "payload": {
        "inherited_facts_preserved_and_future_excluded": True,
        "cursor_restart_inside_ancestor": True,
        "rebuild_endpoint_captured_before_await": True,
        "success_and_failure_generation_fenced": True,
        "clear_and_cursor_reset_generation_fenced": True,
        "obsolete_queued_generation_rejected": True,
        "recall_generation_fenced": True,
        "recall_bound_to_existing_falkor_database": True,
        "embedding_space_has_independent_graph_and_cursor": True,
        "short_and_full_publication_barriers_not_complete": True,
        "blocked_rebuild_durably_deferred_without_starvation": True,
        "publication_advance_allows_complete_rebuild": True,
        "deadline_and_external_cancellation_bounded": True,
        "skipped_only_batches_yield": True,
        "failed_clear_requires_explicit_rebuild_after_restart": True,
    }}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
