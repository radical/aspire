# Licensed to the .NET Foundation under one or more agreements.
# The .NET Foundation licenses this file to you under the MIT license.

"""Diagnostic-only overlay; never applied to the product/fix checkout."""

import json
import subprocess
from pathlib import Path

INCIDENT = "f78127d6deba38e5d27566627097faeb69f08cc2"
FIXTURE = "tests/Aspire.Hosting.Testing.Tests/DistributedApplicationFixtureOfT.cs"


def git(*args):
    return subprocess.check_output(["git", "--no-pager", "-C", "incident", *args],
                                   text=True, stderr=subprocess.PIPE).strip()


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"overlay anchor is not unique: {old[:80]!r}")
    return text.replace(old, new, 1)


def overlay_sources(fixture):
    fixture = replace_once(fixture, "using Microsoft.Extensions.Hosting;",
                           "using Microsoft.Extensions.DependencyInjection;\nusing Microsoft.Extensions.Hosting;\nusing Microsoft.Extensions.Logging;")
    fixture = replace_once(fixture, "        base.OnBuilderCreated(applicationBuilder);", """
        // Diagnostic overlay: only this fixture gets a private DCP namespace.
        // No resource-log subscription is added: that could change the race under investigation.
        if (typeof(TEntryPoint) == typeof(Projects.TestingAppHost1_AppHost)
            && Environment.GetEnvironmentVariable("FACTORY_TIMEOUT_DIAGNOSTICS") is { } folder)
        {
            applicationBuilder.Configuration["DcpPublisher:DiagnosticsLogFolder"] = Path.Combine(folder, "dcp");
            applicationBuilder.Configuration["DcpPublisher:DiagnosticsLogLevel"] = "debug";
            applicationBuilder.Configuration["DcpPublisher:PreserveExecutableLogs"] = "true";
            _factoryTimeoutFolder = folder;
            _factoryTimeoutInstance = Guid.NewGuid().ToString("N");
            _factoryTimeoutLogger = new FactoryTimeoutLoggerProvider(Path.Combine(folder, "forwarded.jsonl"));
            applicationBuilder.Services.AddLogging(logging => logging.AddProvider(_factoryTimeoutLogger));
            PublishFactoryTimeoutMarker(Path.Combine(folder, "fixture.json"), new
            {
                entryPoint = typeof(TEntryPoint).FullName,
                processId = Environment.ProcessId,
                instance = _factoryTimeoutInstance,
                observed = DateTimeOffset.UtcNow,
            });
        }
        base.OnBuilderCreated(applicationBuilder);""".lstrip("\n"))
    fixture = replace_once(fixture, "    async ValueTask IAsyncDisposable.DisposeAsync() => await DisposeAsync();",
                           """    async ValueTask IAsyncDisposable.DisposeAsync() => await DisposeAsync();

    private FactoryTimeoutLoggerProvider? _factoryTimeoutLogger;
    private string? _factoryTimeoutFolder;
    private string? _factoryTimeoutInstance;

    public override async ValueTask DisposeAsync()
    {
        try
        {
            await base.DisposeAsync().ConfigureAwait(false);
        }
        finally
        {
            _factoryTimeoutLogger?.Save();
            if (_factoryTimeoutFolder is { } folder)
            {
                try
                {
                    PublishFactoryTimeoutMarker(Path.Combine(folder, "fixture-ended.json"), new
                    {
                        entryPoint = typeof(TEntryPoint).FullName,
                        processId = Environment.ProcessId,
                        instance = _factoryTimeoutInstance,
                        observed = DateTimeOffset.UtcNow,
                    });
                }
                catch (Exception)
                {
                    // Missing shutdown evidence stays unknown; never mask the original disposal outcome.
                }
            }
        }
    }

    private static void PublishFactoryTimeoutMarker(string path, object marker)
    {
        // A poller must never see an empty/partial published marker. Rename within
        // the same private directory; a malformed published marker still fails closed.
        var pending = path + ".pending";
        File.WriteAllText(pending, System.Text.Json.JsonSerializer.Serialize(marker));
        File.Move(pending, path, overwrite: true);
    }

    // This passive sink proves only its lifetime and positively observed lines,
    // not the forwarder's or independent waiter's subscription. It adds no subscriber.
    private sealed class FactoryTimeoutLoggerProvider(string path) : ILoggerProvider, ILogger
    {
        private readonly object _lock = new();
        private readonly DateTimeOffset _opened = DateTimeOffset.UtcNow;
        private readonly List<string> _lines = [];
        private int _size;
        private bool _truncated;

        public ILogger CreateLogger(string categoryName)
            => categoryName.EndsWith(".Resources.mywebapp1", StringComparison.Ordinal)
                ? this : Microsoft.Extensions.Logging.Abstractions.NullLogger.Instance;

        public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;

        public bool IsEnabled(LogLevel logLevel) => logLevel >= LogLevel.Information;

        public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception, Func<TState, Exception?, string> formatter)
        {
            lock (_lock)
            {
                if (_size >= 65536 || _lines.Count >= 256)
                {
                    _truncated = true;
                    return;
                }
                try
                {
                    var content = formatter(state, exception);
                    var truncated = content.Length > 4096;
                    _truncated |= truncated;
                    content = truncated ? content[..4096] : content;
                    var line = System.Text.Json.JsonSerializer.Serialize(new { observed = DateTimeOffset.UtcNow, kind = "line", content, truncated });
                    var size = System.Text.Encoding.UTF8.GetByteCount(line);
                    if (_size + size > 65536)
                    {
                        _truncated = true;
                        return;
                    }
                    _size += size;
                    _lines.Add(line);
                }
                catch (Exception)
                {
                    _truncated = true;
                }
            }
        }

        // The fixture flushes after its existing shutdown, not during DI disposal.
        public void Dispose()
        {
        }

        public void Save()
        {
            lock (_lock)
            {
                try
                {
                    var records = new List<string>
                    {
                        System.Text.Json.JsonSerializer.Serialize(new { observed = _opened, kind = "provider_opened", content = "mywebapp1", truncated = false }),
                    };
                    records.AddRange(_lines);
                    records.Add(System.Text.Json.JsonSerializer.Serialize(new { observed = DateTimeOffset.UtcNow, kind = "provider_closed", content = "", truncated = _truncated }));
                    File.WriteAllLines(path, records);
                }
                catch (Exception)
                {
                    // A missing trace is an explicit collector gap, not a changed test result.
                }
            }
        }
    }""")
    return {FIXTURE: fixture}


def prepare(evidence, scratch):
    if git("rev-parse", "HEAD") != INCIDENT or git("status", "--porcelain"):
        raise ValueError("overlay requires a clean, exact incident checkout")
    # Verify the incident's unique class fixture, not a same-name builder resource.
    declarations = git("grep", "-l", "DistributedApplicationFixture<Projects.TestingAppHost1_AppHost>",
                       "HEAD", "--", "tests")
    if declarations != "HEAD:tests/Aspire.Hosting.Testing.Tests/TestingFactoryTests.cs":
        raise ValueError("target fixture declaration is ambiguous")
    sources = overlay_sources(Path("incident", FIXTURE).read_text())
    receipt = {"incident": INCIDENT, "overlay": git_blob(Path(__file__)), "files": {}}
    for path, content in sources.items():
        target = Path("incident", path)
        original = git("hash-object", path)
        target.write_text(content)
        receipt["files"][path] = {"original": original, "overlaid": git("hash-object", path)}
    scratch.mkdir(mode=0o700)
    (scratch / "dcp").mkdir()
    (evidence / "overlay.json").write_text(json.dumps(receipt, indent=2) + "\n")
    return receipt


def git_blob(path):
    return subprocess.check_output(["git", "--no-pager", "hash-object", str(path)],
                                   text=True, stderr=subprocess.PIPE).strip()


def verify(evidence):
    receipt = json.loads((evidence / "overlay.json").read_text())
    if not isinstance(receipt, dict) or not isinstance(receipt.get("files"), dict):
        raise ValueError("invalid diagnostic overlay receipt")
    if (git("rev-parse", "HEAD") != INCIDENT or receipt.get("incident") != INCIDENT
            or receipt.get("overlay") != git_blob(Path(__file__))
            or set(receipt.get("files", {})) != {FIXTURE}
            or set(git("diff", "--name-only").splitlines()) != {FIXTURE}
            or git("diff", "--cached", "--name-only")
            or git("ls-files", "--others", "--exclude-standard")):
        raise ValueError("incident or diagnostic overlay identity drifted")
    for path, item in receipt["files"].items():
        if not isinstance(item, dict) or not all(isinstance(item.get(key), str) for key in ("original", "overlaid")):
            raise ValueError("invalid diagnostic overlay file identity")
        if (git("rev-parse", f"HEAD:{path}") != item["original"]
                or git("hash-object", path) != item["overlaid"]):
            raise ValueError(f"diagnostic overlay changed: {path}")
    return receipt
