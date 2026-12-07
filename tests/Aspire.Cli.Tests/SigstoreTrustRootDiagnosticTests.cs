// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Diagnostics;
using System.Net;
using Aspire.Cli.Tests.TestServices;
using Sigstore;
using Tuf;

namespace Aspire.Cli.Tests;

public class SigstoreTrustRootDiagnosticTests
{
    private const string SensitiveMessage = "provider details at https://example.invalid/private/trusted_root.json";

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

    [Fact]
    public async Task UnrecognizedAcquisitionFailureReportsUnknownWithoutUnwrapping()
    {
        var failure = new InvalidOperationException(SensitiveMessage, new TufException("private inner TUF details"));
        await AssertAcquisitionFailureAsync(failure, "unknown", CancellationToken.None);
    }

    [Theory]
    [InlineData(true, "tuf-expired")]
    [InlineData(false, "tuf-protocol-or-missing")]
    public async Task TufAcquisitionFailureReportsFamilyWithoutMetadata(bool expired, string family)
    {
        TufException failure = expired
            ? new TufExpiredException("private-delegated-role", DateTimeOffset.UnixEpoch)
            : new TufException(SensitiveMessage, new InvalidOperationException("private TUF inner details"));
        await AssertAcquisitionFailureAsync(failure, family, CancellationToken.None);
    }

    [Theory]
    [InlineData(true, false, "caller-cancelled")]
    [InlineData(false, false, "timeout")]
    [InlineData(false, true, "other-cancellation")]
    public async Task CancelledAcquisitionUsesCallerStateAndOnlyDirectTimeout(bool cancelCaller, bool wrapTimeout, string family)
    {
        using var callerCancellation = new CancellationTokenSource();
        using var exceptionCancellation = new CancellationTokenSource();
        if (cancelCaller)
        {
            callerCancellation.Cancel();
        }
        else
        {
            exceptionCancellation.Cancel();
        }

        var timeout = new TimeoutException("private timeout details");
        Exception innerException = wrapTimeout ? new InvalidOperationException("private wrapper details", timeout) : timeout;
        var failure = new OperationCanceledException(SensitiveMessage, innerException, exceptionCancellation.Token);
        await AssertAcquisitionFailureAsync(failure, family, callerCancellation.Token);
    }

    [Fact]
    public void ReportsUnknownWhenTrustRootAcquisitionWasNotObserved()
    {
        var diagnostic = new SigstoreTrustRootDiagnostic(new InMemoryTrustRootProvider(new TrustedRoot()));

        Assert.Equal("Playwright provenance diagnostic: sigstore-rejected; unknown", diagnostic.Format("sigstore-rejected"));
    }

    [Theory]
    [InlineData(HttpRequestError.NameResolutionError, HttpStatusCode.ServiceUnavailable, "http-response")]
    [InlineData(HttpRequestError.NameResolutionError, null, "http-dns")]
    [InlineData(HttpRequestError.SecureConnectionError, null, "http-tls")]
    [InlineData(HttpRequestError.ConnectionError, null, "http-connect")]
    [InlineData(HttpRequestError.InvalidResponse, null, "http-other")]
    public async Task HttpAcquisitionFailureReportsFamilyWithoutRequestDetails(HttpRequestError error, HttpStatusCode? statusCode, string family)
    {
        var failure = new HttpRequestException(error, SensitiveMessage, new InvalidOperationException("private HTTP inner details"), statusCode);
        await AssertAcquisitionFailureAsync(failure, family, CancellationToken.None);
    }

    private static async Task AssertAcquisitionFailureAsync(Exception failure, string family, CancellationToken cancellationToken)
    {
        var provider = new CallbackTrustRootProvider(token =>
        {
            Assert.Equal(cancellationToken, token);
            return Task.FromException<TrustedRoot>(failure);
        });
        var diagnostic = new SigstoreTrustRootDiagnostic(provider);

        Assert.Same(failure, await Assert.ThrowsAnyAsync<Exception>(() => diagnostic.GetTrustRootAsync(cancellationToken)));
        Assert.Equal($"Playwright provenance diagnostic: sigstore-rejected; trusted-root-acquisition; {family}",
            diagnostic.Format("sigstore-rejected"));
        Assert.Equal("Playwright provenance diagnostic: bundle-deserialization", diagnostic.Format("bundle-deserialization"));
    }

    private sealed class CallbackTrustRootProvider(Func<CancellationToken, Task<TrustedRoot>> getTrustRoot) : ITrustRootProvider
    {
        public Task<TrustedRoot> GetTrustRootAsync(CancellationToken cancellationToken) => getTrustRoot(cancellationToken);
    }
}
