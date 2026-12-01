using System.Security.Claims;
using Microsoft.AspNetCore.Identity;
using Microsoft.Extensions.Options;

namespace Smacx.Portal.Services;

public sealed class AccountConnectionRegistry(IOptions<IdentityOptions>? options = null)
{
    private readonly object gate = new();
    private sealed record Generation(string Stamp, CancellationTokenSource Source);
    private readonly Dictionary<string, Generation> generations = new(StringComparer.Ordinal);

    public CancellationToken Token(ClaimsPrincipal? principal)
    {
        var claims = options?.Value.ClaimsIdentity ?? new ClaimsIdentityOptions();
        var userId = principal?.FindFirstValue(claims.UserIdClaimType);
        var stamp = principal?.FindFirstValue(claims.SecurityStampClaimType);
        return userId is null || stamp is null ? new CancellationToken(true) : Token(userId, stamp);
    }

    public CancellationToken Token(string userId, string securityStamp)
    {
        lock (gate)
        {
            if (!generations.TryGetValue(userId, out var generation))
                generations[userId] = generation = new(securityStamp, new CancellationTokenSource());
            // A request authenticated just before revocation must not join the
            // replacement generation with its old principal afterwards.
            return generation.Stamp == securityStamp ? generation.Source.Token : new CancellationToken(true);
        }
    }

    public void Revoke(string userId, string newSecurityStamp)
    {
        Generation? previous;
        lock (gate)
        {
            generations.TryGetValue(userId, out previous);
            generations[userId] = new(newSecurityStamp, new CancellationTokenSource());
        }
        if (previous is null) return;
        previous.Source.Cancel();
        previous.Source.Dispose();
    }
}
