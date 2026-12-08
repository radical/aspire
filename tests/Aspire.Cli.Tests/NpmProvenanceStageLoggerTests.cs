// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Net;
using System.Security.Authentication;
using Aspire.Cli.Npm;
using Aspire.Cli.Tests.TestServices;
using Aspire.Cli.Tests.Utils;
using Microsoft.Extensions.Logging;

namespace Aspire.Cli.Tests;

public class NpmProvenanceStageLoggerTests
{
    [Theory]
    [InlineData(LogLevel.Debug, "Attestation fetch failed for {PackageSpecifier}", "attestation-fetch")]
    [InlineData(LogLevel.Debug, "SLSA bundle extraction failed for {PackageSpecifier}: {Outcome}", "slsa-bundle-extraction")]
    [InlineData(LogLevel.Debug, "Failed to deserialize Sigstore bundle for {PackageSpecifier}", "sigstore-bundle-deserialization")]
    [InlineData(LogLevel.Warning, "Could not parse GitHub owner/repo from expected source repository: {ExpectedSourceRepository}", "source-repository-parsing")]
    [InlineData(LogLevel.Warning, "Sigstore verification failed for {PackageSpecifier}: {FailureReason}", "sigstore-verification-rejected")]
    [InlineData(LogLevel.Warning, "Sigstore verification threw an exception for {PackageSpecifier}", "sigstore-verification-threw")]
    [InlineData(LogLevel.Debug, "Signed npm subject verification failed for {PackageSpecifier}: {Outcome}", "signed-subject-verification")]
    [InlineData(LogLevel.Debug, "Failed to extract provenance data from verified result for {PackageSpecifier}", "verified-provenance-extraction")]
    [InlineData(LogLevel.Debug, "Provenance verification for {PackageSpecifier} completed with outcome {Outcome}", "provenance-field-verification")]
    public void MapsExactTerminalTemplateToStage(LogLevel level, string template, string expectedStage)
    {
        using var provider = new NpmProvenanceStageLogger();
        using var factory = provider.CreateFactory();
        var logger = factory.CreateLogger<SigstoreNpmProvenanceChecker>();

        WriteEvent(logger, level, template);
        WriteEvent(logger, level, template);

        Assert.Equal(expectedStage, provider.Stage);
    }

    [Fact]
    public void MissingMatchingEventLeavesStageUnknown()
    {
        using var provider = new NpmProvenanceStageLogger();
        using var factory = provider.CreateFactory();
        var logger = factory.CreateLogger<SigstoreNpmProvenanceChecker>();

        Assert.Equal("unknown", provider.Stage);
        WriteEvent(factory.CreateLogger("OtherCategory"), LogLevel.Debug, "Attestation fetch failed for {PackageSpecifier}");
        WriteEvent(logger, LogLevel.Warning, "Attestation fetch failed for {PackageSpecifier}");
        WriteEvent(logger, LogLevel.Debug, "Attestation fetch failed for example@1.0.0");
        WriteEvent(logger, LogLevel.Debug, "Fetching attestations from {Url}");

        Assert.Equal("unknown", provider.Stage);
    }

    [Fact]
    public void ConflictingEventsLeaveStageUnknownEvenAfterAnotherMatch()
    {
        using var provider = new NpmProvenanceStageLogger();
        using var factory = provider.CreateFactory();
        var logger = factory.CreateLogger<SigstoreNpmProvenanceChecker>();

        WriteEvent(logger, LogLevel.Debug, "Attestation fetch failed for {PackageSpecifier}");
        WriteEvent(logger, LogLevel.Warning, "Sigstore verification threw an exception for {PackageSpecifier}");
        Assert.Equal("unknown", provider.Stage);

        WriteEvent(logger, LogLevel.Debug, "Attestation fetch failed for {PackageSpecifier}");
        Assert.Equal("unknown", provider.Stage);
    }

    [Fact]
    public async Task RecordsBundleExtractionStageFromChecker()
    {
        using var provider = new NpmProvenanceStageLogger();
        using var diagnostics = new NpmProvenanceDiagnostics(provider.RecordDiagnostic);
        using var factory = provider.CreateFactory();
        using var response = new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent("invalid JSON") };
        using var client = new HttpClient(new MockHttpMessageHandler(response));
        var checker = new SigstoreNpmProvenanceChecker(client, factory.CreateLogger<SigstoreNpmProvenanceChecker>(),
            (_, _, _, _) => throw new InvalidOperationException("Verification must not run for malformed attestations."));

        var result = await checker.VerifyProvenanceAsync("example", "1.0.0", "https://github.com/example/example",
            ".github/workflows/publish.yml", "example-build-type", null, null, TestContext.Current.CancellationToken);

        Assert.Equal(ProvenanceVerificationOutcome.AttestationParseFailed, result.Outcome);
        Assert.Equal("slsa-bundle-extraction", provider.Stage);
        Assert.Collection(provider.Diagnostics,
            item => Assert.Equal(("attestation-fetch", "begin"), (item.Stage, item.Event)),
            item => Assert.Equal(("attestation-fetch", "response", 200), (item.Stage, item.Event, item.Code)),
            item =>
            {
                Assert.Equal(("attestation-fetch", "returned", 12), (item.Stage, item.Event, item.Length));
                Assert.Matches("^[0-9A-F]{16}$", item.XxHash3!);
            },
            item => Assert.Equal(("slsa-bundle-extraction", "begin", 12), (item.Stage, item.Event, item.Length)),
            item =>
            {
                Assert.Equal(("slsa-bundle-extraction", "threw"), (item.Stage, item.Event));
                Assert.StartsWith("System.Text.Json.", Assert.Single(item.Exceptions).Type);
            },
            item => Assert.Equal(("slsa-bundle-extraction", "returned", false), (item.Stage, item.Event, item.Success)));
    }

    [Fact]
    public async Task CapturesTransportTypesAndCodesWithoutChangingFetchFailure()
    {
        using var provider = new NpmProvenanceStageLogger();
        using var diagnostics = new NpmProvenanceDiagnostics(provider.RecordDiagnostic);
        using var factory = provider.CreateFactory();
        var exception = new HttpRequestException(HttpRequestError.SecureConnectionError, "private transport details",
            new AuthenticationException("private certificate details"));
        using var client = new HttpClient(new MockHttpMessageHandler(exception));
        var checker = new SigstoreNpmProvenanceChecker(client, factory.CreateLogger<SigstoreNpmProvenanceChecker>(),
            (_, _, _, _) => throw new InvalidOperationException("Verification must not run after fetch failure."));

        var result = await checker.VerifyProvenanceAsync("example", "1.0.0", "https://github.com/example/example",
            ".github/workflows/publish.yml", "example-build-type", null, null, TestContext.Current.CancellationToken);

        Assert.Equal(ProvenanceVerificationOutcome.AttestationFetchFailed, result.Outcome);
        Assert.Equal("attestation-fetch", provider.Stage);
        Assert.Collection(provider.Diagnostics,
            item => Assert.Equal(("attestation-fetch", "begin"), (item.Stage, item.Event)),
            item =>
            {
                Assert.Equal(("attestation-fetch", "threw"), (item.Stage, item.Event));
                Assert.Collection(item.Exceptions,
                    detail => Assert.Equal(new(typeof(HttpRequestException).FullName!, exception.HResult, null,
                        (int)HttpRequestError.SecureConnectionError, null, false), detail),
                    detail => Assert.Equal(new(typeof(AuthenticationException).FullName!, exception.InnerException!.HResult,
                        null, null, null, true), detail));
            });
    }

    private static void WriteEvent(ILogger logger, LogLevel level, string template)
    {
        // The stage depends on structured metadata, not rendered text or exception details.
        KeyValuePair<string, object?>[] state = [new("{OriginalFormat}", template)];
        logger.Log(level, default, state, new InvalidOperationException("not for assertion output"),
            (_, _) => throw new InvalidOperationException("The logger must not render the event."));
    }
}
