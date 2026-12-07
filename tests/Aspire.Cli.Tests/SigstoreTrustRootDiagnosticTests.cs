// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Diagnostics;
using System.Diagnostics.Metrics;
using System.Net;
using System.Net.Security;
using System.Net.Sockets;
using System.Reflection;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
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
    [InlineData(HttpRequestError.SecureConnectionError, null, "http-tls; unknown; tls-detail-unknown")]
    [InlineData(HttpRequestError.ConnectionError, null, "http-connect")]
    [InlineData(HttpRequestError.InvalidResponse, null, "http-other")]
    public async Task HttpAcquisitionFailureReportsFamilyWithoutRequestDetails(HttpRequestError error, HttpStatusCode? statusCode, string family)
    {
        var failure = new HttpRequestException(error, SensitiveMessage, new InvalidOperationException("private HTTP inner details"), statusCode);
        await AssertAcquisitionFailureAsync(failure, family, CancellationToken.None);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task AmbiguousAuthenticationFailureDoesNotReportCertificatePolicyRejection(bool nestedIo)
    {
        var exception = new AuthenticationException(SensitiveMessage, nestedIo ? new IOException(SensitiveMessage) : null);
        var failure = new HttpRequestException(HttpRequestError.SecureConnectionError, SensitiveMessage, exception);
        await AssertAcquisitionFailureAsync(failure, "http-tls; unknown; tls-detail-unknown", TestContext.Current.CancellationToken);
    }

    [Fact]
    public async Task DefaultCertificatePolicyRejectionReportsTlsDetail()
    {
        Assert.SkipUnless(OperatingSystem.IsMacOS(), "This control verifies the macOS runtime's TLS throw path.");
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(TestContext.Current.CancellationToken);
        timeout.CancelAfter(TimeSpan.FromSeconds(30));
        var cancellationToken = timeout.Token;
        using var key = RSA.Create(2048);
        var request = new CertificateRequest("CN=localhost", key, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
        var now = DateTimeOffset.UtcNow;
        using var certificate = request.CreateSelfSigned(now.AddDays(-1), now.AddDays(1));
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        var endpoint = (IPEndPoint)listener.LocalEndpoint;
        using var client = new HttpClient(new SocketsHttpHandler { UseProxy = false });
        var pendingRequest = client.GetAsync(new Uri($"https://127.0.0.1:{endpoint.Port}/"), cancellationToken);
        using var connection = await listener.AcceptTcpClientAsync(cancellationToken);
        using var server = new SslStream(connection.GetStream());
        var handshake = server.AuthenticateAsServerAsync(
            new SslServerAuthenticationOptions { ServerCertificate = certificate }, cancellationToken);

        try
        {
            var failure = await Assert.ThrowsAsync<HttpRequestException>(() => pendingRequest);
            Assert.Equal(HttpRequestError.SecureConnectionError, failure.HttpRequestError);
            await AssertAcquisitionFailureAsync(failure, "http-tls; unknown; certificate-policy-rejected", cancellationToken);
        }
        finally
        {
            connection.Dispose();
            await handshake.ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing | ConfigureAwaitOptions.ContinueOnCapturedContext);
        }
    }

    [Fact]
    public async Task PinnedTufReportsMetadataRefreshWithoutChangingProviderFailureOrRequest()
    {
        var cancellationToken = TestContext.Current.CancellationToken;
        using var ambient = new Activity(nameof(PinnedTufReportsMetadataRefreshWithoutChangingProviderFailureOrRequest)).Start();
        var failure = new HttpRequestException(HttpRequestError.SecureConnectionError, SensitiveMessage);
        using var client = new HttpClient(new FailingTufTransport(failure, ambient));
        client.DefaultRequestHeaders.Add("X-Test-Header", "unchanged");
        var url = new Uri("https://example.invalid/");
        using var repository = new HttpTufRepository(client, url, url, false);
        using var provider = new TufTrustRootProvider(TufTrustRootProvider.ProductionUrl, new TufTrustRootProviderOptions
        {
            Cache = new InMemoryTufCache(),
            Repository = repository
        });

        Assert.Same(failure, await Assert.ThrowsAsync<HttpRequestException>(() => provider.GetTrustRootAsync(cancellationToken)));
        var diagnostic = new SigstoreTrustRootDiagnostic(provider);
        Assert.Same(failure, await Assert.ThrowsAsync<HttpRequestException>(() => diagnostic.GetTrustRootAsync(cancellationToken)));
        Assert.Same(ambient, Activity.Current);
        Assert.Equal("Playwright provenance diagnostic: sigstore-rejected; trusted-root-acquisition; http-tls; metadata-refresh; tls-detail-unknown",
            diagnostic.Format("sigstore-rejected"));
    }

    [Theory]
    [InlineData("refresh-failure target-failure", "metadata-refresh")]
    [InlineData("refresh target-failure", "delegated-metadata")]
    [InlineData("refresh fetch-failure", "target-fetch")]
    [InlineData("refresh", "unknown")]
    [InlineData("target-failure", "unknown")]
    [InlineData("target-failure refresh", "unknown")]
    [InlineData("refresh refresh target-failure", "unknown")]
    [InlineData("refresh target-failure fetch-failure", "unknown")]
    [InlineData("refresh target-success", "unknown")]
    [InlineData("refresh-failure fetch-failure", "unknown")]
    [InlineData("refresh cached-failure", "unknown")]
    [InlineData("refresh invalid-cache", "unknown")]
    [InlineData("refresh null-cache", "unknown")]
    [InlineData("refresh duplicate-cache", "unknown")]
    [InlineData("refresh conflicting-cache", "unknown")]
    [InlineData("refresh invalid-error", "unknown")]
    [InlineData("refresh null-error", "unknown")]
    [InlineData("refresh duplicate-error", "unknown")]
    [InlineData("wrong-refresh-error target-failure", "unknown")]
    [InlineData("refresh wrong-target-error", "unknown")]
    [InlineData("wrong-refresh-error wrong-target-error", "unknown")]
    [InlineData("refresh different-meter-target", "unknown")]
    [InlineData("namesake-refresh namesake-target", "unknown")]
    [InlineData("namesake-refresh refresh target-failure namesake-target", "delegated-metadata")]
    [InlineData("refresh wrong-unit-target", "unknown")]
    [InlineData("extra-refresh-tag target-failure", "unknown")]
    [InlineData("refresh extra-target-tag", "unknown")]
    [InlineData("refresh reversed-fetch-tags", "unknown")]
    [InlineData("refresh unexpected-refresh-cache target-failure", "unknown")]
    public async Task TlsPhaseRequiresAnUnambiguousOrderedPair(string records, string phase)
    {
        using var meter = CreateTufFixtureMeter();
        using var differentMeter = CreateTufFixtureMeter();
        using var namesake = new Meter(TufTelemetry.MeterName);
        var refresh = meter.CreateHistogram<double>("tuf.metadata.refresh.duration", "s");
        var target = meter.CreateHistogram<double>("tuf.target.get.duration", "s");
        var differentMeterTarget = differentMeter.CreateHistogram<double>("tuf.target.get.duration", "s");
        var wrongUnitTarget = meter.CreateHistogram<double>("tuf.target.get.duration", "ms");
        var namesakeRefresh = namesake.CreateHistogram<double>("tuf.metadata.refresh.duration", "s");
        var namesakeTarget = namesake.CreateHistogram<double>("tuf.target.get.duration", "s");
        KeyValuePair<string, object?> error = new("error.type", typeof(HttpRequestException).FullName);
        KeyValuePair<string, object?> wrongError = new("error.type", typeof(IOException).FullName);
        KeyValuePair<string, object?> extra = new("fixture.extra", true);
        KeyValuePair<string, object?> cacheMiss = new("tuf.target.cache_hit", false);
        KeyValuePair<string, object?> cacheHit = new("tuf.target.cache_hit", true);
        var failure = new HttpRequestException(HttpRequestError.SecureConnectionError, SensitiveMessage);
        var diagnostic = new SigstoreTrustRootDiagnostic(new CallbackTrustRootProvider(async _ =>
        {
            await Task.Yield();
            foreach (var record in records.Split(' '))
            {
                switch (record)
                {
                    case "refresh": refresh.Record(1); break;
                    case "refresh-failure": refresh.Record(1, error); break;
                    case "target-failure": target.Record(1, error); break;
                    case "fetch-failure": target.Record(1, cacheMiss, error); break;
                    case "target-success": target.Record(1, cacheHit); break;
                    case "cached-failure": target.Record(1, cacheHit, error); break;
                    case "invalid-cache": target.Record(1, new("tuf.target.cache_hit", "false"), error); break;
                    case "null-cache": target.Record(1, new("tuf.target.cache_hit", null), error); break;
                    case "duplicate-cache": target.Record(1, cacheMiss, cacheMiss, error); break;
                    case "conflicting-cache": target.Record(1, cacheMiss, cacheHit, error); break;
                    case "invalid-error": target.Record(1, new KeyValuePair<string, object?>("error.type", false)); break;
                    case "null-error": target.Record(1, new KeyValuePair<string, object?>("error.type", null)); break;
                    case "duplicate-error": target.Record(1, error, error); break;
                    case "wrong-refresh-error": refresh.Record(1, wrongError); break;
                    case "wrong-target-error": target.Record(1, wrongError); break;
                    case "different-meter-target": differentMeterTarget.Record(1, error); break;
                    case "namesake-refresh": namesakeRefresh.Record(1); break;
                    case "namesake-target": namesakeTarget.Record(1, error); break;
                    case "wrong-unit-target": wrongUnitTarget.Record(1, error); break;
                    case "extra-refresh-tag": refresh.Record(1, extra); break;
                    case "extra-target-tag": target.Record(1, error, extra); break;
                    case "reversed-fetch-tags": target.Record(1, error, cacheMiss); break;
                    case "unexpected-refresh-cache": refresh.Record(1, cacheMiss); break;
                    default: throw new InvalidOperationException("Unrecognized test record.");
                }
            }

            throw failure;
        }));

        await AssertTlsPhaseAsync(diagnostic, failure, phase);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task OverlappingAcquisitionsAreIsolatedOrAmbiguous(bool sameDiagnostic)
    {
        var cancellationToken = TestContext.Current.CancellationToken;
        using var firstCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var meter = CreateTufFixtureMeter();
        var refresh = meter.CreateHistogram<double>("tuf.metadata.refresh.duration", "s");
        var target = meter.CreateHistogram<double>("tuf.target.get.duration", "s");
        KeyValuePair<string, object?> error = new("error.type", typeof(HttpRequestException).FullName);
        var failure = new HttpRequestException(HttpRequestError.SecureConnectionError, SensitiveMessage);
        var provider = new CallbackTrustRootProvider(async token =>
        {
            refresh.Record(1);
            if (token == firstCancellation.Token)
            {
                entered.SetResult();
                await release.Task.WaitAsync(token);
                target.Record(1, error);
            }
            else
            {
                target.Record(1, new("tuf.target.cache_hit", false), error);
            }

            throw failure;
        });
        var first = new SigstoreTrustRootDiagnostic(provider);
        var second = sameDiagnostic ? first : new SigstoreTrustRootDiagnostic(provider);
        var pending = first.GetTrustRootAsync(firstCancellation.Token);
        try
        {
            await entered.Task.WaitAsync(cancellationToken);
            // This measurement runs in the caller's context while the first listener is active.
            refresh.Record(1, error);
            if (sameDiagnostic)
            {
                Assert.Same(failure, await Assert.ThrowsAsync<HttpRequestException>(() => second.GetTrustRootAsync(cancellationToken)));
                Assert.Equal("Playwright provenance diagnostic: sigstore-rejected; unknown", second.Format("sigstore-rejected"));
            }
            else
            {
                await AssertTlsPhaseAsync(second, failure, "target-fetch");
            }
        }
        finally
        {
            release.SetResult();
        }

        Assert.Same(failure, await Assert.ThrowsAsync<HttpRequestException>(() => pending));
        if (sameDiagnostic)
        {
            Assert.Equal("Playwright provenance diagnostic: sigstore-rejected; unknown", first.Format("sigstore-rejected"));
        }
        else
        {
            AssertTlsPhase(first, "delegated-metadata");
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task MixedOverlapStaysUnknownUntilAFreshAcquisitionFinishes(bool nonTlsFailure)
    {
        var cancellationToken = TestContext.Current.CancellationToken;
        using var delayedCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var root = new TrustedRoot();
        var tls = new HttpRequestException(HttpRequestError.SecureConnectionError, SensitiveMessage);
        var other = new HttpRequestException(HttpRequestError.NameResolutionError, SensitiveMessage);
        using var meter = CreateTufFixtureMeter();
        var refresh = meter.CreateHistogram<double>("tuf.metadata.refresh.duration", "s");
        var target = meter.CreateHistogram<double>("tuf.target.get.duration", "s");
        var diagnostic = new SigstoreTrustRootDiagnostic(new CallbackTrustRootProvider(async token =>
        {
            if (token == delayedCancellation.Token)
            {
                entered.SetResult();
                await release.Task.WaitAsync(token);
                return nonTlsFailure ? throw other : root;
            }

            refresh.Record(1);
            target.Record(1, new KeyValuePair<string, object?>("error.type", typeof(HttpRequestException).FullName));
            throw tls;
        }));

        var pending = diagnostic.GetTrustRootAsync(delayedCancellation.Token);
        try
        {
            await entered.Task.WaitAsync(cancellationToken);
            Assert.Same(tls, await Assert.ThrowsAsync<HttpRequestException>(() => diagnostic.GetTrustRootAsync(cancellationToken)));
        }
        finally
        {
            release.SetResult();
        }

        if (nonTlsFailure)
        {
            Assert.Same(other, await Assert.ThrowsAsync<HttpRequestException>(() => pending));
        }
        else
        {
            Assert.Same(root, await pending);
        }

        Assert.Equal("Playwright provenance diagnostic: sigstore-rejected; unknown", diagnostic.Format("sigstore-rejected"));
        await AssertTlsPhaseAsync(diagnostic, tls, "delegated-metadata");
    }

    [Fact]
    public async Task ReentrantAcquisitionDoesNotPolluteTheOuterCallbackSequence()
    {
        using var meter = CreateTufFixtureMeter();
        var refresh = meter.CreateHistogram<double>("tuf.metadata.refresh.duration", "s");
        var target = meter.CreateHistogram<double>("tuf.target.get.duration", "s");
        KeyValuePair<string, object?> error = new("error.type", typeof(HttpRequestException).FullName);
        var failure = new HttpRequestException(HttpRequestError.SecureConnectionError, SensitiveMessage);
        var nested = new SigstoreTrustRootDiagnostic(new CallbackTrustRootProvider(_ =>
        {
            refresh.Record(1, error);
            target.Record(1, error);
            return Task.FromException<TrustedRoot>(failure);
        }));
        var outer = new SigstoreTrustRootDiagnostic(new CallbackTrustRootProvider(async _ =>
        {
            refresh.Record(1);
            await AssertTlsPhaseAsync(nested, failure, "metadata-refresh");
            target.Record(1, error);
            throw failure;
        }));

        await AssertTlsPhaseAsync(outer, failure, "delegated-metadata");
    }

    [Fact]
    public async Task LateCallbacksFromCompletedInvocationCannotAffectTheNextInvocation()
    {
        var cancellationToken = TestContext.Current.CancellationToken;
        using var meter = CreateTufFixtureMeter();
        var refresh = meter.CreateHistogram<double>("tuf.metadata.refresh.duration", "s");
        var target = meter.CreateHistogram<double>("tuf.target.get.duration", "s");
        KeyValuePair<string, object?> error = new("error.type", typeof(HttpRequestException).FullName);
        var failure = new HttpRequestException(HttpRequestError.SecureConnectionError, SensitiveMessage);
        var releaseLateRecord = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        Task? lateRecord = null;
        var first = new SigstoreTrustRootDiagnostic(new CallbackTrustRootProvider(_ =>
        {
            // Capture the invocation context without completing its callback sequence.
            lateRecord = RecordLateAsync();
            refresh.Record(1, error);
            return Task.FromException<TrustedRoot>(failure);
        }));
        var second = new SigstoreTrustRootDiagnostic(new CallbackTrustRootProvider(async token =>
        {
            refresh.Record(1);
            releaseLateRecord.SetResult();
            await lateRecord!.WaitAsync(token);
            target.Record(1, error);
            throw failure;
        }));

        try
        {
            await AssertTlsPhaseAsync(first, failure, "unknown");
            await AssertTlsPhaseAsync(second, failure, "delegated-metadata");
            AssertTlsPhase(first, "unknown");
        }
        finally
        {
            releaseLateRecord.TrySetResult();
        }

        async Task RecordLateAsync()
        {
            await releaseLateRecord.Task.WaitAsync(cancellationToken);
            target.Record(1, error);
        }
    }

    private static Meter CreateTufFixtureMeter()
    {
        // A controlled publisher with the same public fingerprint as pinned TUF.
        var version = typeof(TufTelemetry).Assembly.GetCustomAttribute<AssemblyInformationalVersionAttribute>()?.InformationalVersion;
        return new Meter(TufTelemetry.MeterName, Assert.IsType<string>(version));
    }

    private static async Task AssertTlsPhaseAsync(SigstoreTrustRootDiagnostic diagnostic, HttpRequestException failure, string phase)
    {
        Assert.Same(failure, await Assert.ThrowsAsync<HttpRequestException>(() => diagnostic.GetTrustRootAsync(TestContext.Current.CancellationToken)));
        AssertTlsPhase(diagnostic, phase);
    }

    private static void AssertTlsPhase(SigstoreTrustRootDiagnostic diagnostic, string phase)
    {
        Assert.Equal($"Playwright provenance diagnostic: sigstore-rejected; trusted-root-acquisition; http-tls; {phase}; tls-detail-unknown",
            diagnostic.Format("sigstore-rejected"));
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

    private sealed class FailingTufTransport(HttpRequestException failure, Activity ambient) : HttpMessageHandler
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            await Task.Yield();
            Assert.Same(ambient, Activity.Current);
            Assert.Collection(request.Headers, header =>
            {
                Assert.Equal("X-Test-Header", header.Key);
                Assert.Equal("unchanged", Assert.Single(header.Value));
            });
            throw failure;
        }
    }
}
