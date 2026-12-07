// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Diagnostics;
using System.Net.Security;
using System.Runtime.ExceptionServices;
using System.Security.Authentication;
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
            Complete("post-trusted-root-verification");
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
            var category = $"trusted-root-acquisition; {family}";
            if (family == "http-tls")
            {
                category += $"; {observation.Finish(exception.GetType())}; {ClassifyTlsDetail(exception)}";
            }
            Complete(category);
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

    private static string ClassifyTlsDetail(Exception exception)
    {
        if (exception.InnerException is AuthenticationException { InnerException: null } authentication)
        {
            // The pinned runtime stores the certificate factory frame as text. Match
            // only the structured throw observed on macOS: explicit dispatch of
            // CertValidationFailed during the handshake.
            // https://github.com/dotnet/dotnet/blob/297acf930fb0f5c07fd4e51d78e521b4ad2e5d1f/src/runtime/src/libraries/System.Net.Security/src/System/Net/Security/SslStream.IO.cs
            var stack = new StackTrace(authentication, fNeedFileInfo: false);
            if (MatchesFrame(stack, 0, typeof(ExceptionDispatchInfo), nameof(ExceptionDispatchInfo.Throw), isStatic: false) &&
                MatchesFrame(stack, 1, typeof(ExceptionDispatchInfo), nameof(ExceptionDispatchInfo.Throw), isStatic: true) &&
                MatchesFrame(stack, 2, typeof(SslStream), "ForceAuthenticationAsync", isStatic: false))
            {
                return "certificate-policy-rejected";
            }
        }

        return "tls-detail-unknown";
    }

    private static bool MatchesFrame(StackTrace stack, int index, Type declaringType, string name, bool isStatic)
    {
        return stack.GetFrame(index)?.GetMethod() is { } method &&
            method.DeclaringType == declaringType && method.Name == name && method.IsStatic == isStatic;
    }

    private void Complete(string category)
    {
        lock (_gate)
        {
            if (!_overlappingCalls)
            {
                _category = category;
            }
            _activeCalls--;
        }
    }
}
