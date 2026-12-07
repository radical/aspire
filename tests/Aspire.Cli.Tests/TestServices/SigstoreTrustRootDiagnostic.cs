// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using Sigstore;
using Tuf;

namespace Aspire.Cli.Tests.TestServices;

internal sealed class SigstoreTrustRootDiagnostic(ITrustRootProvider inner) : ITrustRootProvider
{
    private readonly object _gate = new();
    private int _activeCalls;
    private bool _overlappingCalls;
    private string _category = "unknown";

    public async Task<TrustedRoot> GetTrustRootAsync(CancellationToken cancellationToken = default)
    {
        using var observation = new TufAcquisitionObservation();
        lock (_gate)
        {
            _overlappingCalls = ++_activeCalls > 1;
            if (_overlappingCalls)
            {
                // The output slot belongs to the decorator, not to an individual caller.
                _category = "unknown";
            }
        }

        try
        {
            var root = await inner.GetTrustRootAsync(cancellationToken).ConfigureAwait(false);
            Complete("post-trusted-root-verification", phase: null);
            return root;
        }
        catch (Exception exception)
        {
            var family = exception switch
            {
                TufExpiredException => "tuf-expired",
                TufException => "tuf-protocol-or-missing",
                HttpRequestException { StatusCode: not null } => "http-response",
                HttpRequestException { HttpRequestError: HttpRequestError.NameResolutionError } => "http-dns",
                HttpRequestException { HttpRequestError: HttpRequestError.SecureConnectionError } => "http-tls",
                HttpRequestException { HttpRequestError: HttpRequestError.ConnectionError } => "http-connect",
                HttpRequestException => "http-other",
                OperationCanceledException when cancellationToken.IsCancellationRequested => "caller-cancelled",
                OperationCanceledException { InnerException: TimeoutException } => "timeout",
                OperationCanceledException => "other-cancellation",
                _ => "unknown"
            };
            var phase = family == "http-tls" ? observation.Finish(exception.GetType()) : null;
            Complete($"trusted-root-acquisition; {family}", phase);
            throw;
        }
    }

    public string Format(string stage)
    {
        lock (_gate)
        {
            return stage == "sigstore-rejected"
                ? $"Playwright provenance diagnostic: {stage}; {_category}"
                : $"Playwright provenance diagnostic: {stage}";
        }
    }

    private void Complete(string category, string? phase)
    {
        lock (_gate)
        {
            if (!_overlappingCalls)
            {
                _category = phase is null ? category : $"{category}; {phase}";
            }
            _activeCalls--;
        }
    }
}
