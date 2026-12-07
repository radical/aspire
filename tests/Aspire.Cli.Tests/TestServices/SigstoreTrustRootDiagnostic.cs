// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using Sigstore;

namespace Aspire.Cli.Tests.TestServices;

internal sealed class SigstoreTrustRootDiagnostic(ITrustRootProvider inner) : ITrustRootProvider
{
    private bool? _acquired;

    public async Task<TrustedRoot> GetTrustRootAsync(CancellationToken cancellationToken = default)
    {
        try
        {
            var root = await inner.GetTrustRootAsync(cancellationToken).ConfigureAwait(false);
            _acquired = true;
            return root;
        }
        catch
        {
            _acquired = false;
            throw;
        }
    }

    public string Format(string stage)
    {
        var category = _acquired switch
        {
            true => "post-trusted-root-verification",
            false => "trusted-root-acquisition",
            null => "unknown"
        };
        return stage == "sigstore-rejected"
            ? $"Playwright provenance diagnostic: {stage}; {category}"
            : $"Playwright provenance diagnostic: {stage}";
    }
}
