using System.Security.Claims;
using Microsoft.AspNetCore.Components.Authorization;
using Microsoft.AspNetCore.Components.Server;
using Microsoft.AspNetCore.Identity;
using Microsoft.Extensions.Options;
using Smacx.Portal.Data;
using Smacx.Portal.Services;

namespace Smacx.Portal.Components.Account;

// Cookie requests validate Identity on every request. Connected circuits also
// subscribe to explicit revocations; the timer remains a database backstop.
internal sealed class IdentityRevalidatingAuthenticationStateProvider
    : RevalidatingServerAuthenticationStateProvider
{
    private readonly IServiceScopeFactory scopeFactory;
    private readonly IOptions<IdentityOptions> options;
    private readonly AccountConnectionRegistry connections;
    private readonly object gate = new();
    private CancellationTokenRegistration registration;
    private long generation;
    private bool disposed;

    public IdentityRevalidatingAuthenticationStateProvider(
        ILoggerFactory loggerFactory, IServiceScopeFactory scopeFactory,
        IOptions<IdentityOptions> options, AccountConnectionRegistry connections)
        : base(loggerFactory)
    {
        this.scopeFactory = scopeFactory;
        this.options = options;
        this.connections = connections;
        AuthenticationStateChanged += ObserveState;
    }

    protected override TimeSpan RevalidationInterval => TimeSpan.FromMinutes(30);

    private void ObserveState(Task<AuthenticationState> task)
    {
        var version = Interlocked.Increment(ref generation);
        _ = RegisterRevocationAsync(task, version);
    }

    private async Task RegisterRevocationAsync(Task<AuthenticationState> task, long version)
    {
        try
        {
            var state = await task;
            lock (gate)
            {
                if (disposed || version != generation) return;
                registration.Unregister();
                if (state.User.Identity?.IsAuthenticated == true)
                    registration = connections.Token(state.User).Register(() => Revoke(version));
            }
        }
        catch
        {
            Revoke(version);
        }
    }

    private void Revoke(long version)
    {
        lock (gate)
        {
            if (disposed || version != generation) return;
            SetAuthenticationState(Task.FromResult(
                new AuthenticationState(new ClaimsPrincipal(new ClaimsIdentity()))));
        }
    }

    protected override async Task<bool> ValidateAuthenticationStateAsync(
        AuthenticationState authenticationState, CancellationToken cancellationToken)
    {
        await using var scope = scopeFactory.CreateAsyncScope();
        var users = scope.ServiceProvider.GetRequiredService<UserManager<ApplicationUser>>();
        var user = await users.GetUserAsync(authenticationState.User);
        if (user is null || !user.IsActive || user.MustResetPassword) return false;
        if (!users.SupportsUserSecurityStamp) return true;
        var principalStamp = authenticationState.User.FindFirstValue(
            options.Value.ClaimsIdentity.SecurityStampClaimType);
        return principalStamp == await users.GetSecurityStampAsync(user);
    }

    protected override void Dispose(bool disposing)
    {
        lock (gate)
        {
            disposed = true;
            Interlocked.Increment(ref generation);
            registration.Unregister();
            AuthenticationStateChanged -= ObserveState;
        }
        base.Dispose(disposing);
    }
}
