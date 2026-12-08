// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Text.Json;
using System.Text.RegularExpressions;
using Aspire.Cli.Npm;

namespace Aspire.Cli.Tests.TestServices;

internal sealed class NpmProvenanceEvidence(NpmProvenanceStageLogger logger) : IDisposable
{
    private readonly NpmProvenanceDiagnostics _scope = new(logger.RecordDiagnostic);

    public string? Version { get; private set; }
    public bool CheckerEntered { get; set; }
    public bool CheckerReturned { get; set; }
    public ProvenanceVerificationOutcome? Outcome { get; set; }

    public void SetVersion(string version)
    {
        if (Regex.IsMatch(version, @"\A[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:-[0-9A-Za-z.-]{1,40})?\z", RegexOptions.CultureInvariant))
        {
            Version = version;
        }
    }

    public void Dispose()
    {
        _scope.Dispose();
        if (Environment.GetEnvironmentVariable("ASPIRE_PROVENANCE_EVIDENCE_FILE") is { Length: > 0 } path)
        {
            // This dedicated file is the only test-produced artifact eligible for upload.
            // The workflow independently validates every field and the original TRX outcome.
            File.WriteAllText(path, JsonSerializer.Serialize(new
            {
                Schema = 1,
                Version,
                CheckerEntered,
                CheckerReturned,
                Outcome = Outcome?.ToString(),
                logger.Stage,
                logger.DiagnosticsTruncated,
                logger.Diagnostics
            }));
        }
    }
}
