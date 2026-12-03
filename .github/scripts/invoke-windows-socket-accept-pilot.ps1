# Fork-only diagnostic for #22900. The source instrumentation is applied only to
# disposable checkouts; neither listener behavior nor test shutdown order changes.
param(
    [Parameter(Mandatory)] [string] $Checkout,
    [switch] $Historical,
    [switch] $InstrumentOnly
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Replace-Once([string] $Text, [string] $Before, [string] $After) {
    # PowerShell here-strings preserve the checkout's line endings; the C# text is already LF.
    $Before = $Before.Replace("`r`n", "`n")
    $After = $After.Replace("`r`n", "`n")
    $start = $Text.IndexOf($Before, [StringComparison]::Ordinal)
    if ($start -lt 0 -or $start -ne $Text.LastIndexOf($Before, [StringComparison]::Ordinal)) {
        throw "Expected one instrumentation anchor: $Before"
    }

    return $Text.Remove($start, $Before.Length).Insert($start, $After)
}

function Add-AcceptTrace {
    $path = (Resolve-Path 'src/Aspire.Hosting.Native.Server/Transport/SocketConnectionListener.cs').Path
    $text = [IO.File]::ReadAllText($path).Replace("`r`n", "`n")
    $rethrown = @'
                catch (Exception ex) when (ex is SocketException or OperationCanceledException)
                {
                    LogAcceptException(ex, lifetime.IsCancellationRequested, "rethrown");
                    throw;
                }
'@

    if ($Historical) {
        $accept = @'
                Socket socket;
                try
                {
                    socket = await listener.AcceptAsync(lifetime.Token).ConfigureAwait(false);
                }
'@
        $text = Replace-Once $text '                var socket = await listener.AcceptAsync(lifetime.Token).ConfigureAwait(false);' "$accept`n$rethrown"
    } else {
        $text = Replace-Once $text '                Socket socket;' "                var canceledAtAbortGuard = false;`n                Socket socket;"
        $text = Replace-Once $text 'ex.SocketErrorCode == SocketError.OperationAborted && lifetime.IsCancellationRequested)' `
            'ex.SocketErrorCode == SocketError.OperationAborted && (canceledAtAbortGuard = lifetime.IsCancellationRequested))'
        $anchor = '                    // Windows can report an aborted socket operation when shutdown races an accept.'
        # Record the value the guard used, even if cancellation begins just after it evaluates.
        $rethrown = $rethrown.Replace('lifetime.IsCancellationRequested, "rethrown"',
            'ex is SocketException { SocketErrorCode: SocketError.OperationAborted } ? canceledAtAbortGuard : lifetime.IsCancellationRequested, "rethrown"')
        $guarded = @'
                    LogAcceptException(ex, true, "guarded");
                    break;
                }
'@
        $text = Replace-Once $text "$anchor`n                    break;`n                }" "$anchor`n$guarded`n$rethrown"
    }

    $trace = @'
        void LogAcceptException(Exception exception, bool linkedTokenCanceled, string disposition)
        {
            var socketError = exception as SocketException;
            var timestamp = System.Diagnostics.Stopwatch.GetTimestamp();
            File.AppendAllText(Environment.GetEnvironmentVariable("ASPIRE_SOCKET_PILOT_TRACE") + ".accept",
                $"acceptTicks={timestamp} exception={exception.GetType().Name} socketError={socketError?.SocketErrorCode} nativeError={socketError?.NativeErrorCode} linkedTokenCanceled={linkedTokenCanceled} hostTokenCanceled={cancellationToken.IsCancellationRequested} disposition={disposition}{Environment.NewLine}");
        }

'@
    $anchor = '        async Task ServeAsync(Socket socket)'
    $text = Replace-Once $text $anchor "$trace`n$anchor"
    [IO.File]::WriteAllText($path, $text)
}

function Add-ShutdownTrace {
    $path = (Resolve-Path 'tests/Aspire.Hosting.Native.Core.Tests/TestServices/NativeSocketTestHost.cs').Path
    $text = [IO.File]::ReadAllText($path).Replace("`r`n", "`n")
    $before = @'
        await _lifetime.CancelAsync();
        try
'@
    $after = @'
        var statusAtDispose = _run.Status;
        var cancelStart = System.Diagnostics.Stopwatch.GetTimestamp();
        await _lifetime.CancelAsync();
        var cancelReturned = System.Diagnostics.Stopwatch.GetTimestamp();
        try
'@
    $text = Replace-Once $text $before $after
    $before = @'
            _listener.Dispose();
            _lifetime.Dispose();
'@
    $after = @'
            var listenerClosing = System.Diagnostics.Stopwatch.GetTimestamp();
            _listener.Dispose();
            _lifetime.Dispose();
            File.AppendAllText(Environment.GetEnvironmentVariable("ASPIRE_SOCKET_PILOT_TRACE") + ".shutdown",
                $"statusAtDispose={statusAtDispose} cancelStartTicks={cancelStart} cancelReturnedTicks={cancelReturned} listenerClosingTicks={listenerClosing} finalStatus={_run.Status}{Environment.NewLine}");
'@
    $text = Replace-Once $text $before $after
    [IO.File]::WriteAllText($path, $text)
}

function Invoke-FocusedTest([string] $Name, [string[]] $Methods, [int] $ExpectedTests) {
    $results = Join-Path $PWD "artifacts/socket-accept-pilot/$Name"
    New-Item -ItemType Directory -Path $results | Out-Null
    $env:ASPIRE_SOCKET_PILOT_TRACE = Join-Path $results 'socket-accept'
    $filter = @()
    foreach ($method in $Methods) {
        $filter += '--filter-method', "Aspire.Hosting.Native.Core.Tests.SocketConnectionListenerTests.$method"
    }

    Write-Host "Running $Name"
    try {
        ./dotnet.cmd test --project $project --no-build --no-restore --no-launch-profile -- `
            @filter --filter-not-trait 'quarantined=true' --filter-not-trait 'outerloop=true' `
            --results-directory $results --report-trx --report-trx-filename pilot.trx
        $testExit = $LASTEXITCODE
    } finally {
        foreach ($kind in 'accept', 'shutdown') {
            $trace = "$env:ASPIRE_SOCKET_PILOT_TRACE.$kind"
            if (Test-Path -LiteralPath $trace) { Get-Content -LiteralPath $trace }
            elseif ($kind -eq 'accept') { Write-Host 'No accept exception was recorded.' }
            else { Write-Host 'No fixture shutdown was recorded.' }
        }
    }

    [xml] $trx = Get-Content -LiteralPath (Join-Path $results 'pilot.trx') -Raw
    $executed = $trx.TestRun.ResultSummary.Counters.executed
    if ($executed -ne $ExpectedTests) { throw "Expected $ExpectedTests tests, ran $executed (exit $testExit)." }
    if ($Name -eq 'capacity' -and -not (Test-Path -LiteralPath "$env:ASPIRE_SOCKET_PILOT_TRACE.shutdown")) {
        throw 'Fixture shutdown trace is missing.'
    }
    if ($testExit -ne 0) { throw "The focused tests failed with exit code $testExit." }
}

Push-Location -LiteralPath $Checkout
try {
    if (-not $InstrumentOnly -and (-not $IsWindows -or [Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64')) {
        throw 'This pilot requires Windows x64.'
    }
    Add-AcceptTrace
    Add-ShutdownTrace
    if ($InstrumentOnly) { return }

    $project = Join-Path $PWD 'tests/Aspire.Hosting.Native.Core.Tests/Aspire.Hosting.Native.Core.Tests.csproj'
    $env:DOTNET_ROOT = Join-Path $PWD '.dotnet'
    $env:PATH = "$env:DOTNET_ROOT;$env:PATH"
    $env:MSBUILDTERMINALLOGGER = 'false'
    ./build.cmd -restore -ci -build -projects $project /p:InstallBrowsersForPlaywright=false
    if ($LASTEXITCODE -ne 0) { throw "Test project build failed with exit code $LASTEXITCODE." }
    ./dotnet.cmd --info
    if ($LASTEXITCODE -ne 0) { throw "Reading .NET SDK information failed with exit code $LASTEXITCODE." }

    try {
        Invoke-FocusedTest capacity 'CapacityRejectsExcessConnectionsWithoutStoppingTheListener' 1
    } finally {
        if (-not $Historical) {
            Invoke-FocusedTest controls @('AcceptErrorsAreIgnoredOnlyForAbortedShutdown', 'SynchronousAcceptAbortDuringShutdownStopsListener') 4
        }
    }
} finally {
    Pop-Location
}
