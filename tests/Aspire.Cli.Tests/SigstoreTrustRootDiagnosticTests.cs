// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Diagnostics;
using Aspire.Cli.Tests.TestServices;
using Sigstore;

namespace Aspire.Cli.Tests;

public class SigstoreTrustRootDiagnosticTests
{
    [Fact]
    public async Task SuccessfulAcquisitionForwardsTokenAndRootWithoutChangingAmbientActivity()
    {
        using var cancellation = new CancellationTokenSource();
        var root = new TrustedRoot();
        var ambient = Activity.Current;
        var provider = new CallbackTrustRootProvider(async token =>
        {
            await Task.Yield();
            Assert.Equal(cancellation.Token, token);
            Assert.Same(ambient, Activity.Current);
            return root;
        });
        var diagnostic = new SigstoreTrustRootDiagnostic(provider);

        Assert.Same(root, await diagnostic.GetTrustRootAsync(cancellation.Token));
        Assert.Equal("Playwright provenance diagnostic: sigstore-rejected; post-trusted-root-verification",
            diagnostic.Format("sigstore-rejected"));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task FailedAcquisitionRethrowsSameExceptionAndReportsOnlyFixedLabel(bool cancel)
    {
        using var cancellation = new CancellationTokenSource();
        if (cancel)
        {
            cancellation.Cancel();
        }

        const string sensitiveMessage = "sensitive trust-root provider details";
        Exception failure = cancel
            ? new OperationCanceledException(sensitiveMessage, cancellation.Token)
            : new InvalidOperationException(sensitiveMessage);
        var provider = new CallbackTrustRootProvider(token =>
        {
            Assert.Equal(cancellation.Token, token);
            return Task.FromException<TrustedRoot>(failure);
        });
        var diagnostic = new SigstoreTrustRootDiagnostic(provider);

        Assert.Same(failure, await Assert.ThrowsAnyAsync<Exception>(() => diagnostic.GetTrustRootAsync(cancellation.Token)));
        Assert.Equal("Playwright provenance diagnostic: sigstore-rejected; trusted-root-acquisition",
            diagnostic.Format("sigstore-rejected"));
        Assert.Equal("Playwright provenance diagnostic: bundle-deserialization", diagnostic.Format("bundle-deserialization"));
    }

    [Fact]
    public void ReportsUnknownWhenTrustRootAcquisitionWasNotObserved()
    {
        var diagnostic = new SigstoreTrustRootDiagnostic(new InMemoryTrustRootProvider(new TrustedRoot()));

        Assert.Equal("Playwright provenance diagnostic: sigstore-rejected; unknown", diagnostic.Format("sigstore-rejected"));
    }

    private sealed class CallbackTrustRootProvider(Func<CancellationToken, Task<TrustedRoot>> getTrustRoot) : ITrustRootProvider
    {
        public Task<TrustedRoot> GetTrustRootAsync(CancellationToken cancellationToken) => getTrustRoot(cancellationToken);
    }
}
