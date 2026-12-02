using System.Security.Claims;
using Microsoft.AspNetCore.Components.Authorization;
using Microsoft.AspNetCore.Http.Features;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.SignalR;
using Microsoft.Extensions.Options;
using Smacx.Portal.Components.Account;
using Smacx.Portal.Hubs;
using Smacx.Portal.Services;
using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Smacx.Portal.Contracts;
using Smacx.Portal.Data;

namespace Smacx.Portal.Tests;

public sealed class PortalFlowTests : IAsyncLifetime
{
    private readonly string dataRoot = Path.Combine(
        Path.GetTempPath(), $"smacx-portal-test-{Guid.NewGuid():N}");
    private PortalFactory? factory;
    private HttpClient? client;

    public Task InitializeAsync()
    {
        Directory.CreateDirectory(dataRoot);
        Environment.SetEnvironmentVariable("SMACX_PORTAL_DATA", dataRoot);
        Environment.SetEnvironmentVariable("SMACX_PORTAL_COOKIE_PREFIX", "smacx.fixture");
        factory = new PortalFactory(dataRoot);
        client = factory.CreateClient(new WebApplicationFactoryClientOptions
        {
            AllowAutoRedirect = false,
            HandleCookies = true,
        });
        return Task.CompletedTask;
    }

    public async Task DisposeAsync()
    {
        client?.Dispose();
        if (factory is not null)
        {
            await factory.DisposeAsync();
        }
        if (Directory.Exists(dataRoot))
        {
            Directory.Delete(dataRoot, recursive: true);
        }
        Environment.SetEnvironmentVariable("SMACX_PORTAL_DATA", null);
        Environment.SetEnvironmentVariable("SMACX_PORTAL_COOKIE_PREFIX", null);
    }

    [Fact]
    public async Task OperatorRoutesRequireAuthenticationAndCreationRetriesAreIdempotent()
    {
        using var preflight = await client!.GetAsync("api/operator/preflight");
        Assert.Equal(HttpStatusCode.Unauthorized, preflight.StatusCode);
        using var anonymous = await client!.GetAsync("api/operator/matches/match-test/health");
        Assert.Equal(HttpStatusCode.Unauthorized, anonymous.StatusCode);
        var csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var token = (await File.ReadAllTextAsync(Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        await PostAsync<PortalSession>("api/auth/bootstrap", new BootstrapRequest(token, "StrongP1", "StrongP1"), csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var request = new CreateLobbyRequest("Operator fixture", "source-test", "runtime-test", "alien-crossfire",
            "standard", "standard", "librarian", true, false, true, false, true, RequestId: "operator-retry-001");
        var first = await PostAsync<LobbyDetails>("api/lobbies", request, csrf.Token);
        var retry = await PostAsync<LobbyDetails>("api/lobbies", request, csrf.Token);
        Assert.Equal(first.Payload!.Data!.MatchId, retry.Payload!.Data!.MatchId);
        var conflict = await PostAsync<LobbyDetails>("api/lobbies", request with { DisplayName = "Different" }, csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, conflict.Response.StatusCode);
        Assert.Equal("request_id_conflict", conflict.Payload!.Error!.Code);
        using var noCsrf = await client.PostAsJsonAsync("api/operator/matches/match-test/pause", new { });
        Assert.Equal(HttpStatusCode.BadRequest, noCsrf.StatusCode);
    }

    [Fact]
    public async Task InstallationCookiePrefixSeparatesLoginAndCsrfCookies()
    {
        using var response = await client!.GetAsync("api/auth/csrf");
        Assert.Contains(response.Headers.GetValues("Set-Cookie"), value => value.StartsWith("smacx.fixture.csrf="));
        var csrf = (await response.Content.ReadFromJsonAsync<ApiResponse<CsrfTokenResponse>>())!.Data!;
        var token = (await File.ReadAllTextAsync(Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        var signedIn = await PostAsync<PortalSession>("api/auth/bootstrap", new BootstrapRequest(token, "StrongP1", "StrongP1"), csrf.Token);
        Assert.Contains(signedIn.Response.Headers.GetValues("Set-Cookie"), value => value.StartsWith("smacx.fixture.session="));
        Assert.True((await GetDataAsync<PortalSession>("api/auth/session")).Authenticated);
    }

    [Fact]
    public async Task AcceptedStartupPersistsProvisionAfterClientDisconnect()
    {
        var csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var token = (await File.ReadAllTextAsync(Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        await PostAsync<PortalSession>("api/auth/bootstrap", new BootstrapRequest(token, "StrongP1", "StrongP1"), csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var created = await PostAsync<LobbyDetails>("api/lobbies", new CreateLobbyRequest(
            "Disconnect fixture", "source-test", "runtime-test", "alien-crossfire",
            "standard", "standard", "librarian", true, false, true, false, true), csrf.Token);
        var matchId = created.Payload.Data!.MatchId;
        // Fixture a managed seat; the real request still traverses Identity,
        // authorization, startup tracking, materialization and SQLite writes.
        await using (var scope = factory!.Services.CreateAsyncScope())
        {
            var db = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
            var seat = await db.PortalLobbySeats.SingleAsync(x => x.MatchId == matchId && x.SeatIndex == 0);
            seat.ControllerKind = "human";
            seat.PlayerHandle = "Fixture player";
            seat.JoinMode = "browser";
            seat.Status = "assigned";
            await db.SaveChangesAsync();
        }
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var submittedBody = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        factory!.ControlOverride = async (request, cancellationToken) =>
        {
            if (request.RequestUri!.AbsolutePath == "/api/v1/matches/solo")
            {
                submittedBody.TrySetResult(await request.Content!.ReadAsStringAsync(cancellationToken));
                entered.TrySetResult();
                await release.Task.WaitAsync(cancellationToken);
                return new HttpResponseMessage(HttpStatusCode.Created) { Content = JsonContent.Create(new
                {
                    ok = true, worker = new { instance_id = "instance-disconnect-fixture" }
                }) };
            }
            return new HttpResponseMessage(HttpStatusCode.BadRequest) { Content = JsonContent.Create(new
            {
                ok = false, error = new { code = "fixture_unavailable", message = "No native game in this test" }
            }) };
        };
        await File.WriteAllTextAsync(Path.Combine(dataRoot, "portal-service-token"), "fixture-token");
        using var request = new HttpRequestMessage(HttpMethod.Post, $"api/lobbies/{matchId}/start")
        { Content = JsonContent.Create(new { }) };
        request.Headers.Add("X-CSRF-TOKEN", csrf.Token);
        using var abort = new CancellationTokenSource();
        var pending = client!.SendAsync(request, abort.Token);
        var first = await Task.WhenAny(entered.Task, pending);
        if (first == pending) Assert.Fail(await (await pending).Content.ReadAsStringAsync());
        await entered.Task.WaitAsync(TimeSpan.FromSeconds(10));
        using (var submitted = JsonDocument.Parse(
            await submittedBody.Task.WaitAsync(TimeSpan.FromSeconds(10))))
        {
            Assert.Equal(2, submitted.RootElement.GetProperty("autostart")
                .GetProperty("active_faction_mask").GetInt32());
        }
        abort.Cancel();
        release.TrySetResult();
        try { using var response = await pending; } catch (OperationCanceledException) { }
        var deadline = DateTime.UtcNow.AddSeconds(10);
        while (true)
        {
            await using var scope = factory.Services.CreateAsyncScope();
            var db = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
            var seat = await db.PortalLobbySeats.AsNoTracking().SingleAsync(x => x.MatchId == matchId && x.SeatIndex == 0);
            var inactiveSeats = await db.PortalLobbySeats.AsNoTracking()
                .Where(x => x.MatchId == matchId && x.SeatIndex > 0).ToArrayAsync();
            var match = await db.PortalMatches.AsNoTracking().SingleAsync(x => x.MatchId == matchId);
            if (seat.ControlInstanceId == "instance-disconnect-fixture" && match.Status == "provisioning")
            {
                Assert.All(inactiveSeats, inactive => Assert.Equal("open", inactive.ControllerKind));
                break;
            }
            Assert.True(DateTime.UtcNow < deadline, "Disconnected startup lost its provisioned worker association.");
            await Task.Delay(25);
        }
    }

    [Fact]
    public async Task ProtectedPagesUseOwnedLoginAndLegacyIdentityRoutesAreAbsent()
    {
        using var challenge = await client!.GetAsync("/lobbies/new");
        Assert.Equal(HttpStatusCode.Redirect, challenge.StatusCode);
        Assert.Equal("/login?ReturnUrl=%2Flobbies%2Fnew", challenge.Headers.Location?.PathAndQuery);

        using var spectate = await client.GetAsync("/spectate");
        Assert.Equal(HttpStatusCode.Redirect, spectate.StatusCode);
        Assert.Equal("/login?ReturnUrl=%2Fspectate", spectate.Headers.Location?.PathAndQuery);

        using var lobbyDirectory = await client.GetAsync("/api/lobbies");
        Assert.Equal(HttpStatusCode.Unauthorized, lobbyDirectory.StatusCode);

        using var diagnostics = await client.GetAsync("/api/lobbies/match-test/diagnostics");
        Assert.Equal(HttpStatusCode.Unauthorized, diagnostics.StatusCode);

        using var legacy = await client.GetAsync("/Account/Login");
        Assert.Equal(HttpStatusCode.NotFound, legacy.StatusCode);
    }

    [Fact]
    public async Task PublicPrivacyNoticeAndFirstPartyAnalyticsLoaderAreAvailable()
    {
        var home = await client!.GetStringAsync("/");
        Assert.Contains("smacx-agent.magiccodingman", home);
        Assert.Contains("https://track.truthorigin.com/api/event", home);
        Assert.Contains("script.src = '/js/potato.js'", home);
        Assert.Contains("window.top !== window.self", home);

        using var privacy = await client.GetAsync("/privacy");
        Assert.Equal(HttpStatusCode.OK, privacy.StatusCode);

    }

    [Fact]
    public async Task InvitationRegistrationIsSingleUseAndDoesNotSignInAutomatically()
    {
        var csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var bootstrapToken = (await File.ReadAllTextAsync(
            Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        await PostAsync<PortalSession>("api/auth/bootstrap",
            new BootstrapRequest(bootstrapToken, "StrongP1", "StrongP1"), csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var administrators = await GetDataAsync<IReadOnlyList<AdminUserSummary>>("api/admin/users");
        var primaryAdministrator = Assert.Single(administrators, item => item.IsPrimaryAdministrator);
        var deactivatePrimary = await PostAsync<AdminUserSummary>(
            $"api/admin/users/{primaryAdministrator.Id}/active",
            new SetAccountActiveRequest(false), csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, deactivatePrimary.Response.StatusCode);
        var demotePrimary = await PostAsync<AdminUserSummary>(
            $"api/admin/users/{primaryAdministrator.Id}/administrator",
            new SetAdministratorRequest(false), csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, demotePrimary.Response.StatusCode);
        var invitation = await PostAsync<CreatedInvitation>("api/access/invitations",
            new CreateInvitationRequest("test invitation"), csrf.Token);
        Assert.True(invitation.Payload.Ok);
        await PostAsync<NetworkAccessSettings>("api/access/settings",
            new UpdateNetworkAccessSettingsRequest(true, false), csrf.Token);
        await PostAsync<bool>("api/auth/logout", new { }, csrf.Token);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var blocked = await PostAsync<RegistrationResult>("api/auth/register",
            new RegistrationRequest("invitee", "Invitee", "Invitee1", "Invitee1"), csrf.Token);
        Assert.Equal(HttpStatusCode.Forbidden, blocked.Response.StatusCode);
        Assert.Equal("registration_invitation_required", blocked.Payload.Error?.Code);

        var redeemed = await PostAsync<InvitationGrantResult>("api/access/invitations/redeem",
            new InvitationGrantRequest(invitation.Payload.Data!.Secret), csrf.Token);
        Assert.True(redeemed.Payload.Ok);
        var registered = await PostAsync<RegistrationResult>("api/auth/register",
            new RegistrationRequest("invitee", "Invitee", "Invitee1", "Invitee1"), csrf.Token);
        Assert.True(registered.Payload.Data?.Created);
        var session = await GetDataAsync<PortalSession>("api/auth/session");
        Assert.False(session.Authenticated);

        var replay = await PostAsync<InvitationGrantResult>("api/access/invitations/redeem",
            new InvitationGrantRequest(invitation.Payload.Data.Secret), csrf.Token);
        Assert.Equal(HttpStatusCode.Unauthorized, replay.Response.StatusCode);

        var adminLogin = await PostAsync<PortalSession>("api/auth/login",
            new LoginRequest("admin", "StrongP1"), csrf.Token);
        Assert.True(adminLogin.Payload.Data?.Authenticated);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        await PostAsync<NetworkAccessSettings>("api/access/settings",
            new UpdateNetworkAccessSettingsRequest(true, true), csrf.Token);
        await PostAsync<bool>("api/auth/logout", new { }, csrf.Token);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var gatedLogin = await PostAsync<PortalSession>("api/auth/login",
            new LoginRequest("invitee", "Invitee1"), csrf.Token);
        Assert.True(gatedLogin.Payload.Data?.RequiresInstallationVerification);
        Assert.False(gatedLogin.Payload.Data?.Authenticated);

        adminLogin = await PostAsync<PortalSession>("api/auth/login",
            new LoginRequest("admin", "StrongP1"), csrf.Token);
        Assert.True(adminLogin.Payload.Data?.Authenticated);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var users = await GetDataAsync<IReadOnlyList<AdminUserSummary>>("api/admin/users");
        var invitee = Assert.Single(users, item => item.Username == "invitee");
        var resetTicket = await PostAsync<PasswordResetTicket>(
            $"api/admin/users/{invitee.Id}/password-reset", new { }, csrf.Token);
        await PostAsync<bool>("api/auth/logout", new { }, csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var gatedReset = await PostAsync<PortalSession>("api/auth/reset/complete",
            new CompletePasswordResetRequest(
                "invitee", resetTicket.Payload.Data!.Token, "Invitee2", "Invitee2"), csrf.Token);
        Assert.True(gatedReset.Payload.Data?.RequiresInstallationVerification);
        Assert.False(gatedReset.Payload.Data?.Authenticated);

        var manifest = await GetDataAsync<InstallationFingerprintManifest>(
            "api/installation-verification/manifest");
        var verified = await PostAsync<InstallationVerificationResult>(manifest.SubmitPath,
            new InstallationVerificationRequest(manifest.ChallengeId, manifest.ManifestId,
            [
                new("alien-sound-library", 1, "ac272e244b3f1339d9ce63bc2e7acf76605c6ac2695bba3230e72ea59039a3f5"),
                new("alien-opening-a", 1, "a8b1734e4c39e7bd6644f6c4b27f6ca2c9883abdbd44b665a88ef7ff21eb1db6"),
                new("alien-opening-b", 1, "f5453042a7e06fb01781b60f659a672ae85db467b0dc1a56d355da5c5329ca44"),
            ]), csrf.Token);
        Assert.True(verified.Payload.Data?.Verified);
        session = await GetDataAsync<PortalSession>("api/auth/session");
        Assert.True(session.Authenticated);
        Assert.True(session.User?.InstallationVerified);
    }

    [Fact]
    public async Task WaitingLobbyExpirationPreservesActiveRoomsAndDeletesInactiveRooms()
    {
        var csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var bootstrapToken = (await File.ReadAllTextAsync(
            Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        await PostAsync<PortalSession>("api/auth/bootstrap",
            new BootstrapRequest(bootstrapToken, "StrongP1", "StrongP1"), csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var request = new CreateLobbyRequest(
            "Expiring lobby", "source-test", "runtime-test", "alien-crossfire",
            "standard", "small", "talent", true, false, false, false, true);
        var created = await PostAsync<LobbyDetails>("api/lobbies", request, csrf.Token);
        var matchId = created.Payload.Data!.MatchId;
        var startup = factory!.Services.GetRequiredService<Smacx.Portal.Services.LobbyStartupTracker>();
        Assert.True(startup.TryBegin(matchId));
        var preparing = await GetDataAsync<LobbyDetails>($"api/lobbies/{matchId}");
        Assert.NotNull(preparing.StartupRequestedAt);
        Assert.All(preparing.Seats, seat => { Assert.False(seat.CanJoin); Assert.False(seat.CanLeave); });
        var blockedEdit = await PutAsync<LobbyDetails>($"api/lobbies/{matchId}/seats/0", new UpdateLobbySeatRequest("open"), csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, blockedEdit.Response.StatusCode);
        startup.End(matchId);
        Assert.Null((await GetDataAsync<LobbyDetails>($"api/lobbies/{matchId}")).StartupRequestedAt);


        await using var scope = factory!.Services.CreateAsyncScope();
        var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
        var tracker = scope.ServiceProvider.GetRequiredService<Smacx.Portal.Services.WaitingLobbyPresenceTracker>();
        var policy = scope.ServiceProvider.GetRequiredService<Smacx.Portal.Services.WaitingLobbyPolicy>();
        var match = await database.PortalMatches.SingleAsync(item => item.MatchId == matchId);
        match.WaitingVacantSince = DateTimeOffset.UtcNow - policy.AbandonLifetime - TimeSpan.FromMinutes(1);
        await database.SaveChangesAsync();

        tracker.Join(matchId, "test-connection");
        var protectedIds = await Smacx.Portal.Services.WaitingLobbyExpiration.ExpireAsync(
            database, tracker, policy, DateTimeOffset.UtcNow);
        Assert.Empty(protectedIds);
        Assert.True(await database.PortalMatches.AnyAsync(item => item.MatchId == matchId));

        tracker.Leave(matchId, "test-connection");
        var expiredIds = await Smacx.Portal.Services.WaitingLobbyExpiration.ExpireAsync(
            database, tracker, policy, DateTimeOffset.UtcNow);
        Assert.Contains(matchId, expiredIds);
        Assert.False(await database.PortalMatches.AnyAsync(item => item.MatchId == matchId));
    }

    [Fact]
    public async Task DirectParkIsQueuedDurablyWithoutWaitingOnTheControlPlane()
    {
        var csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var bootstrapToken = (await File.ReadAllTextAsync(
            Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        await PostAsync<PortalSession>("api/auth/bootstrap",
            new BootstrapRequest(bootstrapToken, "StrongP1", "StrongP1"), csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var created = await PostAsync<LobbyDetails>("api/lobbies",
            new CreateLobbyRequest(
                "Durable park", "source-test", "runtime-test", "alien-crossfire",
                "standard", "small", "talent", true, false, false, false, true),
            csrf.Token);
        var matchId = created.Payload.Data!.MatchId;

        await using (var scope = factory!.Services.CreateAsyncScope())
        {
            var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
            var match = await database.PortalMatches.SingleAsync(item => item.MatchId == matchId);
            match.Status = "running";
            await database.SaveChangesAsync();
        }

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var parked = await PostAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/lifecycle",
            new MatchLifecycleRequest("park", "durable-test"), csrf.Token);
        Assert.Equal(HttpStatusCode.Accepted, parked.Response.StatusCode);
        Assert.Equal("parking", parked.Payload.Data?.Status);

        await using var verificationScope = factory.Services.CreateAsyncScope();
        var verificationDatabase = verificationScope.ServiceProvider
            .GetRequiredService<ApplicationDbContext>();
        Assert.True(await verificationDatabase.PortalMaintenanceOperations.AnyAsync(item =>
            item.MatchId == matchId && item.Kind == "direct_park"));
    }

    [Fact]
    public async Task BootstrapAuthAndStagedLobbyFlowUsesCanonicalSchema()
    {
        var setup = await GetDataAsync<PortalSetupState>("api/auth/setup");
        Assert.True(setup.SetupRequired);
        Assert.Equal("admin", setup.DefaultAdministrator);
        Assert.Equal(8, setup.PasswordMinimumLength);

        var csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var bootstrapToken = (await File.ReadAllTextAsync(
            Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        var bootstrap = await PostAsync<PortalSession>(
            "api/auth/bootstrap",
            new BootstrapRequest(bootstrapToken, "StrongP1", "StrongP1"),
            csrf.Token);
        Assert.Equal(HttpStatusCode.OK, bootstrap.Response.StatusCode);
        Assert.True(bootstrap.Payload.Data?.User?.IsAdministrator);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var changedPassword = await PostAsync<PortalSession>(
            "api/auth/password/change",
            new ChangePasswordRequest("StrongP1", "Changed2", "Changed2"), csrf.Token);
        Assert.Equal(HttpStatusCode.OK, changedPassword.Response.StatusCode);
        Assert.True(changedPassword.Payload.Ok);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var create = new CreateLobbyRequest(
            "Test Planetfall", "source-test", "runtime-test", "alien-crossfire",
            "standard", "small", "talent", true, false, false, false, true);
        var created = await PostAsync<LobbyDetails>("api/lobbies", create, csrf.Token);
        Assert.Equal(HttpStatusCode.Created, created.Response.StatusCode);
        Assert.True(created.Payload.Ok);
        Assert.Equal("waiting", created.Payload.Data?.Status);
        Assert.Equal(7, created.Payload.Data?.Seats.Count);
        Assert.Equal("human", created.Payload.Data!.Seats[0].ControllerKind);
        Assert.Equal("Administrator", created.Payload.Data.Seats[0].PlayerHandle);
        Assert.True(created.Payload.Data.Seats[0].CanLeave);
        Assert.Equal("reconnecting", created.Payload.Data.Seats[0].ConnectionState);
        Assert.NotNull(created.Payload.Data.Seats[0].StagingPresenceExpiresAt);
        Assert.All(created.Payload.Data.Seats.Skip(1),
            seat => Assert.Equal("open", seat.ControllerKind));
        Assert.True(created.Payload.Data?.CanManage);
        var matchId = created.Payload.Data!.MatchId;
        var administratorCatalog = await GetDataAsync<LobbyCatalog>("api/catalog/lobby");
        Assert.True(administratorCatalog.WaitingLobbies.Unlimited);
        Assert.Null(administratorCatalog.WaitingLobbies.Limit);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var movedOwner = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/1",
            new UpdateLobbySeatRequest("human"), csrf.Token);
        Assert.Equal("open", movedOwner.Payload.Data?.Seats[0].ControllerKind);
        Assert.Equal("human", movedOwner.Payload.Data?.Seats[1].ControllerKind);
        var joinedOpenSeat = await PostAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/join", new JoinLobbyRequest(0, "browser"), csrf.Token);
        Assert.Equal(HttpStatusCode.OK, joinedOpenSeat.Response.StatusCode);
        Assert.True(joinedOpenSeat.Payload.Data?.Seats[0].CanLeave);
        Assert.Equal("open", joinedOpenSeat.Payload.Data?.Seats[1].ControllerKind);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var leftOpenSeat = await PostAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/leave", new LeaveLobbySeatRequest(0), csrf.Token);
        Assert.Equal(HttpStatusCode.OK, leftOpenSeat.Response.StatusCode);
        Assert.Equal("open", leftOpenSeat.Payload.Data?.Seats[0].ControllerKind);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var ownerSeat = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/0",
            new UpdateLobbySeatRequest("human"), csrf.Token);
        Assert.True(ownerSeat.Payload.Data?.Seats[0].CanLeave);
        Assert.False(ownerSeat.Payload.Data?.Seats[0].CanJoin);
        var invitedSeat = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/1",
            new UpdateLobbySeatRequest("human", PlayerHandle: "GuestOne"), csrf.Token);
        Assert.Equal("GuestOne", invitedSeat.Payload.Data?.Seats[1].PlayerHandle);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var reservedLeader = await PostAsync<PortalSession>(
            "api/auth/display-name", new UpdateDisplayNameRequest("LADY DEIRDRE SKYE"), csrf.Token);
        Assert.Equal(HttpStatusCode.BadRequest, reservedLeader.Response.StatusCode);
        Assert.Equal("reserved_faction_leader_name", reservedLeader.Payload.Error?.Code);
        var invitedName = await PostAsync<PortalSession>(
            "api/auth/display-name", new UpdateDisplayNameRequest("guestone"), csrf.Token);
        Assert.Equal(HttpStatusCode.BadRequest, invitedName.Response.StatusCode);
        Assert.Equal("display_name_unavailable", invitedName.Payload.Error?.Code);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var privateMessage = await PostAsync<LobbyMessage>(
            $"api/lobbies/{matchId}/messages",
            new SendLobbyMessageRequest("A private diplomatic test", 3, "private"), csrf.Token);
        Assert.Equal(3, privateMessage.Payload.Data?.RecipientFactionId);
        Assert.Equal("private", privateMessage.Payload.Data?.Channel);

        await using (var scope = factory!.Services.CreateAsyncScope())
        {
            var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
            database.PortalAiProfiles.Add(new PortalAiProfile
            {
                ProfileId = "profile-test", DisplayName = "Test Qwen",
                NormalizedDisplayName = "TEST QWEN", AgentId = "agent-test",
                ProviderId = "provider-test", ModelId = "model-test", ReasoningEffort = "low",
                GenerationSettingsJson = System.Text.Json.JsonSerializer.Serialize(
                    new ModelGenerationSettings("custom", Temperature: 0.8, TopP: 0.9)),
            });
            var agentSeat = database.PortalLobbySeats.Single(item =>
                item.MatchId == matchId && item.SeatIndex == 2);
            agentSeat.ControllerKind = "agent";
            agentSeat.AgentId = "agent-test";
            agentSeat.AiProfileId = "profile-test";
            agentSeat.OutcomeFinalized = true;
            agentSeat.OutcomeResult = "win";
            agentSeat.VictoryType = "economic_solo";
            database.PortalSettings.Add(new PortalSetting
            {
                Key = $"native-join:{matchId}",
                Value = System.Text.Json.JsonSerializer.Serialize(new NativeJoinDetails(
                    "192.0.2.25", "Test Planetfall", "ABCD-123456789012", "lan",
                    [new NativeJoinPlayer(1, "GaianGuest", 2)], "Join over TCP/IP.")),
            });
            database.PortalMatchEvents.Add(new PortalMatchEvent
            {
                MatchId = matchId, EventType = "lifecycle", Summary = "Test lobby became ready.",
            });
            database.PortalTurnMetrics.Add(new PortalTurnMetric
            {
                MatchId = matchId, AgentId = "agent-test",
                ProfileId = "profile-test", Turn = 1,
                DurationSeconds = 2.5, PromptTokens = 100, CompletionTokens = 20,
                CacheReadTokens = 70, CacheWriteTokens = 5, ReasoningTokens = 8,
                ApiCalls = 3, CompletedAt = DateTimeOffset.UtcNow,
            });
            await database.SaveChangesAsync();
        }
        var protectedProvider = await PostAsync<System.Text.Json.JsonElement>(
            "api/admin/providers/provider-test/delete", new { }, csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, protectedProvider.Response.StatusCode);
        Assert.Equal("provider_in_use_by_ai_profile", protectedProvider.Payload.Error?.Code);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var deactivated = await PostAsync<AiProfile>(
            "api/admin/ai-profiles/profile-test/deactivate", new { }, csrf.Token);
        Assert.False(deactivated.Payload.Data?.Active);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var inactiveDuplicate = await PostAsync<AiProfile>(
            "api/admin/ai-profiles",
            new AiProfileRequest("test qwen", "unused-provider", "unused-model", "none"), csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, inactiveDuplicate.Response.StatusCode);
        Assert.Equal("inactive_ai_profile_name_in_use", inactiveDuplicate.Payload.Error?.Code);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var reactivated = await PostAsync<AiProfile>(
            "api/admin/ai-profiles/profile-test/reactivate", new { }, csrf.Token);
        Assert.True(reactivated.Payload.Data?.Active);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var activeDuplicate = await PostAsync<AiProfile>(
            "api/admin/ai-profiles",
            new AiProfileRequest("TEST QWEN", "unused-provider", "unused-model", "none"), csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, activeDuplicate.Response.StatusCode);
        Assert.Equal("ai_profile_name_in_use", activeDuplicate.Payload.Error?.Code);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var editedSeat = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/3",
            new UpdateLobbySeatRequest("agent", "agent-test", null, "browser", "random", "standard"),
            csrf.Token);
        Assert.Equal(HttpStatusCode.OK, editedSeat.Response.StatusCode);
        Assert.Equal("agent-test", editedSeat.Payload.Data?.Seats[3].AgentId);
        var configuredHuman = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/0",
            new UpdateLobbySeatRequest("human", null, null, "browser", "gaians"),
            csrf.Token);
        Assert.Equal("gaians", configuredHuman.Payload.Data?.Seats[0].RequestedFactionId);
        var configuredComputer = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/4",
            new UpdateLobbySeatRequest("native", null, null, "browser", "hive"),
            csrf.Token);
        Assert.Equal("hive", configuredComputer.Payload.Data?.Seats[4].RequestedFactionId);
        var duplicateFaction = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/3",
            new UpdateLobbySeatRequest("agent", "agent-test", null, "browser", "gaians"),
            csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, duplicateFaction.Response.StatusCode);
        Assert.Equal("faction_already_reserved", duplicateFaction.Payload.Error?.Code);
        var reopened = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/4",
            new UpdateLobbySeatRequest("open"), csrf.Token);
        Assert.Equal("open", reopened.Payload.Data?.Seats[4].ControllerKind);
        var repeatedProfile = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/2",
            new UpdateLobbySeatRequest("agent", "agent-test"), csrf.Token);
        Assert.Equal(HttpStatusCode.OK, repeatedProfile.Response.StatusCode);
        Assert.Equal(2, repeatedProfile.Payload.Data?.Seats.Count(item => item.AgentId == "agent-test"));
        var withJoin = await GetDataAsync<LobbyDetails>($"api/lobbies/{matchId}");
        Assert.Equal("192.0.2.25", withJoin.NativeJoin?.HostAddress);
        Assert.Equal("GaianGuest", withJoin.NativeJoin?.Players.Single().PlayerName);
        var activity = await GetDataAsync<IReadOnlyList<PortalActivityItem>>("api/status/activity");
        Assert.Contains(activity, item => item.MatchId == matchId && item.Summary.Contains("ready"));
        var analytics = await GetDataAsync<AnalyticsSummary>("api/reports/analytics");
        Assert.Equal(1, analytics.RecordedTurns);
        Assert.Equal(2.5, analytics.MedianTurnSeconds);
        Assert.Equal(100, analytics.PromptTokens);
        Assert.Equal(70, analytics.CacheReadTokens);
        Assert.Equal(8, analytics.ReasoningTokens);
        Assert.Equal(3, analytics.ApiCalls);
        var profileAnalytics = Assert.Single(analytics.Profiles);
        Assert.Equal(1, profileAnalytics.ClassifiedOutcomes);
        Assert.Equal(1, profileAnalytics.Wins);
        Assert.Equal(1, profileAnalytics.WinRate);
        Assert.Equal("custom", profileAnalytics.GenerationPreset);

        var historyPage = await GetDataAsync<MatchHistoryPage>(
            "api/reports/history/page?status=active&query=Planetfall&limit=1");
        Assert.Equal(1, historyPage.FilteredTotal);
        Assert.Single(historyPage.Items);
        Assert.Equal(matchId, historyPage.Items[0].MatchId);

        var publicLobbies = await GetDataAsync<IReadOnlyList<PublicLobbySummary>>("api/lobbies");
        var publicTestLobby = Assert.Single(publicLobbies, item => item.DisplayName == "Test Planetfall");
        Assert.Equal(4, publicTestLobby.SeatCount);

        var ranked = create with { DisplayName = "Ranked", RankingMode = "ranked" };
        var rejected = await PostAsync<LobbyDetails>("api/lobbies", ranked, csrf.Token);
        Assert.Equal(HttpStatusCode.BadRequest, rejected.Response.StatusCode);
        Assert.Equal("ranked_not_available", rejected.Payload.Error?.Code);

        var duplicateRejected = await PutAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/seats/5",
            new UpdateLobbySeatRequest("human", PlayerHandle: "guestone"), csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, duplicateRejected.Response.StatusCode);
        Assert.Equal("display_name_in_use", duplicateRejected.Payload.Error?.Code);

        await using var connection = new SqliteConnection(
            $"Data Source={Path.Combine(dataRoot, "portal.sqlite3")}");
        await connection.OpenAsync();
        await using var command = connection.CreateCommand();
        command.CommandText = "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name";
        var tables = new List<string>();
        await using var reader = await command.ExecuteReaderAsync();
        while (await reader.ReadAsync()) tables.Add(reader.GetString(0));
        Assert.Contains("PortalMatches", tables);
        Assert.Contains("PortalLobbySeats", tables);
        Assert.DoesNotContain("__EFMigrationsHistory", tables);

        await using var columnsCommand = connection.CreateCommand();
        columnsCommand.CommandText = "PRAGMA table_info('PortalAiProfiles')";
        var columns = new List<string>();
        await using var columnsReader = await columnsCommand.ExecuteReaderAsync();
        while (await columnsReader.ReadAsync()) columns.Add(columnsReader.GetString(1));
        Assert.Contains("GenerationSettingsJson", columns);
        Assert.Contains("ProfileId", columns);
        Assert.Contains("NormalizedDisplayName", columns);
        Assert.Contains("UpdatedAt", columns);
        Assert.DoesNotContain("Version", columns);
        Assert.DoesNotContain("StableProfileId", columns);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var claimed = await PostAsync<RegistrationResult>("api/auth/register",
            new RegistrationRequest("guestone", "GuestOne", "GuestA1b", "GuestA1b"),
            csrf.Token);
        Assert.True(claimed.Payload.Data?.Created);
        Assert.Equal("guestone", claimed.Payload.Data?.Username);
        await PostAsync<bool>("api/auth/logout", new { }, csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var signedIn = await PostAsync<PortalSession>("api/auth/login",
            new LoginRequest("guestone", "GuestA1b"), csrf.Token);
        Assert.Equal("GuestOne", signedIn.Payload.Data?.User?.GameHandle);
        Assert.Equal("GuestOne", signedIn.Payload.Data?.User?.DisplayName);
        using var deniedDiagnostics = await client!.GetAsync($"api/lobbies/{matchId}/diagnostics");
        Assert.Equal(HttpStatusCode.Forbidden, deniedDiagnostics.StatusCode);
        var claimedLobby = await GetDataAsync<LobbyDetails>($"api/lobbies/{matchId}");
        Assert.Contains(claimedLobby.Seats,
            seat => seat.PlayerHandle == "GuestOne" && seat.CanJoin && !seat.CanLeave);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var acceptedSeat = await PostAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/join", new JoinLobbyRequest(1, "browser"), csrf.Token);
        Assert.True(acceptedSeat.Payload.Data?.Seats[1].CanLeave);
        Assert.Equal("ready", acceptedSeat.Payload.Data?.Seats[1].Status);
        var left = await PostAsync<LobbyDetails>(
            $"api/lobbies/{matchId}/leave", new LeaveLobbySeatRequest(1), csrf.Token);
        Assert.Equal(HttpStatusCode.OK, left.Response.StatusCode);
        Assert.Equal("open", left.Payload.Data?.Seats[1].ControllerKind);

        var memberLobbies = new List<string>();
        for (var index = 1; index <= 5; index++)
        {
            csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
            var memberCreated = await PostAsync<LobbyDetails>(
                "api/lobbies", create with { DisplayName = $"Guest lobby {index}" }, csrf.Token);
            Assert.Equal(HttpStatusCode.Created, memberCreated.Response.StatusCode);
            memberLobbies.Add(memberCreated.Payload.Data!.MatchId);
        }
        var quotaCatalog = await GetDataAsync<LobbyCatalog>("api/catalog/lobby");
        Assert.Equal(5, quotaCatalog.WaitingLobbies.OwnedCount);
        Assert.Equal(5, quotaCatalog.WaitingLobbies.Limit);
        Assert.False(quotaCatalog.WaitingLobbies.CanCreate);
        Assert.Equal(5, quotaCatalog.WaitingLobbies.Lobbies.Count);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var overLimit = await PostAsync<LobbyDetails>(
            "api/lobbies", create with { DisplayName = "Guest lobby 6" }, csrf.Token);
        Assert.Equal(HttpStatusCode.Conflict, overLimit.Response.StatusCode);
        Assert.Equal("waiting_lobby_limit_reached", overLimit.Payload.Error?.Code);

        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var closed = await PostAsync<bool>(
            $"api/lobbies/{memberLobbies[0]}/close", new { }, csrf.Token);
        Assert.True(closed.Payload.Data);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var replacement = await PostAsync<LobbyDetails>(
            "api/lobbies", create with { DisplayName = "Replacement lobby" }, csrf.Token);
        Assert.Equal(HttpStatusCode.Created, replacement.Response.StatusCode);
    }

    [Fact]
    public async Task WaitingBrowserSeatUsesMultiTabGraceAndReopensWithoutRemovingOwner()
    {
        var csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var bootstrapToken = (await File.ReadAllTextAsync(
            Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        await PostAsync<PortalSession>("api/auth/bootstrap",
            new BootstrapRequest(bootstrapToken, "StrongP1", "StrongP1"), csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var created = await PostAsync<LobbyDetails>("api/lobbies", new CreateLobbyRequest(
            "Presence lobby", "source-test", "runtime-test", "alien-crossfire",
            "standard", "small", "talent", true, false, false, false, true), csrf.Token);
        var matchId = created.Payload.Data!.MatchId;

        await using var scope = factory!.Services.CreateAsyncScope();
        var database = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
        var tracker = scope.ServiceProvider.GetRequiredService<Smacx.Portal.Services.WaitingLobbyPresenceTracker>();
        var policy = scope.ServiceProvider.GetRequiredService<Smacx.Portal.Services.WaitingLobbyPolicy>();
        var ownerSeat = await database.PortalLobbySeats.SingleAsync(item =>
            item.MatchId == matchId && item.SeatIndex == 0);
        var ownerId = ownerSeat.UserId!;
        var now = DateTimeOffset.UtcNow;

        tracker.Join(matchId, "tab-one", ownerId);
        tracker.Join(matchId, "tab-two", ownerId);
        await Smacx.Portal.Services.WaitingLobbySeatLifecycle.SynchronizeAsync(
            database, tracker, policy, now);
        Assert.Equal("connected", ownerSeat.ConnectionState);

        tracker.Leave(matchId, "tab-one");
        await Smacx.Portal.Services.WaitingLobbySeatLifecycle.SynchronizeAsync(
            database, tracker, policy, now + policy.SeatReconnectGrace + TimeSpan.FromSeconds(1));
        Assert.Equal("human", ownerSeat.ControllerKind);
        Assert.Equal("connected", ownerSeat.ConnectionState);

        tracker.Leave(matchId, "tab-two");
        var disconnectedAt = now + policy.SeatReconnectGrace + TimeSpan.FromSeconds(2);
        await Smacx.Portal.Services.WaitingLobbySeatLifecycle.SynchronizeAsync(
            database, tracker, policy, disconnectedAt);
        Assert.Equal("reconnecting", ownerSeat.ConnectionState);

        tracker.Join(matchId, "returning-tab", ownerId);
        await Smacx.Portal.Services.WaitingLobbySeatLifecycle.SynchronizeAsync(
            database, tracker, policy, disconnectedAt + policy.SeatReconnectGrace);
        Assert.Equal("human", ownerSeat.ControllerKind);
        Assert.Equal("connected", ownerSeat.ConnectionState);

        tracker.Leave(matchId, "returning-tab");
        var finalDisconnect = disconnectedAt + policy.SeatReconnectGrace + TimeSpan.FromSeconds(1);
        await Smacx.Portal.Services.WaitingLobbySeatLifecycle.SynchronizeAsync(
            database, tracker, policy, finalDisconnect);
        await Smacx.Portal.Services.WaitingLobbySeatLifecycle.SynchronizeAsync(
            database, tracker, policy,
            finalDisconnect + policy.SeatReconnectGrace + TimeSpan.FromSeconds(1));

        Assert.Equal("open", ownerSeat.ControllerKind);
        Assert.Null(ownerSeat.UserId);
        var membership = await database.PortalMatchMembers.SingleAsync(item =>
            item.MatchId == matchId && item.UserId == ownerId);
        Assert.Equal("owner", membership.Role);
        Assert.Null(membership.SeatIndex);
        Assert.Null(membership.LeftAt);
        Assert.True(await database.PortalMatches.AnyAsync(item => item.MatchId == matchId));
    }

    [Fact]
    public async Task DoctrineFailureLatchesErrorAndContainsInsteadOfRestarting()
    {
        await File.WriteAllTextAsync(Path.Combine(dataRoot, "portal-service-token"), "fixture-token");
        await using var scope = factory!.Services.CreateAsyncScope();
        var db = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
        var owner = new ApplicationUser { Id = "doctrine-owner", UserName = "doctrine-owner" };
        db.Users.Add(owner);
        var match = new PortalMatchProfile { MatchId = "match-doctrine-failure", Status = "running", OwnerUserId = owner.Id };
        db.PortalMatches.Add(match);
        db.PortalLobbySeats.Add(new PortalLobbySeat { MatchId = match.MatchId, SeatIndex = 0,
            ControllerKind = "agent", AgentId = "agent-fixture", ControlInstanceId = "instance-fixture" });
        db.PortalAiProfiles.Add(new PortalAiProfile { AgentId = "agent-fixture", ProviderId = "provider-fixture" });
        db.PortalMaintenanceOperations.Add(new PortalMaintenanceOperation
        {
            MatchId = match.MatchId, Kind = "capability_recovery", Status = "running",
            Phase = "restarting_sovereigns", Summary = "Restarting every managed AI.",
        });
        await db.SaveChangesAsync();
        var launches = 0;
        var pauses = 0;
        factory.ControlOverride = async (request, _) =>
        {
            var path = request.RequestUri!.AbsolutePath;
            object payload;
            var status = HttpStatusCode.OK;
            if (path.EndsWith("/incidents")) payload = new { ok = true, incidents = Array.Empty<object>() };
            else if (path.EndsWith("/harness-runs") && request.Method == HttpMethod.Get)
                payload = new { ok = true, harness_runs = Array.Empty<object>() };
            else if (path.EndsWith("/harness-runs"))
            {
                launches++;
                status = HttpStatusCode.Conflict;
                payload = new { ok = false, error = new { code = "doctrine_unreviewed_engine_build", message = "Deploy matching reviewed worker and control images." } };
            }
            else if (path.EndsWith("/operator/pause"))
            {
                // The latch must be durable before containment is attempted.
                Assert.Equal("error", (await db.PortalMatches.AsNoTracking().SingleAsync()).Status);
                pauses++;
                payload = new { ok = true, report = new { containment_verified = true } };
            }
            else if (path.EndsWith("/" + match.MatchId))
                payload = new { ok = true,
                    match = new { match_id = match.MatchId, display_name = "Fixture", mode = "standard", status = "running", created_unix = 0, updated_unix = 0 },
                    seats = new[] { new { seat_index = 0, controller_kind = "agent", agent_id = "runtime-agent", status = "assigned", instance_id = "instance-fixture" } } };
            else throw new InvalidOperationException(path);
            return new HttpResponseMessage(status) { Content = JsonContent.Create(payload) };
        };
        var supervisor = ActivatorUtilities.CreateInstance<Smacx.Portal.Services.PortalMatchSupervisor>(scope.ServiceProvider);
        var control = scope.ServiceProvider.GetRequiredService<Smacx.Portal.Services.ControlPlaneClient>();
        await supervisor.EnsureAgentRunsAsync(db, control, match, CancellationToken.None);
        await supervisor.EnsureAgentRunsAsync(db, control, match, CancellationToken.None);
        Assert.Equal("error", match.Status);
        Assert.Contains("matching reviewed", match.LastError);
        Assert.Equal(1, launches);
        Assert.Equal(1, pauses);
        Assert.Equal(1, await db.PortalMatchEvents.CountAsync(x => x.EventType == "doctrine_start_failed"));
        var recovery = await db.PortalMaintenanceOperations.SingleAsync();
        Assert.Equal("failed", recovery.Status);
        Assert.Equal("operator_review", recovery.Phase);
        Assert.Contains("matching reviewed", recovery.Summary);
    }

    [Fact]
    public async Task ApprovedCheckpointRecoveryRecompilesDoctrineForEveryRestartedAgent()
    {
        await File.WriteAllTextAsync(Path.Combine(dataRoot, "portal-service-token"), "fixture-token");
        await using var scope = factory!.Services.CreateAsyncScope();
        var db = scope.ServiceProvider.GetRequiredService<ApplicationDbContext>();
        var owner = new ApplicationUser { Id = "recovery-owner", UserName = "recovery-owner" };
        db.Users.Add(owner);
        var match = new PortalMatchProfile
        {
            MatchId = "match-recompile-recovery", Status = "running", OwnerUserId = owner.Id,
        };
        db.PortalMatches.Add(match);
        db.PortalLobbySeats.Add(new PortalLobbySeat
        {
            MatchId = match.MatchId, SeatIndex = 0, ControllerKind = "agent",
            AgentId = "agent-fixture", ControlInstanceId = "instance-fixture",
        });
        db.PortalAiProfiles.Add(new PortalAiProfile
        {
            AgentId = "agent-fixture", ProviderId = "provider-fixture",
        });
        db.PortalMaintenanceOperations.Add(new PortalMaintenanceOperation
        {
            MatchId = match.MatchId, Kind = "capability_recovery", Status = "running",
            Phase = "restarting_sovereigns",
            PayloadJson = JsonSerializer.Serialize(new
            {
                incidentId = "incident-fixture", recompileDoctrine = true,
            }),
        });
        await db.SaveChangesAsync();
        bool? recompile = null;
        factory.ControlOverride = async (request, _) =>
        {
            var path = request.RequestUri!.AbsolutePath;
            object payload;
            if (path.EndsWith("/incidents"))
                payload = new { ok = true, incidents = Array.Empty<object>() };
            else if (path.EndsWith("/harness-runs") && request.Method == HttpMethod.Get)
                payload = new { ok = true, harness_runs = Array.Empty<object>() };
            else if (path.EndsWith("/harness-runs"))
            {
                using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync());
                recompile = body.RootElement.GetProperty("recompile_doctrine").GetBoolean();
                payload = new { ok = true, harness_run = new { run_id = "run-fixture" } };
            }
            else if (path.EndsWith("/" + match.MatchId))
                payload = new { ok = true,
                    match = new { match_id = match.MatchId, display_name = "Fixture", mode = "standard", status = "running", created_unix = 0, updated_unix = 0 },
                    seats = new[] { new { seat_index = 0, controller_kind = "agent", agent_id = "runtime-agent", status = "assigned", instance_id = "instance-fixture" } } };
            else throw new InvalidOperationException(path);
            return new HttpResponseMessage(HttpStatusCode.OK) { Content = JsonContent.Create(payload) };
        };
        var supervisor = ActivatorUtilities.CreateInstance<Smacx.Portal.Services.PortalMatchSupervisor>(
            scope.ServiceProvider);
        var control = scope.ServiceProvider.GetRequiredService<Smacx.Portal.Services.ControlPlaneClient>();
        await supervisor.EnsureAgentRunsAsync(db, control, match, CancellationToken.None);
        Assert.True(recompile);
    }

    [Theory]
    [InlineData("demotion")]
    [InlineData("forced_reset")]
    [InlineData("completed_reset")]
    [InlineData("deactivation")]
    public async Task AccountChangesRevokeOldHttpHubAndCircuitSessions(string change)
    {
        var csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        var bootstrap = (await File.ReadAllTextAsync(Path.Combine(dataRoot, "secrets", "bootstrap-token"))).Trim();
        await PostAsync<PortalSession>("api/auth/bootstrap",
            new BootstrapRequest(bootstrap, "StrongP1", "StrongP1"), csrf.Token);
        csrf = await GetDataAsync<CsrfTokenResponse>("api/auth/csrf");
        string userId;
        string oldStamp;
        await using (var scope = factory!.Services.CreateAsyncScope())
        {
            var users = scope.ServiceProvider.GetRequiredService<UserManager<ApplicationUser>>();
            var user = new ApplicationUser
            {
                UserName = "secondary", DisplayName = "Secondary", NormalizedDisplayName = "SECONDARY",
                GameHandle = "Secondary", NormalizedGameHandle = "SECONDARY",
                IsActive = true, EmailConfirmed = true,
            };
            Assert.True((await users.CreateAsync(user, "StrongP2")).Succeeded);
            Assert.True((await users.AddToRolesAsync(user, ["Member", "Administrator"])).Succeeded);
            userId = user.Id;
            oldStamp = await users.GetSecurityStampAsync(user);
        }
        using var secondary = factory!.CreateClient(new WebApplicationFactoryClientOptions
        { AllowAutoRedirect = false, HandleCookies = true });
        var secondaryCsrf = (await secondary.GetFromJsonAsync<ApiResponse<CsrfTokenResponse>>("api/auth/csrf"))!.Data!.Token;
        using var loginRequest = new HttpRequestMessage(HttpMethod.Post, "api/auth/login")
        { Content = JsonContent.Create(new LoginRequest("secondary", "StrongP2")) };
        loginRequest.Headers.Add("X-CSRF-TOKEN", secondaryCsrf);
        using var login = await secondary.SendAsync(loginRequest);
        Assert.Equal(HttpStatusCode.OK, login.StatusCode);
        var originalCookie = login.Headers.GetValues("Set-Cookie")
            .Single(value => value.StartsWith("smacx.fixture.session=", StringComparison.Ordinal)).Split(';')[0];
        using var before = await secondary.GetAsync("api/admin/users");
        Assert.Equal(HttpStatusCode.OK, before.StatusCode);

        var options = factory.Services.GetRequiredService<IOptions<IdentityOptions>>();
        var registry = factory.Services.GetRequiredService<AccountConnectionRegistry>();
        var principal = new ClaimsPrincipal(new ClaimsIdentity([
            new Claim(ClaimTypes.NameIdentifier, userId),
            new Claim(ClaimTypes.Name, "secondary"),
            new Claim(ClaimTypes.Role, "Administrator"),
            new Claim(options.Value.ClaimsIdentity.SecurityStampClaimType, oldStamp),
        ], IdentityConstants.ApplicationScheme));
        var streamGeneration = registry.Token(principal);
        await using var hubScope = factory.Services.CreateAsyncScope();
        var hubContext = new RevocationHubContext(principal);
        var hub = new LobbyHub(hubScope.ServiceProvider.GetRequiredService<ApplicationDbContext>(),
            factory.Services.GetRequiredService<WaitingLobbyPresenceTracker>(), registry)
        { Context = hubContext };
        await hub.OnConnectedAsync();
        using var circuit = new IdentityRevalidatingAuthenticationStateProvider(
            factory.Services.GetRequiredService<Microsoft.Extensions.Logging.ILoggerFactory>(),
            factory.Services.GetRequiredService<IServiceScopeFactory>(), options, registry);
        circuit.SetAuthenticationState(Task.FromResult(new AuthenticationState(principal)));
        Assert.True((await circuit.GetAuthenticationStateAsync()).User.Identity!.IsAuthenticated);

        if (change == "demotion")
        {
            var changed = await PostAsync<AdminUserSummary>($"api/admin/users/{userId}/administrator",
                new SetAdministratorRequest(false), csrf.Token);
            Assert.True(changed.Payload.Ok, changed.Payload.Error?.Message);
        }
        else if (change == "deactivation")
        {
            var changed = await PostAsync<AdminUserSummary>($"api/admin/users/{userId}/active",
                new SetAccountActiveRequest(false), csrf.Token);
            Assert.True(changed.Payload.Ok, changed.Payload.Error?.Message);
        }
        else
        {
            var ticket = await PostAsync<PasswordResetTicket>(
                $"api/admin/users/{userId}/password-reset", new { }, csrf.Token);
            Assert.True(ticket.Payload.Ok, ticket.Payload.Error?.Message);
            using var forced = await secondary.GetAsync("api/admin/users");
            Assert.Equal(HttpStatusCode.Unauthorized, forced.StatusCode);
            if (change == "completed_reset")
            {
                using var resetBrowser = factory.CreateClient(new WebApplicationFactoryClientOptions
                { AllowAutoRedirect = false, HandleCookies = true });
                var resetCsrf = (await resetBrowser.GetFromJsonAsync<ApiResponse<CsrfTokenResponse>>("api/auth/csrf"))!.Data!.Token;
                using var request = new HttpRequestMessage(HttpMethod.Post, "api/auth/reset/complete")
                { Content = JsonContent.Create(new CompletePasswordResetRequest(
                    "secondary", ticket.Payload.Data!.Token, "StrongP3", "StrongP3")) };
                request.Headers.Add("X-CSRF-TOKEN", resetCsrf);
                using var completed = await resetBrowser.SendAsync(request);
                Assert.Equal(HttpStatusCode.OK, completed.StatusCode);
                Assert.True((await completed.Content.ReadFromJsonAsync<ApiResponse<PortalSession>>())!.Data!.Authenticated);
            }
        }
        Assert.True(streamGeneration.IsCancellationRequested);
        Assert.True(hubContext.Aborted);
        Assert.False((await circuit.GetAuthenticationStateAsync()).User.Identity!.IsAuthenticated);
        // Exercise the exact pre-change cookie again, even if an earlier 401
        // already removed it from the original browser's cookie container.
        using var oldCookieBrowser = factory.CreateClient(new WebApplicationFactoryClientOptions
        { AllowAutoRedirect = false, HandleCookies = false });
        oldCookieBrowser.DefaultRequestHeaders.Add("Cookie", originalCookie);
        using var after = await oldCookieBrowser.GetAsync("api/admin/users");
        Assert.Equal(HttpStatusCode.Unauthorized, after.StatusCode);
        var lateContext = new RevocationHubContext(principal);
        var lateHub = new LobbyHub(hubScope.ServiceProvider.GetRequiredService<ApplicationDbContext>(),
            factory.Services.GetRequiredService<WaitingLobbyPresenceTracker>(), registry)
        { Context = lateContext };
        await lateHub.OnConnectedAsync();
        Assert.True(lateContext.Aborted); // authentication/registration race
        await hub.OnDisconnectedAsync(null);
        await lateHub.OnDisconnectedAsync(null);
    }

    private sealed class RevocationHubContext(ClaimsPrincipal principal) : HubCallerContext
    {
        public bool Aborted { get; private set; }
        public override string ConnectionId => "connection-" + principal.FindFirstValue(ClaimTypes.NameIdentifier);
        public override string? UserIdentifier => principal.FindFirstValue(ClaimTypes.NameIdentifier);
        public override ClaimsPrincipal? User => principal;
        public override IDictionary<object, object?> Items { get; } = new Dictionary<object, object?>();
        public override IFeatureCollection Features { get; } = new FeatureCollection();
        public override CancellationToken ConnectionAborted => CancellationToken.None;
        public override void Abort() => Aborted = true;
    }

    private async Task<T> GetDataAsync<T>(string path)
    {
        var response = await client!.GetFromJsonAsync<ApiResponse<T>>(path);
        Assert.NotNull(response);
        Assert.True(response.Ok, response.Error?.Message);
        return response.Data!;
    }

    private async Task<(HttpResponseMessage Response, ApiResponse<T> Payload)> PostAsync<T>(
        string path, object body, string csrfToken)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, path)
        {
            Content = JsonContent.Create(body),
        };
        request.Headers.Add("X-CSRF-TOKEN", csrfToken);
        var response = await client!.SendAsync(request);
        var payload = await response.Content.ReadFromJsonAsync<ApiResponse<T>>();
        Assert.NotNull(payload);
        return (response, payload);
    }

    private async Task<(HttpResponseMessage Response, ApiResponse<T> Payload)> PutAsync<T>(
        string path, object body, string csrfToken)
    {
        using var request = new HttpRequestMessage(HttpMethod.Put, path)
        {
            Content = JsonContent.Create(body),
        };
        request.Headers.Add("X-CSRF-TOKEN", csrfToken);
        var response = await client!.SendAsync(request);
        var payload = await response.Content.ReadFromJsonAsync<ApiResponse<T>>();
        Assert.NotNull(payload);
        return (response, payload);
    }

    private sealed class PortalFactory(string dataRoot) : WebApplicationFactory<Program>
    {
        public Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>>? ControlOverride { get; set; }
        private sealed class OverrideHandler(PortalFactory owner) : DelegatingHandler
        {
            protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token) =>
                owner.ControlOverride is { } handler ? handler(request, token) : base.SendAsync(request, token);
        }
        protected override void ConfigureWebHost(IWebHostBuilder builder)
        {
            builder.UseEnvironment("Testing");
            builder.ConfigureServices(services =>
            {
                services.PostConfigure<Smacx.Portal.Services.ControlPlaneOptions>(options =>
                    options.ServiceTokenFile = Path.Combine(dataRoot, "portal-service-token"));
                services.AddHttpClient<Smacx.Portal.Services.ControlPlaneClient>()
                    .AddHttpMessageHandler(() => new OverrideHandler(this));
            });
            builder.ConfigureAppConfiguration((_, configuration) => configuration.AddInMemoryCollection(
                new Dictionary<string, string?>
                {
                    ["PortalStorage:DataRoot"] = dataRoot,
                    ["ControlPlane:BaseUrl"] = "http://127.0.0.1:1/",
                    ["ControlPlane:ServiceTokenFile"] = Path.Combine(dataRoot, "portal-service-token"),
                }));
        }
    }
}
