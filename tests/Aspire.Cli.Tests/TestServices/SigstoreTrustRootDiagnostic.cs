// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using Sigstore;
using Tuf;

namespace Aspire.Cli.Tests.TestServices;

internal sealed class SigstoreTrustRootDiagnostic(ITrustRootProvider inner) : ITrustRootProvider
{
    private string _category = "unknown";

    public async Task<TrustedRoot> GetTrustRootAsync(CancellationToken cancellationToken = default)
    {
        try
        {
            var root = await inner.GetTrustRootAsync(cancellationToken).ConfigureAwait(false);
            _category = "post-trusted-root-verification";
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
            _category = $"trusted-root-acquisition; {family}";
            throw;
        }
    }

    public string Format(string stage)
    {
        return stage == "sigstore-rejected"
            ? $"Playwright provenance diagnostic: {stage}; {_category}"
            : $"Playwright provenance diagnostic: {stage}";
    }
}
