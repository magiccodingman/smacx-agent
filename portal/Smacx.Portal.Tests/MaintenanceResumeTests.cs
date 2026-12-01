using System.Net;
using System.Text.Json;
using Microsoft.AspNetCore.SignalR;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;
using Smacx.Portal.Data;
using Smacx.Portal.Hubs;
using Smacx.Portal.Services;

namespace Smacx.Portal.Tests;

public sealed class MaintenanceResumeTests
{
    private static readonly string[] Kinds =
    [
        "native_resolution_change", "continue_without_player", "reclaim_player_seat",
        "transfer_host", "park_match", "end_match",
    ];

    public static IEnumerable<object[]> DurablePhases()
    {
        foreach (var kind in Kinds)
        {
            yield return [kind, "waiting_for_safe_boundary", 0];
            yield return [kind, "quiescing_native_peers", 0];
            yield return [kind, "checkpoint_verified", 2];
            yield return [kind, "parking_workers", 2];
            yield return [kind, "workers_parked", 3];
            if (kind == "end_match") yield return [kind, "completing_match", 4];
            if (kind is "park_match" or "end_match") continue;
            yield return [kind, "applying_configuration", 3];
            yield return [kind, kind switch
            {
                "native_resolution_change" => "resolution_applied",
                "transfer_host" => "host_selected",
                "continue_without_player" => "temporary_controller_applied",
                _ => "player_controller_restored",
            }, 4];
            yield return [kind, "recovering_workers", 4];
        }
    }

    public static IEnumerable<object[]> InterruptedRequests()
    {
        foreach (var kind in Kinds)
        {
            var requests = new List<string> { "checkpoint", "stop", "park" };
            if (kind == "end_match") requests.Add("complete");
            else if (kind != "park_match")
            {
                requests.Add(kind switch
                {
                    "native_resolution_change" => "resolution",
                    "transfer_host" => "host-seat",
                    _ => "seat-controller",
                });
                requests.Add("recover");
            }
            foreach (var request in requests)
                foreach (var committed in new[] { false, true })
                    yield return [kind, request, committed, false];
            // Shutdown after each control effect is a resumable interruption.
            foreach (var request in requests)
                yield return [kind, request, true, true];
        }
    }

    [Theory]
    [MemberData(nameof(DurablePhases))]
    public async Task RestartsResumeTheRecordedPhase(string kind, string phase, int completed)
    {
        await using var fixture = await Fixture.CreateAsync(kind, phase, completed);
        await fixture.CycleAsync(CancellationToken.None);
        await fixture.AssertCompletedAsync();
        if (completed >= 2) Assert.Equal(0, fixture.Native.CheckpointRequests);
        Assert.Equal(1, fixture.Native.Captures);
        Assert.True(fixture.Native.Recoveries <= 1);
    }

    [Theory]
    [MemberData(nameof(InterruptedRequests))]
    public async Task LostResponsesAndShutdownDoNotRepeatCommittedEffects(
        string kind, string request, bool committed, bool shutdown)
    {
        await using var fixture = await Fixture.CreateAsync(kind, "waiting_for_safe_boundary", 0);
        using var stopping = new CancellationTokenSource();
        fixture.Native.FaultRequest = request;
        fixture.Native.FaultAfterCommit = committed;
        fixture.Native.Shutdown = shutdown ? stopping : null;
        if (shutdown)
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => fixture.CycleAsync(stopping.Token));
        else
            await fixture.CycleAsync(CancellationToken.None);
        // A new coordinator and database scope simulate the next portal process.
        await fixture.CycleAsync(CancellationToken.None);
        await fixture.AssertCompletedAsync();
        Assert.True(fixture.Native.FaultConsumed);
        Assert.Equal(1, fixture.Native.Captures);
        Assert.True(fixture.Native.Recoveries <= 1);
        Assert.True(fixture.Native.Completions <= 1);
    }

    [Fact]
    public async Task UntaggedPreUpgradeRecoveryStopsBeforeChangingConfiguration()
    {
        await using var fixture = await Fixture.CreateAsync("transfer_host", "workers_parked", 3);
        await fixture.MarkLegacyCheckpointAsync();
        await fixture.CycleAsync(CancellationToken.None);
        await fixture.AssertLegacyFailureAsync();
        Assert.False(fixture.Native.Configured);
        Assert.Equal(0, fixture.Native.Recoveries);
        Assert.Equal(0, fixture.Native.CheckpointRequests);
        Assert.Equal("parked", fixture.Native.NativeStatus);
    }

    private sealed class Fixture : IAsyncDisposable
    {
        private readonly string root;
        private readonly ServiceProvider services;
        public NativeHandler Native { get; }

        private Fixture(string root, ServiceProvider services, NativeHandler native)
        { this.root = root; this.services = services; Native = native; }

        public static async Task<Fixture> CreateAsync(string kind, string phase, int completed)
        {
            var root = Path.Combine(Path.GetTempPath(), "smacx-maintenance-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(root);
            var tokenPath = Path.Combine(root, "service-token");
            await File.WriteAllTextAsync(tokenPath, "synthetic-token");
            var native = new NativeHandler(kind)
            {
                Captures = completed >= 2 ? 1 : 0,
                NativeStatus = completed >= 3 ? "parked" : "running",
                HarnessActive = completed < 3,
                Configured = completed >= 4,
            };
            var collection = new ServiceCollection();
            collection.AddLogging();
            collection.AddSignalR();
            collection.AddDbContext<ApplicationDbContext>(options =>
                options.UseSqlite("Data Source=" + Path.Combine(root, "portal.sqlite3")));
            collection.AddSingleton(new ControlPlaneClient(
                new HttpClient(native) { BaseAddress = new Uri("http://fixture/") },
                Options.Create(new ControlPlaneOptions { ServiceTokenFile = tokenPath }),
                NullLogger<ControlPlaneClient>.Instance));
            var services = collection.BuildServiceProvider();
            await using (var scope = services.CreateAsyncScope())
            {
                var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
                await database.Database.EnsureCreatedAsync();
                database.Users.Add(new ApplicationUser
                {
                    Id = "owner", UserName = "owner", NormalizedUserName = "OWNER",
                    DisplayName = "Owner", NormalizedDisplayName = "OWNER",
                    GameHandle = "Owner", NormalizedGameHandle = "OWNER",
                });
                database.PortalMatches.Add(new PortalMatchProfile
                { MatchId = "match-fixture", OwnerUserId = "owner", Status = completed >= 2 ? "parking" : "running" });
                var payload = kind == "native_resolution_change" ? "{\"profileId\":\"1024x768\"}" : "{\"seatIndex\":1}";
                database.PortalGovernanceProposals.Add(new PortalGovernanceProposal
                {
                    ProposalId = "proposal-fixture", MatchId = "match-fixture", Kind = kind,
                    Status = "approved", RequestedByUserId = "owner", PayloadJson = payload,
                });
                database.PortalMaintenanceOperations.Add(new PortalMaintenanceOperation
                {
                    OperationId = "maintenance-fixture", ProposalId = "proposal-fixture",
                    MatchId = "match-fixture", Kind = kind, Status = "running",
                    Phase = phase, CompletedSteps = completed, TotalSteps = 6, PayloadJson = payload,
                });
                database.PortalLobbySeats.Add(new PortalLobbySeat
                {
                    MatchId = "match-fixture", SeatIndex = 1, UserId = "owner",
                    ControllerKind = "human", ControlInstanceId = "instance-fixture",
                    DelegationStatus = kind == "reclaim_player_seat" ? "active" : "none",
                });
                if (completed >= 2)
                    database.PortalStableCheckpoints.Add(new PortalStableCheckpoint
                    {
                        CheckpointId = "checkpoint-fixture", MatchId = "match-fixture",
                        OperationId = "maintenance-fixture", Slot = "control_recovery",
                        Sha256 = new string('a', 64), Bytes = 42, Stability = "paired_operation_verified",
                    });
                await database.SaveChangesAsync();
            }
            return new Fixture(root, services, native);
        }

        public async Task MarkLegacyCheckpointAsync()
        {
            await using var scope = services.CreateAsyncScope();
            var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
            (await database.PortalStableCheckpoints.SingleAsync()).Stability = "three_sample_verified";
            await database.SaveChangesAsync();
        }

        public async Task AssertLegacyFailureAsync()
        {
            await using var scope = services.CreateAsyncScope();
            var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
            Assert.Equal("failed", (await database.PortalGovernanceProposals.SingleAsync()).Status);
            var operation = await database.PortalMaintenanceOperations.SingleAsync();
            Assert.Equal("failed", operation.Status);
            Assert.Contains("legacy_maintenance_checkpoint_requires_operator_recovery", operation.Summary);
        }

        public Task CycleAsync(CancellationToken cancellation)
        {
            var coordinator = new PortalMaintenanceCoordinator(
                services.GetRequiredService<IServiceScopeFactory>(),
                services.GetRequiredService<IHubContext<LobbyHub>>(),
                NullLogger<PortalMaintenanceCoordinator>.Instance);
            return coordinator.ProcessOneAsync(cancellation);
        }

        public async Task AssertCompletedAsync()
        {
            await using var scope = services.CreateAsyncScope();
            var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
            Assert.Equal("executed", (await database.PortalGovernanceProposals.SingleAsync()).Status);
            var operation = await database.PortalMaintenanceOperations.SingleAsync();
            Assert.Equal("completed", operation.Status);
            Assert.Equal("complete", operation.Phase);
            var expected = Native.Kind switch { "park_match" => "parked", "end_match" => "completed", _ => "running" };
            Assert.Equal(expected, Native.NativeStatus);
            Assert.Equal(expected, (await database.PortalMatches.SingleAsync()).Status);
            Assert.Equal(1, await database.PortalStableCheckpoints.CountAsync());
            if (Native.Kind == "transfer_host")
                Assert.True((await database.PortalLobbySeats.SingleAsync()).IsManagedHost);
            if (Native.Kind == "reclaim_player_seat")
                Assert.Equal("none", (await database.PortalLobbySeats.SingleAsync()).DelegationStatus);
            if (Native.Kind == "continue_without_player")
                Assert.Equal("active", (await database.PortalLobbySeats.SingleAsync()).DelegationStatus);
        }

        public async ValueTask DisposeAsync()
        {
            await services.DisposeAsync();
            Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
            Directory.Delete(root, true);
        }
    }

    public sealed class NativeHandler(string kind) : HttpMessageHandler
    {
        public string Kind => kind;
        public string NativeStatus { get; set; } = "running";
        public bool HarnessActive { get; set; } = true;
        public bool Configured { get; set; }
        public int Captures { get; set; }
        public int CheckpointRequests { get; private set; }
        public int Recoveries { get; private set; }
        public int Completions { get; private set; }
        public string? FaultRequest { get; set; }
        public bool FaultAfterCommit { get; set; }
        public bool FaultConsumed { get; private set; }
        public CancellationTokenSource? Shutdown { get; set; }

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var action = request.RequestUri!.Segments.Last().Trim('/');
            if (request.Method == HttpMethod.Get && action == "harness-runs")
                return Json(new { harness_runs = HarnessActive
                    ? new[] { new { run_id = "run-fixture", match_id = "match-fixture", status = "running" } }
                    : Array.Empty<object>() });
            ThrowFault(action, false);
            object result = new { ok = true };
            if (action == "checkpoint")
            {
                CheckpointRequests++;
                using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
                Assert.Equal("maintenance-fixture", body.RootElement.GetProperty("operation_id").GetString());
                if (Captures == 0)
                {
                    Assert.Equal("running", NativeStatus);
                    Captures++;
                }
                result = new { checkpoint = new
                {
                    checkpoint_id = "checkpoint-fixture", slot = "control_recovery",
                    native_save_sha256 = new string('a', 64), native_save_bytes = 42,
                    turn = 10, year = 2110,
                } };
            }
            else if (action == "stop") HarnessActive = false;
            else if (action == "park")
            {
                Assert.False(HarnessActive);
                Assert.Equal(1, Captures);
                NativeStatus = "parked";
            }
            else if (action is "resolution" or "host-seat" or "seat-controller")
            {
                Assert.Equal("parked", NativeStatus);
                Configured = true;
            }
            else if (action == "recover")
            {
                using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
                Assert.Equal("maintenance-fixture", body.RootElement.GetProperty("operation_id").GetString());
                if (Recoveries == 0)
                {
                    Assert.Equal("parked", NativeStatus);
                    Assert.True(Configured);
                    Recoveries++;
                    NativeStatus = "running";
                }
            }
            else if (action == "complete")
            {
                if (Completions == 0)
                {
                    Assert.Equal("parked", NativeStatus);
                    Completions++;
                    NativeStatus = "completed";
                }
            }
            else throw new InvalidOperationException("Unexpected control request " + request.RequestUri);
            ThrowFault(action, true);
            return Json(result);
        }

        private void ThrowFault(string action, bool afterCommit)
        {
            if (FaultConsumed || FaultRequest != action || FaultAfterCommit != afterCommit) return;
            FaultConsumed = true;
            if (Shutdown is not null)
            {
                Shutdown.Cancel();
                throw new OperationCanceledException(Shutdown.Token);
            }
            throw new HttpRequestException("contained lost control response");
        }

        private static HttpResponseMessage Json(object value) => new(HttpStatusCode.OK)
        { Content = new StringContent(JsonSerializer.Serialize(value), System.Text.Encoding.UTF8, "application/json") };
    }
}
