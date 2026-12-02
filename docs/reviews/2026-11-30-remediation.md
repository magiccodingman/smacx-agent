# Reliability audit remediation and validation handoff

## Scope and review baseline

This branch implements the thirteen findings from the November 30, 2026 SMACX agent review, plus adjacent defects exposed while adding the regression coverage. The review baseline is main commit `4508649d185596a9c81cf1f847fe540bb2c7158a`. The pull request is [#87](https://github.com/magiccodingman/smacx-agent/pull/87), from `fix/audit-reliability-2026-11-30` into `main`.

The branch is intended for an independent reviewer and a subsequent real-game validation pass. No match, live deployment, merge, or production data migration is performed by this PR. The tests use temporary stores, controlled native replies, graph sinks, and HTTP clients. The complete Windows bridge is also cross-compiled.

## Finding dispositions

### Native execution: F01, F02, F03

**F01 — a cached native array row could select a different entity.** Native choice catalogs now issue private binding tokens that retain the original actor, target, transport, base, turn, active faction, session, and native terms. The MCP layer joins these bindings to the observed semantic identities before exposing executable choices. Native dispatch validates the original binding on the UI thread, and deferred execution validates it again before mutation. A reused or moved row cannot silently change the selected subject. Public semantic revisions continue to exclude hidden row churn.

A rejection because the binding is unavailable is deliberate. Installing only the Python change alongside an old bridge does not restore the original unsafe behavior. Upgrade the bridge and MCP together.

**F02 — nested retries could cross a turn or change the original selection.** The inner transport helper dispatches once. The single outer recovery path retains the original choice binding and selected turn; it cannot acquire a new turn's consent by refreshing the catalog. Native yielded/deferred paths check the captured identity before continuing. Terraforming revalidates after its native lock and network synchronization points. If part of an order may already have been submitted, an interrupted continuation reports an unknown outcome and retains the durable fence.

**F03 — string-shaped transport errors could throw during receipt handling.** Controller failures now have normalized, phase-aware error information. A connection failure proven to occur before dispatch differs from a timeout or disconnect after possible delivery. A session-scoped marker is written and synced before a native mutation is sent. An uncertain response leaves the marker in place across MCP process restarts and blocks another mutation until the outcome is reconciled or recovery establishes a new native session. Malformed marker contents remain blocking. A receipt is not silently turned into a successful no-op or a safe automatic retry.

Primary regression coverage:

- `native_action_binding_test.py` compiles and runs the production guard header and checks its native wiring.
- `mcp_action_boundary_regression_test.py` exercises actor reassignment, turn changes, retry budget, changed terms, disconnects, and lost receipts through the actual MCP implementation.
- `native_transport_outcome_test.py` covers transport phases and persistent fences across instances.
- Existing decision-frame, managed-action, opaque-choice, stale-revision, and semantic-reference suites remain in the combined runner.

The original wrong-row reproduction demonstrated an incorrect dispatch target. A disband confirmation dialog meant it did not establish a completed unintended deletion. The follow-up game test must inspect both the selected target and the eventual native effect.

### Checkpoint, host, roster, and backup lifecycle: F04, F05, F10

**F04 — host transfer could make a verified save unreachable.** A checkpoint keeps its original source host identity. Recovery verifies the saved bytes and materializes them atomically into the destination host's save location before publishing the load selection. Changing the current host no longer changes where the original checkpoint is read.

**F05 — a returning human could lack the AI capsule required by the old recovery path.** New checkpoints record the native restore roster. Recovery distinguishes a returning human from a continuously managed AI, verifies the native faction/layout evidence, and retains the exact capsule-identity requirement for managed AI. The fix does not fabricate AI memory for a human or relax the existing AI capsule checks.

**F10 — intentionally released retired volumes could break backup and archival.** Backup inventory distinguishes live or retained volumes from volumes deliberately released after retirement. Released retired volumes are excluded; a missing live volume still fails the backup. Final archival uses the same inventory rule.

Primary regression coverage:

- `checkpoint_transition_test.py` covers source-host preservation, destination bytes, returning-human restore, exact AI identity, failed-transition rollback, and operation-keyed replay.
- `retired_backup_test.py` covers mixed live/retired backup and archival, release markers, and missing live volumes.
- Existing checkpoint fallback, peer-consistency, slot-atomicity, AI-memory, and worker-lifecycle suites remain enabled.

### Durable maintenance: F11

Maintenance now resumes its recorded phase instead of always capturing another checkpoint. Checkpoint and recovery control calls carry an operation identifier so a lost response can be retried without repeating the native transition. The coordinator persists progress and retains a resumable state when the host shuts down.

A successful operation-owned checkpoint publishes a maintenance marker under the worker lifecycle lock. Harness startup checks that marker under the same lock, closing the gap where a supervisor could restart the AI while workers were being parked or reconfigured. Failed capture does not newly publish the marker. Successful recovery or completion clears it; unsuccessful maintenance remains stopped for repair.

For an operation already partway through maintenance before this upgrade, an untagged checkpoint is not silently adopted. Operations that require recovery fail early with operator-recovery guidance before changing configuration. Park and end operations can still finish their idempotent steps.

Primary regression coverage:

- `MaintenanceResumeTests` covers durable phase boundaries, control requests failing before and after a side effect, shutdown, and the old untagged-checkpoint boundary.
- `harness_maintenance_gate_test.py` forces a start/checkpoint lock interleaving and proves that delayed startup sees the committed marker.
- The positive Python checkpoint suite exercises repeated operation identifiers.

### Journal and Graphiti recovery: F06, F07, F08, F13

**F06 — restored branches could lose inherited memory.** Effective history walks each verified ancestor prefix, followed by the child events. Original event identifiers are preserved, including pagination that resumes inside an ancestor. A captured rebuild endpoint excludes later appends and the discarded future of the old branch. Tests assert that retained facts survive, not only that discarded facts disappear.

**F07 — a timeline change during an await could mix graph generations.** Each operation captures its destination timeline, graph namespace, cursor scope, episode identity, and rebuild endpoint. Cursor writes compare that timeline inside the store transaction. A reply arriving after another timeline becomes active is marked superseded and cannot advance the new timeline's cursor. Recall also discards a result that belongs to a generation superseded during the search.

**F08 — blocked rebuilds could spin or falsely complete.** Projection explicitly distinguishes progress, blocked, complete, superseded, and errors. A publication barrier remains pending even in a short batch. Workers persist deferred retries with a retry time and allow other eligible requests to run. Skipped-only batches yield to the event loop. Graph extraction and clearing are covered by an internal deadline, while external cancellation propagates. Retired namespaces are deleted only after explicit successful completion. Before a potentially destructive graph-clear await, a generation-checked durable cursor marker records that rebuilding is required. If the provider deletes data and then times out or throws, ordinary polling cannot mistake the old cursor for a complete graph. A successful explicit rebuild clears that quarantine and repopulates the namespace.

**F13 — cold child replay could trust corrupt inherited bytes.** Required ancestor prefixes are verified for payload/hash, scope, sequence, filename, and predecessor integrity while the relevant locks are held. An irrelevant discarded suffix does not block a valid restored branch. Fork creation uses the existing root exclusive lock to avoid ancestor/child lock inversion; ordinary append and replay retain shared root locking. Replay resolves its active timeline once before using the locked directory.

Primary regression coverage:

- `journal_ancestry_contract_test.py` covers nested ancestry, pagination after restart, required-prefix corruption, discarded suffixes, evidence lookup, locks, and bounded concurrent fork/append/replay. A separate process guard can stop a deadlock.
- `graphiti_recovery_boundary_test.py` covers generation changes across awaits, rebuild barriers, batch sizes, queue fairness, deadlines, cancellation, and skipped-only yielding. It also has an external process guard because an asyncio timeout cannot stop a non-yielding loop.
- Existing journal crash/idempotency, projection/worker, rollback-world, native-observation, publication-visibility, fair-play, and world-model suites remain enabled.

The graph tests use controlled sinks. They establish application-level fencing and scheduling behavior; the separate integration pass must verify the configured graph provider and network behavior.

### Portal authorization: F09

Custom cookie policy now composes with ASP.NET Identity security-stamp validation and principal refresh. Role changes, activation/deactivation, and password recovery update the relevant identity state and revoke current connections. Connection registration carries a generation so a connection created concurrently with revocation cannot remain valid by registering just afterward. Blazor circuit revalidation participates in account revocation.

The tests use independent authenticated clients and the real hub connection lifecycle to cover role removal, deactivation, password reset, new requests, and revocation. Full browser streaming and live proxy cancellation are still listed below for the independent pass.

### Provider context: F12

Pressure compaction now indexes the retained, copied conversation before rewriting tool arguments. It no longer mutates an earlier copy that will be discarded. Tests install the actual hook for default and zero-continuation modes, direct MCP and generic tool dispatch, and verify that older durable summaries compact while recent messages, tool pairing, and journal references survive. Failed or uncertain writes remain subject to the hard budget instead of being compacted as durable evidence.

The same review exposed a separate specialist-startup `NameError` caused by misplaced normalization code. Normalization now stays inside its compactor and processes every receipt; assistant reasoning handling also works when there are no tool rows.

Primary regression coverage: `harness_audit_regression_test.py`, plus the existing continuation, strict-prompt, runtime-context, terminal-receipt, and provider-liveness suites.

## Additional changes and measured optimization

- Native MINDCONTROL continuation handling accepts only the exact supported variants and rejects malformed prefixes.
- Hermes compression deferrals are communicated through a structured per-run, per-invocation signal. Model output or an old file cannot itself reset the run. Deferral time and count are bounded, and repeated polling does not renew the deadline. The normal no-progress budget remains meaningful.
- Microsoft ASP.NET Core and Entity Framework package pins move from 10.0.11 to 10.0.15, with SDK 10.0.115. The first hosted restore exposed advisory errors for the old packages. The newer servicing release restores successfully without suppressing NuGet security auditing. See the [official .NET 10.0.15 release](https://github.com/dotnet/core/blob/main/release-notes/10.0/10.0.15/10.0.15.md), [debugger advisory](https://github.com/advisories/GHSA-g27p-qf6j-c96c), and [SignalR advisory](https://github.com/advisories/GHSA-334f-vvp4-7g6p).
- A persistent Graphiti projector retains verified prefix-address indexes. The measured 250-event unchanged-head fixture performs **zero event JSON loads** on a warm poll; a single external append requires **two event JSON loads**. These are parsing counts for that fixture, not an end-to-end latency claim.
- Full replay uses detached cached states with an LRU limit of eight entries. Prefix-address caches are also bounded by entry count. Warm reuse assumes the journal's append-only immutable-file protocol; it is not continuous scanning for out-of-protocol in-place disk edits. Explicit verification, cold replay, and returned payload validation check required bytes.
- Compact world-tool guidance repairs a budget overrun already present on main. With MCP 2.0.0 and the test's deterministic proxy, the world schema decreases from 957 to 759, and the complete tool set from 8,387 to 8,189 against the unchanged 8,192 reserve. All 15 tools retain identical names, input schemas, and other runtime metadata; only the world description changes. These figures are schema-budget proxies, not live provider-token measurements.
- All 79 live native acceptance clients now forward the binding from their original catalog. The pure offline guard regression checks all 135 raw live command call sites, including stable identity checks when a unit selected from a prior observation acquires its catalog. Independent negative/positive probes explicitly obtain a separate catalog and compare all prior state, entities, and terms before proceeding. Intentional same-token duplicates remain negative tests. The shared helpers perform no transport or retry, and live game execution of those scripts remains part of the independent acceptance pass.
- The new CI workflow runs Python/JavaScript contracts, the .NET solution tests, the full Windows bridge build, and an exact source-fingerprint check. The Python runner bounds each script, preserves individual logs and a JSON summary, and prints failure tails directly in the CI log.

The larger directives feature in PR #82 is not merged wholesale into this branch. Its independent campaign-effectiveness evidence remains separate from these reliability repairs. Broad lock restructuring and unmeasured performance changes also remain separate experiments.

## Reproduce automated validation

Use Python 3.12, Node 24, a host C++ compiler, and the .NET SDK selected by `global.json`. Run in an isolated Python environment with assertions enabled:

```sh
python3 -m venv .venv-audit
.venv-audit/bin/python -m pip install 'mcp==2.0.0' 'httpx==0.28.1'
.venv-audit/bin/python -m compileall -q src harness worker scripts control_center
.venv-audit/bin/python scripts/audit_validation.py
dotnet restore Smacx.Agent.slnx
dotnet test Smacx.Agent.slnx --no-restore --logger trx
```

The runner selects 104 Python scripts and two JavaScript scripts, including 41 additional offline MCP suites and a pure acceptance-client guard regression identified during the native-protocol compatibility pass. A script's successful exit represents all its internal assertions, not one test case. Use `--only SCRIPT_NAME` repeatedly for focused diagnosis. Results default to `runtime/audit-validation/`.

The native CI job installs the i686 MinGW C++ compiler, CMake 3.31.10, and Ninja 1.13.2, then runs:

```sh
cmake -S bridge -B runtime/native-build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build runtime/native-build -j2
```

The engine fingerprint hashes the sorted `bridge/src/*.cpp` and `*.h` files as a manifest of basename and SHA-256. The registry must match the exact reviewed source. A successful build with an outdated registry is still a failing CI result.

## Validation record

The hardened implementation at `8f8c9a7d89a4a2af9fa79d689fdb8afdea17b70a` passed [run 46582782059](https://github.com/magiccodingman/smacx-agent/actions/runs/46582782059):

| Validation | Result |
| --- | --- |
| Python regression scripts | 62 passed |
| JavaScript regression scripts | 2 passed |
| Portal .NET tests | 223 passed, 0 failed, 0 skipped |
| Knowledge-service .NET tests | 9 passed, 0 failed, 0 skipped |
| Windows bridge cross-build | Passed |
| Exact engine-source fingerprint | Passed |

The verified engine fingerprint is `a99070e93ae3d2c4b91392a31f2342b11d4bad2f3279e9b158c7d27d13d670de`. The final PR checks also cover subsequent acceptance-script and fixture compatibility changes. The PR description identifies the most recent tested revision and its expanded script count.

The first combined run exposed a missing explicit HTTPX test dependency, a fixture missing the new native choice binding, and a C++ test include path that shadowed the system strings header. Those were corrected before the green run, preserving the production guard and test assertions.

An execution-service outage interrupted local work. Exact candidate files were preserved as GitHub blobs and round-trip checked, then validated in GitHub Actions. Some subsequent local attempts also used an incompatible preinstalled MCP version. The isolated hosted job with the pinned dependencies is the reproducible combined validation record; neither file equality nor those incompatible local attempts are counted as passing tests.

## Independent agent's real-system acceptance pass

1. **Install one coherent branch build.** Rebuild the bridge, MCP/control, harness, and portal components from the same revision. Confirm the runtime engine fingerprint matches the registry. Keep the reviewed main revision available for comparison.
2. **Exercise native identity races in a disposable save.** Capture a choice, then kill/reorder a different unit, move a target or transport, change base ownership, advance a turn, and restore a session before dispatch. Verify the original consent is either honored for the same entity and turn or rejected without touching a replacement row. Include deferred movement, terraforming, disembarkation, popup continuations, and end turn.
3. **Cut command transport after possible delivery.** Restart the MCP process and confirm the uncertain-outcome marker still prevents duplicate mutation. Reconcile the save/receipt, then exercise recovery into a new native session. Also verify a proven connection failure before dispatch does not consume the native action as uncertain.
4. **Run checkpoint/roster transitions.** Transfer the host, delegate a human to AI and return control, remove/rejoin a player, and recover with exact AI capsules. Compare save hashes, native faction layout, active roster, journal timeline, and memory after each transition.
5. **Crash maintenance at each durable boundary.** Test before and after checkpoint, park, configuration update, and recovery, including a response lost after the control service committed. Verify that no second AI run starts during maintenance and that failure leaves an understandable recoverable state.
6. **Use the configured graph provider.** Restore a branch with multiple ancestors and known retained/discarded facts. Delay extraction and clear operations across timeline changes, apply publication barriers, and restart the worker. Verify retained recall, absence of discarded future facts, bounded retry behavior, and eventual successful rebuild.
7. **Use two real browser sessions.** Remove a role, deactivate an account, and complete password recovery while another session has a hub, Blazor circuit, and game stream open. Verify new requests and existing connections are revoked and a concurrently connecting session cannot survive.
8. **Exercise actual Hermes compression.** Run both sovereign and specialist startup with long histories, a real compression deferral, unavailable runtime context, failed writes, and provider transport interruption. Confirm bounded recovery, correct context retention, and a persistent no-progress budget.
9. **Run a sustained disposable campaign.** Compare duplicate-action counts, stalled-run incidents, checkpoint success, recovery time, warm projection work, and memory continuity. Keep workload and provider settings comparable; the parsing-count improvement above is not a campaign throughput benchmark.

## Upgrade and review boundaries

New returning-human recovery needs the newly captured native roster. Older checkpoints keep the strict legacy capsule checks. Already-progressed legacy maintenance operations without an operation-owned checkpoint require explicit operator recovery; the branch rejects them before further reconfiguration. Unknown native outcomes also require reconciliation or recovery, rather than deleting their marker and assuming no action happened.

The main remaining acceptance question is behavior under the real game, container runtime, browser streams, Hermes installation, and graph provider together. The PR supplies deterministic regressions and build evidence so that pass can focus on those integration boundaries.
