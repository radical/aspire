// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.IO.Hashing;
using System.Net.Sockets;
using System.Security.Authentication;
using System.Text;
using Sigstore;
using Tuf;

namespace Aspire.Cli.Npm;

// Fork-only, opt-in observation of the original verifier calls. Never retain payloads,
// URLs, paths, exception messages, identities, or arbitrary verifier failure reasons.
internal sealed class NpmProvenanceDiagnostics : IDisposable
{
    private static readonly AsyncLocal<NpmProvenanceDiagnostics?> s_current = new();
    private readonly NpmProvenanceDiagnostics? _previous = s_current.Value;
    private readonly Action<Observation> _record;

    public NpmProvenanceDiagnostics(Action<Observation> record)
    {
        _record = record;
        s_current.Value = this;
    }

    internal sealed record ExceptionDetail(string Type, int HResult, int? HttpStatus, int? HttpError, int? SocketError, bool Authentication);

    internal sealed record Observation(
        string Stage,
        string Event,
        int? Length,
        string? XxHash3,
        int? Code,
        int? Count,
        bool? Success,
        ExceptionDetail[] Exceptions);

    public static void Record(string stage, string action, string? json = null, int? code = null, int? length = null, int? count = null, bool? success = null, Exception? exception = null)
    {
        if (s_current.Value is not { } current)
        {
            return;
        }

        var bytes = json is null ? null : Encoding.UTF8.GetBytes(json);
        current._record(new(stage, action, bytes?.Length ?? length,
            bytes is null ? null : Convert.ToHexString(XxHash3.Hash(bytes)),
            code, count, success, Describe(exception)));
    }

    private static ExceptionDetail[] Describe(Exception? exception)
    {
        var details = new List<ExceptionDetail>();
        for (var current = exception; current is not null && details.Count < 8; current = current.InnerException)
        {
            var name = current.GetType().FullName ?? "unknown";
            if (name.Length > 160 || !name.All(c => char.IsAsciiLetterOrDigit(c) || c is '.' or '+' or '_' or '`'))
            {
                name = "other";
            }
            details.Add(new(name, current.HResult,
                current is HttpRequestException { StatusCode: { } status } && (int)status is >= 100 and <= 599 ? (int)status : null,
                current is HttpRequestException http ? (int)http.HttpRequestError : null,
                current is SocketException socket ? (int)socket.SocketErrorCode : null,
                current is AuthenticationException));
        }

        return details.ToArray();
    }

    public static ITrustRootProvider CreateTrustRootProvider(ITufCache cache)
    {
        if (s_current.Value is null)
        {
            return new TufTrustRootProvider(TufTrustRootProvider.ProductionUrl, new() { Cache = cache });
        }

        // These are the v1.1.0 defaults, with only the repository boundary decorated:
        // https://github.com/mitchdenny/sigstore-dotnet/blob/v1.1.0/src/Sigstore/TrustRoot/TufTrustRootProvider.cs
        var repository = new DiagnosticRepository();
        try
        {
            var provider = new TufTrustRootProvider(TufTrustRootProvider.ProductionUrl,
                new() { Cache = cache, Repository = repository });
            return new DiagnosticTrustRootProvider(provider, repository);
        }
        catch (Exception exception)
        {
            Record("trusted-root", "initialize-threw", exception: exception);
            repository.Dispose();
            throw;
        }
    }

    public void Dispose() => s_current.Value = _previous;

    private sealed class DiagnosticTrustRootProvider(TufTrustRootProvider provider, DiagnosticRepository repository) : ITrustRootProvider, IDisposable
    {
        public async Task<TrustedRoot> GetTrustRootAsync(CancellationToken cancellationToken = default)
        {
            Record("trusted-root", "begin");
            try
            {
                // This call performs the actual refresh and TrustedRoot.Deserialize, not
                // a separate probe that might warm the cache or change retry behavior.
                var root = await provider.GetTrustRootAsync(cancellationToken).ConfigureAwait(false);
                Record("trusted-root", "returned", count: root.CertificateAuthorities.Count, success: true);
                return root;
            }
            catch (Exception exception)
            {
                Record("trusted-root", "threw", exception: exception);
                throw;
            }
        }

        public void Dispose()
        {
            provider.Dispose();
            // TufClient does not own an explicitly supplied repository in v1.1.0.
            repository.Dispose();
        }
    }

    private sealed class DiagnosticRepository : ITufRepository, IDisposable
    {
        private readonly HttpTufRepository _inner = new(TufTrustRootProvider.ProductionUrl, new Uri(TufTrustRootProvider.ProductionUrl, "targets/"));

        public Task<byte[]?> FetchMetadataAsync(string role, int? version = null, CancellationToken cancellationToken = default) =>
            FetchAsync(role is "root" or "timestamp" or "snapshot" or "targets" ? $"tuf-{role}" : "tuf-delegated",
                () => _inner.FetchMetadataAsync(role, version, cancellationToken));

        public Task<byte[]?> FetchTargetAsync(string targetPath, CancellationToken cancellationToken = default) =>
            FetchAsync("tuf-target", () => _inner.FetchTargetAsync(targetPath, cancellationToken));

        private static async Task<byte[]?> FetchAsync(string stage, Func<Task<byte[]?>> fetch)
        {
            Record(stage, "begin");
            try
            {
                var bytes = await fetch().ConfigureAwait(false);
                Record(stage, "returned", length: bytes?.Length, success: bytes is not null);
                return bytes;
            }
            catch (Exception exception)
            {
                Record(stage, "threw", exception: exception);
                throw;
            }
        }

        public void Dispose() => _inner.Dispose();
    }
}
