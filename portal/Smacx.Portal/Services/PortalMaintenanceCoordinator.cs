using System.Text.Json;
using Microsoft.AspNetCore.SignalR;
using Microsoft.EntityFrameworkCore;
using Smacx.Portal.Data;
using Smacx.Portal.Hubs;

namespace Smacx.Portal.Services;

/// <summary>
/// Executes approved disruptive operations as resumable, visible workflows.
/// The native control plane remains the authority for quiescence, saves, and
/// worker lifetimes; approval alone can never bypass those gates.
/// </summary>
public sealed class PortalMaintenanceCoordinator(
    IServiceScopeFactory scopes,
    IHubContext<LobbyHub> hub,
    ILogger<PortalMaintenanceCoordinator> logger) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        using var timer = new PeriodicTimer(TimeSpan.FromSeconds(2));
        do
        {
            try { await ProcessOneAsync(stoppingToken); }
            catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested) { break; }
            catch (Exception exception) { logger.LogError(exception, "Managed maintenance cycle failed"); }
        } while (await timer.WaitForNextTickAsync(stoppingToken));
    }

    internal async Task ProcessOneAsync(CancellationToken cancellationToken)
    {
        await using var scope = scopes.CreateAsyncScope();
        var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
        var control = scope.ServiceProvider.GetRequiredService<ControlPlaneClient>();
        if (await ProcessCapabilityRecoveryAsync(database, control, cancellationToken))
            return;
        if (await ProcessDirectParkAsync(database, control, cancellationToken))
            return;
        // Rotate among approved work by its last attempt time.  A match that is
        // waiting for a human/native safe boundary must never starve approved
        // maintenance for every other match on the server.
        var proposal = await database.PortalGovernanceProposals
            .Where(item => item.Status == "approved")
            .OrderBy(item => database.PortalMaintenanceOperations
                .Where(operation => operation.ProposalId == item.ProposalId)
                .Select(operation => (DateTimeOffset?)operation.UpdatedAt)
                .FirstOrDefault())
            .ThenBy(item => item.ResolvedAt)
            .FirstOrDefaultAsync(cancellationToken);
        if (proposal is null) return;
        if (proposal.Kind == "waive_resolution_cooldown")
        {
            proposal.Status = "executed";
            database.PortalMatchEvents.Add(new PortalMatchEvent
            {
                MatchId = proposal.MatchId, EventType = "resolution_cooldown_waived",
                Summary = "Players approved another native resolution request.",
            });
            await database.SaveChangesAsync(cancellationToken);
            await NotifyAsync(proposal.MatchId, cancellationToken);
            return;
        }
        var operation = await database.PortalMaintenanceOperations.SingleOrDefaultAsync(
            item => item.ProposalId == proposal.ProposalId, cancellationToken);
        if (operation is null)
        {
            operation = new PortalMaintenanceOperation
            {
                ProposalId = proposal.ProposalId, MatchId = proposal.MatchId,
                Kind = proposal.Kind, PayloadJson = proposal.PayloadJson,
                Summary = "Waiting for a stable native checkpoint.", TotalSteps = 6,
            };
            database.PortalMaintenanceOperations.Add(operation);
            await database.SaveChangesAsync(cancellationToken);
        }
        // Reconcile durable terminal work if a previous process stopped after
        // committing the operation but before updating the proposal row.
        if (operation.Status is "completed" or "failed")
        {
            proposal.Status = operation.Status == "completed" ? "executed" : "failed";
            await database.SaveChangesAsync(cancellationToken);
            return;
        }
        try
        {
            if (operation.CompletedSteps >= 2 &&
                proposal.Kind is "native_resolution_change" or "continue_without_player" or
                    "reclaim_player_seat" or "transfer_host")
            {
                var paired = await database.PortalStableCheckpoints.AsNoTracking()
                    .AnyAsync(item => item.OperationId == operation.OperationId &&
                        item.Stability == "paired_operation_verified", cancellationToken);
                if (!paired)
                    throw new InvalidOperationException(
                        "legacy_maintenance_checkpoint_requires_operator_recovery: This interrupted operation predates checkpoint correlation. Recover the parked campaign with its previous roster, then submit the change again.");
            }
            operation.Status = "running";
            // CompletedSteps is the durable boundary. Write the phase before a
            // control request; replay only that idempotent step after restart.
            if (operation.CompletedSteps < 2)
            {
                await StepAsync(database, operation, "quiescing_native_peers",
                    "Waiting for all managed peers and native packets to become stable.", 0,
                    cancellationToken);
                using var checkpointDocument = await control.PostRawAsync(
                    $"api/v1/matches/{proposal.MatchId}/checkpoint",
                    new { slot = "control_recovery", operation_id = operation.OperationId }, cancellationToken);
                var checkpoint = checkpointDocument.RootElement.GetProperty("checkpoint");
                operation.StableTurn = checkpoint.TryGetProperty("turn", out var turn) &&
                    turn.ValueKind == JsonValueKind.Number ? turn.GetInt32() : null;
                operation.StableYear = checkpoint.TryGetProperty("year", out var year) &&
                    year.ValueKind == JsonValueKind.Number ? year.GetInt32() : null;
                if (!await database.PortalStableCheckpoints.AnyAsync(
                        item => item.OperationId == operation.OperationId, cancellationToken))
                    database.PortalStableCheckpoints.Add(new PortalStableCheckpoint
                    {
                        CheckpointId = checkpoint.GetProperty("checkpoint_id").GetString()!,
                        MatchId = proposal.MatchId, OperationId = operation.OperationId,
                        Slot = checkpoint.GetProperty("slot").GetString() ?? "control_recovery",
                        Sha256 = checkpoint.GetProperty("native_save_sha256").GetString(),
                        Bytes = checkpoint.GetProperty("native_save_bytes").GetInt64(),
                        Turn = operation.StableTurn, Year = operation.StableYear,
                        SeatMapJson = "[]", Stability = "paired_operation_verified",
                    });
                await StepAsync(database, operation, "checkpoint_verified",
                    $"Stable checkpoint captured at turn {operation.StableTurn?.ToString() ?? "?"}.", 2,
                    cancellationToken);
            }
            if (operation.CompletedSteps < 3)
            {
                var parkingMatch = await database.PortalMatches.SingleAsync(
                    item => item.MatchId == proposal.MatchId, cancellationToken);
                parkingMatch.Status = "parking";
                parkingMatch.UpdatedAt = DateTimeOffset.UtcNow;
                await StepAsync(database, operation, "parking_workers",
                    "Stopping autonomous callers and parking the checkpointed workers.", 2,
                    cancellationToken);
                await StopHarnessRunsAsync(control, proposal.MatchId, cancellationToken);
                using (await control.PostRawAsync(
                    $"api/v1/matches/{proposal.MatchId}/park", new { }, cancellationToken)) { }
                await StepAsync(database, operation, "workers_parked",
                    "Every managed game worker is parked at the paired checkpoint.", 3,
                    cancellationToken);
            }
            var kind = proposal.Kind;
            if (kind == "park_match")
            {
                await CompleteAsync(database, proposal, operation, "parked",
                    "The match is safely parked and ready to resume later.", cancellationToken);
                return;
            }
            if (kind == "end_match")
            {
                await StepAsync(database, operation, "completing_match",
                    "Sealing the campaign and releasing completed worker storage.", 4, cancellationToken);
                using (await control.PostRawAsync(
                    $"api/v1/matches/{proposal.MatchId}/complete", new { }, cancellationToken)) { }
                await CompleteAsync(database, proposal, operation, "completed",
                    "The match ended after its final stable checkpoint.", cancellationToken);
                return;
            }
            if (kind is not ("native_resolution_change" or "continue_without_player" or
                    "reclaim_player_seat" or "transfer_host"))
                throw new InvalidOperationException("unsupported_maintenance_operation");
            if (operation.CompletedSteps < 4)
            {
                await StepAsync(database, operation, "applying_configuration",
                    "Applying the approved configuration to the parked campaign.", 3, cancellationToken);
                string phase;
                if (kind == "native_resolution_change")
                {
                    using var payload = JsonDocument.Parse(proposal.PayloadJson);
                    var profileId = payload.RootElement.GetProperty("profileId").GetString()!;
                    using (await control.PostRawAsync(
                        $"api/v1/matches/{proposal.MatchId}/resolution",
                        new { profile_id = profileId }, cancellationToken)) { }
                    phase = "resolution_applied";
                }
                else if (kind == "transfer_host")
                {
                    using (await control.PostRawAsync(
                        $"api/v1/matches/{proposal.MatchId}/host-seat",
                        new { seat_index = SeatIndex(proposal.PayloadJson) }, cancellationToken)) { }
                    phase = "host_selected";
                }
                else
                {
                    using (await control.PostRawAsync(
                        $"api/v1/matches/{proposal.MatchId}/seat-controller",
                        new { seat_index = SeatIndex(proposal.PayloadJson),
                            delegated = kind == "continue_without_player" }, cancellationToken)) { }
                    phase = kind == "continue_without_player" ? "temporary_controller_applied" : "player_controller_restored";
                }
                await StepAsync(database, operation, phase,
                    "The approved configuration is ready for checkpoint recovery.", 4, cancellationToken);
            }
            await StepAsync(database, operation, "recovering_workers",
                "Recovering every managed seat from this operation's paired checkpoint.", 4, cancellationToken);
            using (await control.PostRawAsync(
                $"api/v1/matches/{proposal.MatchId}/recover",
                new { operation_id = operation.OperationId }, cancellationToken)) { }
            // Publish the portal roster only after native recovery succeeds.
            if (kind is "continue_without_player" or "reclaim_player_seat")
            {
                var index = SeatIndex(proposal.PayloadJson);
                var seat = await database.PortalLobbySeats.SingleAsync(item =>
                    item.MatchId == proposal.MatchId && item.SeatIndex == index, cancellationToken);
                var delegated = kind == "continue_without_player";
                seat.DelegationStatus = delegated ? "active" : "none";
                seat.TemporaryControllerKind = delegated ? "native_ai" : "none";
                seat.DelegatedAt = delegated ? DateTimeOffset.UtcNow : null;
                seat.ConnectionState = delegated ? "delegated" : "awaiting_browser";
            }
            else if (kind == "transfer_host")
            {
                var index = SeatIndex(proposal.PayloadJson);
                var seats = await database.PortalLobbySeats.Where(item =>
                    item.MatchId == proposal.MatchId).ToArrayAsync(cancellationToken);
                foreach (var seat in seats) seat.IsManagedHost = seat.SeatIndex == index;
            }
            await CompleteAsync(database, proposal, operation, "running",
                "The approved change completed and every managed seat recovered from the stable checkpoint.",
                cancellationToken);
        }
        catch (ControlPlaneException exception) when (operation.CompletedSteps < 2 && IsSafeBoundaryWait(exception))
        {
            operation.Status = "queued";
            operation.Phase = "waiting_for_safe_boundary";
            operation.Summary = "Waiting for the current native interaction and all peers to settle before saving.";
            operation.UpdatedAt = DateTimeOffset.UtcNow;
            await database.SaveChangesAsync(CancellationToken.None);
            await NotifyAsync(proposal.MatchId, CancellationToken.None);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            // Shutdown is an interruption, not a failed native operation.
            throw;
        }
        catch (Exception exception) when (exception is OperationCanceledException ||
            exception is ControlPlaneException controlFailure &&
                (controlFailure.Code is "control_unavailable" or "invalid_control_response" ||
                 IsTransientLifecycleConflict(controlFailure)))
        {
            operation.Status = "queued";
            operation.Summary = "The control response was interrupted. The recorded maintenance phase will resume automatically.";
            operation.UpdatedAt = DateTimeOffset.UtcNow;
            await database.SaveChangesAsync(CancellationToken.None);
            await NotifyAsync(proposal.MatchId, CancellationToken.None);
        }
        catch (Exception exception)
        {
            if (operation.Status == "completed") return;
            operation.Status = "failed"; operation.Phase = "failed";
            operation.Summary = $"Maintenance stopped safely: {exception.Message}"[..Math.Min(
                2000, $"Maintenance stopped safely: {exception.Message}".Length)];
            operation.CanCancel = false; operation.CompletedAt = DateTimeOffset.UtcNow;
            operation.UpdatedAt = DateTimeOffset.UtcNow;
            proposal.Status = "failed";
            var match = await database.PortalMatches.SingleAsync(
                item => item.MatchId == proposal.MatchId, CancellationToken.None);
            match.Status = "error"; match.LastError = operation.Summary;
            match.UpdatedAt = DateTimeOffset.UtcNow;
            await database.SaveChangesAsync(CancellationToken.None);
            await NotifyAsync(proposal.MatchId, CancellationToken.None);
        }
    }

    private async Task<bool> ProcessDirectParkAsync(
        ApplicationDbContext database, ControlPlaneClient control,
        CancellationToken stoppingToken)
    {
        var operation = await database.PortalMaintenanceOperations
            .Where(item => item.Kind == "direct_park" &&
                (item.Status == "queued" || item.Status == "running"))
            .OrderBy(item => item.UpdatedAt)
            .FirstOrDefaultAsync(stoppingToken);
        if (operation is null) return false;

        var match = await database.PortalMatches.SingleOrDefaultAsync(
            item => item.MatchId == operation.MatchId, stoppingToken);
        if (match is null)
        {
            operation.Status = "failed";
            operation.Phase = "failed";
            operation.Summary = "Parking stopped because the campaign no longer exists.";
            operation.CompletedAt = DateTimeOffset.UtcNow;
            operation.UpdatedAt = DateTimeOffset.UtcNow;
            await database.SaveChangesAsync(stoppingToken);
            return true;
        }

        try
        {
            operation.Status = "running";
            match.Status = "parking";
            match.LastError = null;
            match.UpdatedAt = DateTimeOffset.UtcNow;
            await StepAsync(database, operation, "waiting_for_safe_boundary",
                "Waiting for the native game to reach a stable save boundary.", 0,
                stoppingToken);

            var slot = "control_recovery";
            try
            {
                using var payload = JsonDocument.Parse(operation.PayloadJson);
                if (payload.RootElement.TryGetProperty("slot", out var configured) &&
                    configured.ValueKind == JsonValueKind.String &&
                    !string.IsNullOrWhiteSpace(configured.GetString()))
                    slot = configured.GetString()!;
            }
            catch (JsonException)
            {
                // Old or manually repaired rows safely use the recovery slot.
            }

            using var checkpointDocument = await control.PostRawAsync(
                $"api/v1/matches/{operation.MatchId}/checkpoint",
                new { slot }, stoppingToken);
            var checkpoint = checkpointDocument.RootElement.GetProperty("checkpoint");
            operation.StableTurn = checkpoint.TryGetProperty("turn", out var turn) &&
                turn.ValueKind == JsonValueKind.Number ? turn.GetInt32() : null;
            operation.StableYear = checkpoint.TryGetProperty("year", out var year) &&
                year.ValueKind == JsonValueKind.Number ? year.GetInt32() : null;
            if (!await database.PortalStableCheckpoints.AnyAsync(
                    item => item.OperationId == operation.OperationId, stoppingToken))
            {
                database.PortalStableCheckpoints.Add(new PortalStableCheckpoint
                {
                    MatchId = operation.MatchId,
                    OperationId = operation.OperationId,
                    Slot = checkpoint.GetProperty("slot").GetString() ?? slot,
                    Turn = operation.StableTurn,
                    Year = operation.StableYear,
                    SeatMapJson = "[]",
                    Stability = "three_sample_verified",
                });
            }
            await StepAsync(database, operation, "checkpoint_verified",
                $"Stable checkpoint captured at turn {operation.StableTurn?.ToString() ?? "?"}.",
                1, stoppingToken);

            await StopHarnessRunsAsync(control, operation.MatchId, stoppingToken);
            await StepAsync(database, operation, "autonomous_players_stopped",
                "Every autonomous player is stopped; parking the native workers.", 2,
                stoppingToken);
            using (await control.PostRawAsync(
                $"api/v1/matches/{operation.MatchId}/park", new { }, stoppingToken)) { }
            await CompleteDirectParkAsync(database, match, operation,
                "The match is safely parked and ready to resume later.", stoppingToken);
        }
        catch (ControlPlaneException exception) when (IsSafeBoundaryWait(exception))
        {
            operation.Status = "queued";
            operation.Phase = "waiting_for_safe_boundary";
            operation.Summary = "Waiting for the current native interaction to settle before saving.";
            operation.UpdatedAt = DateTimeOffset.UtcNow;
            match.Status = "parking";
            match.UpdatedAt = DateTimeOffset.UtcNow;
            await database.SaveChangesAsync(CancellationToken.None);
            await NotifyAsync(operation.MatchId, CancellationToken.None);
        }
        catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
        {
            // The durable running row is resumed after process restart.
            throw;
        }
        catch (Exception exception)
        {
            // A control request may have committed after its HTTP connection
            // changed.  Native truth wins over transport ambiguity.
            try
            {
                var native = await control.GetMatchAsync(
                    operation.MatchId, CancellationToken.None);
                if (native.Match.Status == "parked")
                {
                    await CompleteDirectParkAsync(database, match, operation,
                        "Parking completed and was reconciled after the portal connection changed.",
                        CancellationToken.None);
                    return true;
                }
            }
            catch (Exception reconciliationException)
            {
                logger.LogDebug(reconciliationException,
                    "Native park reconciliation deferred for {MatchId}", operation.MatchId);
            }

            if (IsTransientLifecycleConflict(exception))
            {
                operation.Status = "queued";
                operation.Phase = "waiting_for_runtime_cleanup";
                operation.Summary = "A previous runtime cleanup is still finishing. Parking will retry automatically.";
                operation.UpdatedAt = DateTimeOffset.UtcNow;
                match.Status = "parking";
                match.UpdatedAt = DateTimeOffset.UtcNow;
            }
            else
            {
                var detail = $"Parking stopped safely: {exception.Message}";
                operation.Status = "failed";
                operation.Phase = "operator_review";
                operation.Summary = detail[..Math.Min(detail.Length, 2000)];
                operation.CompletedAt = DateTimeOffset.UtcNow;
                operation.UpdatedAt = DateTimeOffset.UtcNow;
                operation.CanCancel = false;
                match.Status = "error";
                match.LastError = operation.Summary;
                match.UpdatedAt = DateTimeOffset.UtcNow;
                database.PortalMatchEvents.Add(new PortalMatchEvent
                {
                    MatchId = operation.MatchId,
                    EventType = "park_failed",
                    Summary = operation.Summary,
                });
            }
            await database.SaveChangesAsync(CancellationToken.None);
            await NotifyAsync(operation.MatchId, CancellationToken.None);
        }
        return true;
    }

    private async Task CompleteDirectParkAsync(
        ApplicationDbContext database, PortalMatchProfile match,
        PortalMaintenanceOperation operation, string summary,
        CancellationToken cancellationToken)
    {
        operation.Status = "completed";
        operation.Phase = "complete";
        operation.Summary = summary;
        operation.CompletedSteps = operation.TotalSteps;
        operation.CanCancel = false;
        operation.CompletedAt = DateTimeOffset.UtcNow;
        operation.UpdatedAt = DateTimeOffset.UtcNow;
        match.Status = "parked";
        match.LastError = null;
        match.UpdatedAt = DateTimeOffset.UtcNow;
        var managedSeats = await database.PortalLobbySeats
            .Where(item => item.MatchId == operation.MatchId &&
                item.ControlInstanceId != null)
            .ToArrayAsync(cancellationToken);
        foreach (var seat in managedSeats)
        {
            seat.ConnectionState = "worker_stopped";
            seat.UpdatedAt = DateTimeOffset.UtcNow;
        }
        if (!await database.PortalMatchEvents.AnyAsync(item =>
                item.MatchId == operation.MatchId && item.EventType == "park" &&
                item.DetailsJson.Contains(operation.OperationId), cancellationToken))
        {
            database.PortalMatchEvents.Add(new PortalMatchEvent
            {
                MatchId = operation.MatchId,
                EventType = "park",
                Summary = summary,
                DetailsJson = JsonSerializer.Serialize(new { operation.OperationId }),
            });
        }
        await database.SaveChangesAsync(cancellationToken);
        await NotifyAsync(operation.MatchId, cancellationToken);
    }

    private async Task<bool> ProcessCapabilityRecoveryAsync(
        ApplicationDbContext database, ControlPlaneClient control,
        CancellationToken stoppingToken)
    {
        var operation = await database.PortalMaintenanceOperations
            .Where(item => item.Kind == "capability_recovery" &&
                (item.Status == "queued" || item.Status == "running"))
            .OrderBy(item => item.UpdatedAt)
            .FirstOrDefaultAsync(stoppingToken);
        if (operation is null) return false;

        var match = await database.PortalMatches.SingleOrDefaultAsync(
            item => item.MatchId == operation.MatchId, stoppingToken);
        if (match is null)
        {
            operation.Status = "failed";
            operation.Phase = "failed";
            operation.Summary = "Recovery stopped because the campaign no longer exists.";
            operation.CompletedAt = DateTimeOffset.UtcNow;
            operation.UpdatedAt = DateTimeOffset.UtcNow;
            await database.SaveChangesAsync(stoppingToken);
            return true;
        }

        if (operation.Phase == "restarting_sovereigns")
        {
            if (!await AllManagedSovereignsRunningAsync(
                    database, control, operation.MatchId, stoppingToken))
                return true;
            operation.Status = "completed";
            operation.Phase = "complete";
            operation.Summary = "Recovery completed. Every managed AI is running on the restored checkpoint.";
            operation.CompletedSteps = operation.TotalSteps;
            operation.CanCancel = false;
            operation.CompletedAt = DateTimeOffset.UtcNow;
            operation.UpdatedAt = DateTimeOffset.UtcNow;
            match.Status = "running";
            match.LastError = null;
            match.UpdatedAt = DateTimeOffset.UtcNow;
            database.PortalMatchEvents.Add(new PortalMatchEvent
            {
                MatchId = operation.MatchId,
                EventType = "incident_retry",
                Summary = "The paired checkpoint was restored and every managed AI restarted successfully.",
                DetailsJson = JsonSerializer.Serialize(new { operation.OperationId }),
            });
            await database.SaveChangesAsync(stoppingToken);
            await NotifyAsync(operation.MatchId, stoppingToken);
            return true;
        }

        try
        {
            using var payload = JsonDocument.Parse(operation.PayloadJson);
            var incidentId = payload.RootElement.GetProperty("incidentId").GetString();
            var incidentKind = payload.RootElement.TryGetProperty(
                "incidentKind", out var kind) ? kind.GetString() : null;
            var recompileDoctrine = payload.RootElement.TryGetProperty(
                "recompileDoctrine", out var recompile) && recompile.GetBoolean();
            if (string.IsNullOrWhiteSpace(incidentId))
                throw new InvalidOperationException("The queued recovery has no incident identifier.");
            if (!recompileDoctrine)
                throw new InvalidOperationException(
                    "Explicit gameplay-doctrine recompilation approval is missing.");

            operation.Status = "running";
            match.Status = "recovering";
            match.LastError = null;
            match.UpdatedAt = DateTimeOffset.UtcNow;
            await StepAsync(database, operation, "stopping_autonomous_player",
                "Stopping the paused autonomous player before rebuilding its native runtime.",
                1, stoppingToken);
            await StopHarnessRunsAsync(control, operation.MatchId, stoppingToken);

            await StepAsync(database, operation, "rebuilding_current_runtime",
                "Rebuilding the game worker, semantic bridge, and MCP from the current images, then restoring the paired checkpoint.",
                2, stoppingToken);
            var recoveryPath = string.Equals(incidentKind, "operator_pause",
                StringComparison.Ordinal)
                ? $"api/v1/matches/{operation.MatchId}/operator/resume"
                : $"api/v1/matches/{operation.MatchId}/retry-after-update";
            using (await control.PostRawAsync(
                recoveryPath, new { incident_id = incidentId }, stoppingToken)) { }

            await StepAsync(database, operation, "native_checkpoint_restored",
                "The current native runtime is healthy and the paired checkpoint is restored.",
                4, stoppingToken);
            operation.Status = "running";
            operation.Phase = "restarting_sovereigns";
            operation.Summary = "The checkpoint is restored. Recompiling doctrine and starting every managed AI.";
            operation.CompletedSteps = 4;
            operation.UpdatedAt = DateTimeOffset.UtcNow;
            match.Status = "running";
            match.LastError = null;
            match.UpdatedAt = DateTimeOffset.UtcNow;
            await database.SaveChangesAsync(stoppingToken);
            await NotifyAsync(operation.MatchId, stoppingToken);
        }
        catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested)
        {
            // Leave the row running. On process restart the same idempotent
            // control operation is resumed or reconciled against native truth.
            throw;
        }
        catch (Exception exception)
        {
            // The Python request may have finished after an HTTP disconnect.
            // Reconcile native truth before ever presenting a failed recovery.
            try
            {
                var native = await control.GetMatchAsync(operation.MatchId, CancellationToken.None);
                var incident = await control.GetActiveCapabilityIncidentAsync(
                    operation.MatchId, CancellationToken.None);
                if (native.Match.Status == "running" && incident is null)
                {
                    operation.Status = "running";
                    operation.Phase = "restarting_sovereigns";
                    operation.Summary = "The checkpoint restore completed despite a portal connection change. Restarting every managed AI.";
                    operation.CompletedSteps = 4;
                    operation.UpdatedAt = DateTimeOffset.UtcNow;
                    match.Status = "running";
                    match.LastError = null;
                    match.UpdatedAt = DateTimeOffset.UtcNow;
                    await database.SaveChangesAsync(CancellationToken.None);
                    await NotifyAsync(operation.MatchId, CancellationToken.None);
                    return true;
                }
            }
            catch (Exception reconciliationException)
            {
                logger.LogDebug(reconciliationException,
                    "Native recovery reconciliation deferred for {MatchId}", operation.MatchId);
            }

            if (IsTransientLifecycleConflict(exception))
            {
                operation.Status = "queued";
                operation.Phase = "waiting_for_runtime_cleanup";
                operation.Summary = "A previous container cleanup is still finishing. Recovery will retry automatically.";
                operation.UpdatedAt = DateTimeOffset.UtcNow;
                match.Status = "recovering";
                match.UpdatedAt = DateTimeOffset.UtcNow;
            }
            else
            {
                var detail = $"Recovery stopped safely: {exception.Message}";
                operation.Status = "failed";
                operation.Phase = "operator_review";
                operation.Summary = detail[..Math.Min(detail.Length, 2000)];
                operation.CompletedAt = DateTimeOffset.UtcNow;
                operation.UpdatedAt = DateTimeOffset.UtcNow;
                operation.CanCancel = false;
                match.Status = "error";
                match.LastError = operation.Summary;
                match.UpdatedAt = DateTimeOffset.UtcNow;
                database.PortalMatchEvents.Add(new PortalMatchEvent
                {
                    MatchId = operation.MatchId,
                    EventType = "incident_retry_failed",
                    Summary = operation.Summary,
                });
            }
            await database.SaveChangesAsync(CancellationToken.None);
            await NotifyAsync(operation.MatchId, CancellationToken.None);
        }
        return true;
    }

    private static async Task<bool> AllManagedSovereignsRunningAsync(
        ApplicationDbContext database, ControlPlaneClient control, string matchId,
        CancellationToken cancellationToken)
    {
        var instanceIds = await database.PortalLobbySeats.AsNoTracking()
            .Where(item => item.MatchId == matchId &&
                item.ControllerKind == "agent" && item.ControlInstanceId != null)
            .Select(item => item.ControlInstanceId!)
            .ToArrayAsync(cancellationToken);
        if (instanceIds.Length == 0) return true;
        using var document = await control.GetRawAsync("api/v1/harness-runs", cancellationToken);
        var running = document.RootElement.GetProperty("harness_runs").EnumerateArray()
            .Where(item => item.GetProperty("match_id").GetString() == matchId &&
                item.GetProperty("status").GetString() == "running")
            .Select(item => item.GetProperty("instance_id").GetString())
            .Where(item => item is not null)
            .ToHashSet(StringComparer.Ordinal);
        return instanceIds.All(running.Contains);
    }

    internal static bool IsTransientLifecycleConflict(Exception exception)
    {
        var code = exception is ControlPlaneException controlException
            ? controlException.Code : string.Empty;
        var text = $"{code} {exception.Message}";
        return text.Contains("docker_http_409", StringComparison.OrdinalIgnoreCase) ||
            text.Contains("already in progress", StringComparison.OrdinalIgnoreCase) ||
            text.Contains("removal of container", StringComparison.OrdinalIgnoreCase);
    }

    private static int SeatIndex(string payloadJson)
    {
        using var payload = JsonDocument.Parse(payloadJson);
        return payload.RootElement.GetProperty("seatIndex").GetInt32();
    }

    private static bool IsSafeBoundaryWait(ControlPlaneException exception) =>
        SafeBoundaryCode(exception.Code) || SafeBoundaryCode(exception.Message);

    private static bool SafeBoundaryCode(string value) =>
        value.Contains("checkpoint_waiting_for_quiescence", StringComparison.OrdinalIgnoreCase) ||
        value.Contains("checkpoint_waiting_for_human_interaction", StringComparison.OrdinalIgnoreCase) ||
        value.Contains("checkpoint_peers_not_synchronized", StringComparison.OrdinalIgnoreCase) ||
        value.Contains("checkpoint_state_changed_during_quiescence", StringComparison.OrdinalIgnoreCase) ||
        value.Contains("native_checkpoint_not_currently_legal", StringComparison.OrdinalIgnoreCase) ||
        value.Contains("game_worker_bridge_unavailable", StringComparison.OrdinalIgnoreCase);

    private async Task CompleteAsync(
        ApplicationDbContext database, PortalGovernanceProposal proposal,
        PortalMaintenanceOperation operation, string matchStatus, string summary,
        CancellationToken cancellationToken)
    {
        operation.Status = "completed"; operation.Phase = "complete";
        operation.Summary = summary; operation.CompletedSteps = operation.TotalSteps;
        operation.CanCancel = false; operation.CompletedAt = DateTimeOffset.UtcNow;
        operation.UpdatedAt = DateTimeOffset.UtcNow; proposal.Status = "executed";
        var match = await database.PortalMatches.SingleAsync(
            item => item.MatchId == proposal.MatchId, cancellationToken);
        match.Status = matchStatus; match.LastError = null; match.UpdatedAt = DateTimeOffset.UtcNow;
        if (matchStatus is "parked" or "completed")
        {
            var managedSeats = await database.PortalLobbySeats
                .Where(item => item.MatchId == proposal.MatchId && item.ControlInstanceId != null)
                .ToArrayAsync(cancellationToken);
            foreach (var seat in managedSeats)
            {
                seat.ConnectionState = matchStatus == "completed" ? "retired" : "worker_stopped";
                seat.UpdatedAt = DateTimeOffset.UtcNow;
            }
        }
        if (matchStatus == "completed") match.IsListed = false;
        database.PortalMatchEvents.Add(new PortalMatchEvent
        {
            MatchId = proposal.MatchId, EventType = "maintenance_completed", Summary = summary,
            DetailsJson = JsonSerializer.Serialize(new { operation.OperationId, operation.Kind }),
        });
        await database.SaveChangesAsync(cancellationToken);
        await NotifyAsync(proposal.MatchId, cancellationToken);
    }

    private async Task StepAsync(
        ApplicationDbContext database, PortalMaintenanceOperation operation,
        string phase, string summary, int completed, CancellationToken cancellationToken)
    {
        operation.Phase = phase; operation.Summary = summary;
        operation.CompletedSteps = completed; operation.UpdatedAt = DateTimeOffset.UtcNow;
        await database.SaveChangesAsync(cancellationToken);
        await NotifyAsync(operation.MatchId, cancellationToken);
    }

    private static async Task StopHarnessRunsAsync(
        ControlPlaneClient control, string matchId, CancellationToken cancellationToken)
    {
        using var document = await control.GetRawAsync("api/v1/harness-runs", cancellationToken);
        var ids = document.RootElement.GetProperty("harness_runs").EnumerateArray()
            .Where(item => item.GetProperty("match_id").GetString() == matchId &&
                item.GetProperty("status").GetString() is "queued" or "starting" or
                    "running" or "restarting")
            .Select(item => item.GetProperty("run_id").GetString()).Where(item => item is not null)
            .ToArray();
        foreach (var id in ids)
        {
            try
            {
                using (await control.PostRawAsync(
                    $"api/v1/harness-runs/{Uri.EscapeDataString(id!)}/stop", new { },
                    cancellationToken)) { }
            }
            catch (ControlPlaneException exception) when (
                exception.Code == "control_unavailable")
            {
                // A Docker stop can commit just before the small control
                // server's HTTP response is lost. Reconcile from durable run
                // state rather than treating an ambiguous transport failure as
                // proof that the sovereign is still running. The operation is
                // idempotent; any still-active run keeps parking failed closed.
                using var reconciliation = await control.GetRawAsync(
                    "api/v1/harness-runs", cancellationToken);
                var stillActive = HasActiveHarnessRun(
                    reconciliation.RootElement, id!);
                if (stillActive)
                    throw;
            }
        }
    }

    internal static bool HasActiveHarnessRun(JsonElement root, string runId) =>
        root.GetProperty("harness_runs").EnumerateArray().Any(item =>
            item.GetProperty("run_id").GetString() == runId &&
            item.GetProperty("status").GetString() is "queued" or
                "starting" or "running" or "restarting");

    private Task NotifyAsync(string matchId, CancellationToken cancellationToken) =>
        hub.Clients.Group(LobbyHub.GroupName(matchId)).SendAsync(
            "LobbyChanged", matchId, cancellationToken);
}
