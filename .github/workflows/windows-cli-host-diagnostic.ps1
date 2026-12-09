# Licensed to the .NET Foundation under one or more agreements.
# The .NET Foundation licenses this file to you under the MIT license.

param([switch] $FunctionsOnly)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# MTP 2.4.0 sources, including the async ISO-UTC logger and lifecycle messages:
# https://github.com/microsoft/testfx/tree/a81dff85c81f88b1cd0421619225b1037341d201/src/Platform
# The synchronous logger has a different timestamp format; deliberately fail closed
# if that format or the selected host changes. Never copy a log message to the receipt.
function Read-HostLifecycle([string] $Text) {
    $category = 'Microsoft\.Testing\.Platform\.Hosts\.TestHostControllersTestHost'
    # IClock.UtcNow is DateTimeOffset: the pinned async logger emits +00:00,
    # while the synthetic fixture can also use DateTime's equivalent Z form.
    $prefix = "(?m)^(?<utc>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}(?:Z|\+00:00)) $category "
    $starts = [regex]::Matches($Text, "${prefix}DEBUG Started test host process '(?<id>[1-9]\d*)' HasExited: (?<exited>False|True)\r?$")
    $exits = [regex]::Matches($Text, "${prefix}DEBUG Fire OnTestHostProcessExitedAsync: ExitCode: (?<code>-?\d+)\r?$")
    $cancels = [regex]::Matches($Text, "${prefix}DEBUG Test host execution was canceled; terminating the test host\r?$")
    # The warning is ONE multiline log record, not independently timestamped fields:
    #   Test host did not exit gracefully.
    #     OS exit code: '-1'
    #     IPC-reported exit code: '<not received>'
    #     TestHostCompletedRequest received: 'False'
    #     PID: '1232'
    #     CancellationRequested: 'False'
    $warnings = [regex]::Matches($Text,
        "${prefix}WARNING Test host did not exit gracefully\.\r?\n\s+OS exit code: '(?<code>-?\d+)'\r?\n\s+IPC-reported exit code: '(?:-?\d+|<not received>)'\r?\n\s+TestHostCompletedRequest received: '(?:True|False)'\r?\n\s+PID: '(?<id>[1-9]\d*)'\r?\n\s+CancellationRequested: '(?<cancel>True|False)'\r?$")
    $warningHeaders = [regex]::Matches($Text, "${prefix}WARNING Test host did not exit gracefully\.").Count
    if ($starts.Count -ne 1 -or $exits.Count -ne 1 -or $cancels.Count -gt 1 -or
        $warnings.Count -gt 1 -or $warningHeaders -ne $warnings.Count) {
        throw 'Invalid lifecycle.'
    }
    $start = $starts[0]
    $exitRecord = $exits[0]
    $hostId = [int]$start.Groups['id'].Value
    $exitCode = [int]$exitRecord.Groups['code'].Value
    $started = [datetimeoffset]::Parse($start.Groups['utc'].Value).UtcDateTime
    $exited = [datetimeoffset]::Parse($exitRecord.Groups['utc'].Value).UtcDateTime
    if ($start.Groups['exited'].Value -ne 'False' -or $exited -lt $started) {
        throw 'Invalid lifecycle.'
    }
    $warning = $warnings.Count -eq 1
    $cancelRequested = $null
    if ($warning) {
        if ([int]$warnings[0].Groups['id'].Value -ne $hostId -or
            [int]$warnings[0].Groups['code'].Value -ne $exitCode) {
            throw 'Conflicting lifecycle.'
        }
        $cancelRequested = $warnings[0].Groups['cancel'].Value -eq 'True'
    }
    $cancelUtc = if ($cancels.Count) { [datetimeoffset]::Parse($cancels[0].Groups['utc'].Value).UtcDateTime } else { $null }
    return @{
        hostId = $hostId; exitCode = $exitCode; startedUtc = $started; exitedUtc = $exited
        ungraceful = $warning; cancellationRequested = $cancelRequested; cancelUtc = $cancelUtc
    }
}

function Get-ProcessCorrelation($Events, $Lifecycle, [datetime] $WindowStart, [datetime] $WindowEnd) {
    $records = @($Events | Where-Object { $_.processId -eq $Lifecycle.hostId })
    $starts = @($records | Where-Object { $_.kind -eq 'start' })
    $stops = @($records | Where-Object { $_.kind -eq 'stop' })
    $preProbe = $script:preProbeId -gt 0 -and $Lifecycle.hostId -eq $script:preProbeId
    # Pre-probe only: -1 unchecked, 0 checked/pass, OR of every failed predicate:
    # 1 start count, 2 stop count, 4 parent disagreement, 8 start before window,
    # 16 stop after window, 32 start after stop, 64 MTP/start skew >5s,
    # 128 lifecycle start after stop, 256 lifecycle exit <stop-1s,
    # 512 lifecycle exit after window, 1024 signed exit-code disagreement.
    # Keep raw pre-probe IDs and timestamps private.
    $failures = 0
    if ($starts.Count -ne 1) { $failures = $failures -bor 1 }
    if ($stops.Count -ne 1) { $failures = $failures -bor 2 }
    # Multiple starts/stops mean PID reuse, duplicate delivery, or ambiguous coverage.
    if ($failures -ne 0) {
        if ($preProbe) { $state.collectorPreProbeCorrelationFailures = $failures }
        throw 'Ambiguous process.'
    }
    $start = $starts[0]
    $stop = $stops[0]
    if ($start.parentId -ne $stop.parentId) { $failures = $failures -bor 4 }
    if ($start.utc -lt $WindowStart) { $failures = $failures -bor 8 }
    if ($stop.utc -gt $WindowEnd) { $failures = $failures -bor 16 }
    if ($start.utc -gt $stop.utc) { $failures = $failures -bor 32 }
    if ([math]::Abs(($Lifecycle.startedUtc - $start.utc).TotalSeconds) -gt 5) { $failures = $failures -bor 64 }
    if ($Lifecycle.startedUtc -gt $stop.utc) { $failures = $failures -bor 128 }
    if ($Lifecycle.exitedUtc -lt $stop.utc.AddSeconds(-1)) { $failures = $failures -bor 256 }
    if ($Lifecycle.exitedUtc -gt $WindowEnd) { $failures = $failures -bor 512 }
    if ($Lifecycle.exitCode -ne $stop.exitCode) { $failures = $failures -bor 1024 }
    if ($preProbe) { $state.collectorPreProbeCorrelationFailures = $failures }
    if ($failures -ne 0) {
        throw 'Conflicting process.'
    }
    return @($start, $stop)
}

function Read-ControllerTrace([string] $Directory) {
    $files = @(Get-ChildItem $Directory -File -Filter '*.diag')
    if ($files.Count -gt 16) { throw 'Trace file bound exceeded.' }
    $traces = @(
        foreach ($file in $files) {
            if ($file.Length -gt 134217728) { throw 'Trace size bound exceeded.' }
            $text = [System.IO.File]::ReadAllText($file.FullName)
            if ($text -match '(?m)^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}(?:Z|\+00:00) Microsoft\.Testing\.Platform\.Hosts\.TestHostControllersTestHost DEBUG Started test host process ') {
                $text
            }
        }
    )
    if ($traces.Count -ne 1) { throw 'Missing or ambiguous controller trace.' }
    return $traces[0]
}

function Read-ControllerVerdict([string] $Text, $Lifecycle) {
    # The SAME controller's final record is distinct from both the OS host status
    # and dotnet test's aggregate status. Pinned ProcessLifecycle.cs, line 364:
    # ... INFORMATION TestHostControllersTestHost ended with exit code '7'
    # (real test host exit code '-1') in '00:04:11.1234567'
    $records = [regex]::Matches($Text,
        "(?m)^(?<utc>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{7}(?:Z|\+00:00)) Microsoft\.Testing\.Platform\.Hosts\.TestHostControllersTestHost INFORMATION TestHostControllersTestHost ended with exit code '(?<verdict>\d{1,3})' \(real test host exit code '(?<os>-?\d+)'\) in '(?<elapsed>(?:\d{1,2}\.)?\d\d:\d\d:\d\d(?:\.\d{1,7})?)'\r?$")
    if ($records.Count -ne 1) { throw 'Missing or ambiguous MTP verdict.' }
    $record = $records[0]
    $utc = [datetimeoffset]::Parse($record.Groups['utc'].Value).UtcDateTime
    $elapsed = [timespan]::ParseExact($record.Groups['elapsed'].Value, 'c', [cultureinfo]::InvariantCulture)
    $verdict = [int]$record.Groups['verdict'].Value
    if ($verdict -gt 255 -or [int]$record.Groups['os'].Value -ne $Lifecycle.exitCode -or
        $utc -lt $Lifecycle.exitedUtc -or $elapsed.TotalMilliseconds -lt 0 -or
        $elapsed.TotalMilliseconds -gt 3600000) { throw 'Conflicting MTP verdict.' }
    return @{ code = $verdict; utc = $utc; elapsedMilliseconds = [long]$elapsed.TotalMilliseconds }
}

function Test-OriginalFailureQualification($State) {
    return -not $State.syntheticControl -and $State.identityVerified -and
        $State.imageFamilyVerified -and $State.selectedProcessCoverageVerified -and
        $State.collectorPreProbeVerified -and $State.collectorPostProbeVerified -and
        -not $State.collectorBoundExceeded -and $State.parentStartObserved -and
        $State.mtpControllerVerdict -eq 7 -and $State.hostExitCode -eq -1 -and
        $State.ungraceful -and $State.defaultMtpTimeoutExcluded -and
        $State.countersAvailable -and $State.testsExecuted -gt 0 -and $State.testsFailed -eq 0 -and
        $null -ne $State.dotnetTestExitCode -and $null -ne $State.normalizedDotnetTestExitCode
}

function Test-DefaultMtpTimeoutExcluded($State) {
    return $null -ne $State.mtpElapsedMilliseconds -and $State.mtpElapsedMilliseconds -ge 0 -and
        $State.mtpElapsedMilliseconds -lt 600000 -and $State.cancellationRequested -eq $false -and
        -not $State.cancellationTerminationLogged
}

function Get-TrxCounters([string] $Text) {
    $settings = [System.Xml.XmlReaderSettings]::new()
    $settings.DtdProcessing = [System.Xml.DtdProcessing]::Prohibit
    $settings.XmlResolver = $null
    $reader = [System.Xml.XmlReader]::Create([System.IO.StringReader]::new($Text), $settings)
    try {
        $doc = [System.Xml.XmlDocument]::new()
        $doc.XmlResolver = $null
        $doc.Load($reader)
        $ns = [System.Xml.XmlNamespaceManager]::new($doc.NameTable)
        $ns.AddNamespace('t', 'http://microsoft.com/schemas/VisualStudio/TeamTest/2010')
        $counters = @($doc.SelectNodes('/t:TestRun/t:ResultSummary/t:Counters', $ns))
        if ($counters.Count -ne 1) { throw 'Missing counters.' }
        $result = @{}
        foreach ($name in @('total', 'executed', 'passed', 'failed')) {
            $value = $counters[0].GetAttribute($name)
            if ($value -cnotmatch '^(0|[1-9]\d{0,6})$') { throw 'Invalid counter.' }
            $result[$name] = [int]$value
        }
        if ($result.executed -gt $result.total -or
            $result.passed + $result.failed -gt $result.executed) { throw 'Invalid counters.' }
        return $result
    } finally { $reader.Dispose() }
}

# There is no general-purpose log sanitizer. This is a closed, typed projection.
# Even failure receipts contain only these fields, never exceptions or raw objects.
function ConvertTo-PublicEvidence($State) {
    $events = @(
        foreach ($record in $State.events) {
            if ($record.kind -cnotin @('start', 'stop')) { throw 'Invalid event kind.' }
            @{
                kind = [string]$record.kind
                processId = [uint32]$record.processId
                parentId = [uint32]$record.parentId
                utc = ([datetime]$record.utc).ToUniversalTime().ToString('O')
                exitCode = if ($record.kind -eq 'stop') { [int]$record.exitCode } else { $null }
            }
        }
    )
    if ($events.Count -gt 2) { throw 'Too many events.' }
    $candidate = 'ccf6cd3500d4f883bf35f8aaaa239b911a452f73'
    if ($State.candidateCommit -cne $candidate -or $State.workflowCommit -cnotmatch '^[a-f0-9]{40}$') {
        throw 'Unverified identity.'
    }
    return [ordered]@{
        schema = 1
        candidateCommit = $candidate
        workflowCommit = [string]$State.workflowCommit
        runId = [long]$State.runId
        runAttempt = [int]$State.runAttempt
        leg = [int]$State.leg
        syntheticControl = [bool]$State.syntheticControl
        baselineInvocations = [int]$State.baselineInvocations
        # Phase: 0 complete, 1 identity/image, 2 build, 3 collector,
        # 4 lifecycle/correlation, 5 test counters, 6 redaction, 7 test outcome.
        phase = [int]$State.phase
        identityVerified = [bool]$State.identityVerified
        imageFamilyVerified = [bool]$State.imageFamilyVerified
        exactIncidentImageBuild = [bool]$State.exactIncidentImageBuild
        buildSucceeded = [bool]$State.buildSucceeded
        collectorStarted = [bool]$State.collectorStarted
        collectorPreProbeVerified = [bool]$State.collectorPreProbeVerified
        collectorPreProbeSubphase = [int]$State.collectorPreProbeSubphase
        collectorPreProbeChildResult = [int]$State.collectorPreProbeChildResult
        collectorPreProbeMatchingStarts = [int]$State.collectorPreProbeMatchingStarts
        collectorPreProbeMatchingStops = [int]$State.collectorPreProbeMatchingStops
        collectorPreProbeStopNotificationSeen = [bool]$State.collectorPreProbeStopNotificationSeen
        collectorPreProbeStopPidMatched = [bool]$State.collectorPreProbeStopPidMatched
        collectorPreProbeStopProjectionFailure = [int]$State.collectorPreProbeStopProjectionFailure
        collectorPreProbeStopDrain = [int]$State.collectorPreProbeStopDrain
        collectorPreProbeSubscriptionError = [int]$State.collectorPreProbeSubscriptionError
        collectorPreProbeCorrelationFailures = [int]$State.collectorPreProbeCorrelationFailures
        collectorPostProbeVerified = [bool]$State.collectorPostProbeVerified
        collectorBoundExceeded = [bool]$State.collectorBoundExceeded
        selectedProcessCoverageVerified = [bool]$State.selectedProcessCoverageVerified
        globalEventLossDetectable = $false
        runnerLossCovered = $false
        killerIdentityAvailable = $false
        nativeWindowsEventLogCaptured = $false
        parentStartObserved = [bool]$State.parentStartObserved
        rawTracePresent = [bool]$State.rawTracePresent
        hostId = [int]$State.hostId
        mtpStartedUtc = if ($null -ne $State.mtpStartedUtc) { ([datetime]$State.mtpStartedUtc).ToUniversalTime().ToString('O') } else { $null }
        mtpExitedUtc = if ($null -ne $State.mtpExitedUtc) { ([datetime]$State.mtpExitedUtc).ToUniversalTime().ToString('O') } else { $null }
        dotnetTestExitCode = if ($null -ne $State.dotnetTestExitCode) { [int]$State.dotnetTestExitCode } else { $null }
        normalizedDotnetTestExitCode = if ($null -ne $State.normalizedDotnetTestExitCode) { [int]$State.normalizedDotnetTestExitCode } else { $null }
        mtpControllerVerdict = if ($null -ne $State.mtpControllerVerdict) { [int]$State.mtpControllerVerdict } else { $null }
        mtpVerdictUtc = if ($null -ne $State.mtpVerdictUtc) { ([datetime]$State.mtpVerdictUtc).ToUniversalTime().ToString('O') } else { $null }
        mtpElapsedMilliseconds = if ($null -ne $State.mtpElapsedMilliseconds) { [long]$State.mtpElapsedMilliseconds } else { $null }
        defaultMtpTimeoutExcluded = [bool]$State.defaultMtpTimeoutExcluded
        originalFailureQualified = [bool]$State.originalFailureQualified
        hostExitCode = if ($null -ne $State.hostExitCode) { [int]$State.hostExitCode } else { $null }
        ungraceful = [bool]$State.ungraceful
        cancellationRequested = if ($null -ne $State.cancellationRequested) { [bool]$State.cancellationRequested } else { $null }
        cancellationTerminationLogged = [bool]$State.cancellationTerminationLogged
        cancellationTerminationUtc = if ($null -ne $State.cancellationTerminationUtc) { ([datetime]$State.cancellationTerminationUtc).ToUniversalTime().ToString('O') } else { $null }
        cancellationBeforeStop = [bool]$State.cancellationBeforeStop
        dumpSearchCompleted = [bool]$State.dumpSearchCompleted
        matchingDumpPresent = [bool]$State.matchingDumpPresent
        dumpContentsVerified = $false
        countersAvailable = [bool]$State.countersAvailable
        trxPresent = [bool]$State.trxPresent
        zeroTestsExecuted = [bool]$State.zeroTestsExecuted
        testsTotal = [int]$State.testsTotal
        testsExecuted = [int]$State.testsExecuted
        testsPassed = [int]$State.testsPassed
        testsFailed = [int]$State.testsFailed
        privateCanaryObserved = [bool]$State.privateCanaryObserved
        publicCanaryAbsent = [bool]$State.publicCanaryAbsent
        controlVerified = [bool]$State.controlVerified
        launcherArgumentsVerified = [bool]$State.launcherArgumentsVerified
        events = $events
    } | ConvertTo-Json -Depth 5
}

$state = @{
    candidateCommit = 'ccf6cd3500d4f883bf35f8aaaa239b911a452f73'
    workflowCommit = ''; runId = 0L; runAttempt = 0; leg = 0
    syntheticControl = $false; baselineInvocations = 0; phase = 1
    identityVerified = $false; imageFamilyVerified = $false; exactIncidentImageBuild = $false
    buildSucceeded = $false; collectorStarted = $false; collectorPreProbeVerified = $false
    collectorPreProbeSubphase = 0; collectorPreProbeChildResult = 0
    collectorPreProbeMatchingStarts = 0; collectorPreProbeMatchingStops = 0
    collectorPreProbeStopNotificationSeen = $false; collectorPreProbeStopPidMatched = $false
    collectorPreProbeStopProjectionFailure = 0
    collectorPreProbeStopDrain = 0; collectorPreProbeSubscriptionError = 0
    collectorPreProbeCorrelationFailures = -1
    collectorPostProbeVerified = $false; collectorBoundExceeded = $false
    selectedProcessCoverageVerified = $false; parentStartObserved = $false; rawTracePresent = $false
    hostId = 0; mtpStartedUtc = $null; mtpExitedUtc = $null; cancellationTerminationUtc = $null
    dotnetTestExitCode = $null; normalizedDotnetTestExitCode = $null; hostExitCode = $null
    mtpControllerVerdict = $null; mtpVerdictUtc = $null; mtpElapsedMilliseconds = $null
    defaultMtpTimeoutExcluded = $false; originalFailureQualified = $false
    ungraceful = $false; cancellationRequested = $null; cancellationTerminationLogged = $false
    cancellationBeforeStop = $false; dumpSearchCompleted = $false; matchingDumpPresent = $false
    countersAvailable = $false; trxPresent = $false; zeroTestsExecuted = $false
    testsTotal = 0; testsExecuted = 0; testsPassed = 0; testsFailed = 0
    privateCanaryObserved = $false; publicCanaryAbsent = $false; controlVerified = $false
    launcherArgumentsVerified = $false; events = @()
}
$subscriptions = @()
$script:processEvents = [System.Collections.Generic.List[object]]::new()
$script:preProbeId = 0
$heartbeat = $null
$canary = $null
$public = $null

function Read-UnsignedEventValue($Value, [ulong] $Maximum) {
    # CIM declares these properties as uint32/uint64. Reject absent values and
    # coercions (null -> 0, Boolean -> 1, fractional/string values) explicitly.
    if ($null -eq $Value -or
        ($Value -isnot [uint32] -and $Value -isnot [uint64] -and
         $Value -isnot [int32] -and $Value -isnot [int64]) -or
        $Value -lt 0 -or $Value -gt $Maximum) { throw 'Invalid numeric event property.' }
    return [ulong]$Value
}

function ConvertTo-ProcessEvent($Item, [bool] $Stopped) {
    $trackStop = $Stopped -and $script:preProbeId -gt 0
    # Failure: 0 none, 1 envelope, 2 PID, 3 parent, 4 FILETIME, 5 exit status.
    # Only existence/matching/failure kind is public, never another process's ID.
    $stage = 1
    $subscriptionError = $false
    try {
        $argsType = $Item.SourceEventArgs.GetType().FullName
        # v7.6.6 CimIndicationWatcher.cs:218-229 maps subscription exceptions to
        # CimIndicationEventExceptionEventArgs (Exception), NOT instance args
        # (NewEvent). Never inspect or publish the exception payload.
        # https://github.com/PowerShell/PowerShell/blob/v7.6.6/src/Microsoft.Management.Infrastructure.CimCmdlets/CimIndicationWatcher.cs
        if ($argsType -ceq 'Microsoft.Management.Infrastructure.CimCmdlets.CimIndicationEventExceptionEventArgs') {
            $subscriptionError = $true
            if ($script:preProbeId -gt 0) {
                # Subscription error: 0 none, 1 start subscription, 2 stop.
                $state.collectorPreProbeSubscriptionError = if ($Stopped) { 2 } else { 1 }
            }
            throw 'Subscription error notification.'
        }
        if ($argsType -cne 'Microsoft.Management.Infrastructure.CimCmdlets.CimIndicationEventInstanceEventArgs') {
            throw 'Invalid indication envelope.'
        }
        $eventData = $Item.SourceEventArgs.NewEvent
        if ($null -eq $eventData) { throw 'Missing event envelope.' }
        if ($trackStop) { $state.collectorPreProbeStopNotificationSeen = $true }
        $stage = 2
        $processId = [uint32](Read-UnsignedEventValue $eventData.ProcessID ([uint32]::MaxValue))
        if ($trackStop -and $processId -eq $script:preProbeId) {
            $state.collectorPreProbeStopPidMatched = $true
        }
        $stage = 3
        $parentId = [uint32](Read-UnsignedEventValue $eventData.ParentProcessID ([uint32]::MaxValue))
        $stage = 4
        $utc = [datetime]::FromFileTimeUtc([long](Read-UnsignedEventValue $eventData.TIME_CREATED ([long]::MaxValue)))
        $stage = 5
        $exitCode = if ($Stopped) {
            $status = [uint32](Read-UnsignedEventValue $eventData.ExitStatus ([uint32]::MaxValue))
            [BitConverter]::ToInt32([BitConverter]::GetBytes($status), 0)
        } else { $null }
        return @{
            kind = if ($Stopped) { 'stop' } else { 'start' }
            processId = $processId; parentId = $parentId; utc = $utc; exitCode = $exitCode
        }
    } catch {
        if ($trackStop -and -not $subscriptionError) { $state.collectorPreProbeStopProjectionFailure = $stage }
        throw
    }
}

function Receive-ProcessEvents {
    $tracking = $script:preProbeId -gt 0
    $inStopDrain = $false
    # Latest drain attempt: 0 none, 1 before stop queue, 2 in stop queue,
    # 3 completed/no match yet, 4 completed/match seen, 5 fault before stop,
    # 6 fault in stop. A later fault must not look like an earlier empty poll.
    if ($tracking) { $state.collectorPreProbeStopDrain = 1 }
    try {
        foreach ($subscription in $subscriptions) {
            $inStopDrain = $subscription -ceq 'cli-host-stop'
            if ($tracking -and $inStopDrain) { $state.collectorPreProbeStopDrain = 2 }
            if (@(Get-EventSubscriber -SourceIdentifier $subscription -ErrorAction Stop).Count -ne 1) {
                throw 'Collector subscription missing.'
            }
            foreach ($item in @(Get-Event -SourceIdentifier $subscription -ErrorAction SilentlyContinue)) {
                try {
                    if ($script:processEvents.Count -ge 50000) {
                        $state.collectorBoundExceeded = $true
                        throw 'Collector bound exceeded.'
                    }
                    $stopped = $subscription -eq 'cli-host-stop'
                    $script:processEvents.Add((ConvertTo-ProcessEvent $item $stopped))
                } finally { Remove-Event -EventIdentifier $item.EventIdentifier }
            }
            if ($tracking -and $inStopDrain) {
                $state.collectorPreProbeStopDrain = if ($state.collectorPreProbeStopPidMatched) { 4 } else { 3 }
            }
        }
    } catch {
        if ($tracking) { $state.collectorPreProbeStopDrain = if ($inStopDrain) { 6 } else { 5 } }
        throw
    }
}

function Start-PrivateProcess([string] $File, [string[]] $Arguments, [string] $Name) {
    $info = [System.Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $File
    $info.UseShellExecute = $false
    $info.WorkingDirectory = $candidate
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    foreach ($argument in $Arguments) { $info.ArgumentList.Add($argument) }
    # Keep CI detection (including GITHUB_JOB used by PlatformDetection), but
    # remove action command channels and credentials from every subprocess.
    $safeGitHubVariables = @('GITHUB_ACTIONS', 'GITHUB_JOB', 'GITHUB_REPOSITORY', 'GITHUB_SERVER_URL', 'GITHUB_SHA', 'GITHUB_WORKSPACE')
    foreach ($key in @($info.Environment.Keys)) {
        if ($key -cnotin $safeGitHubVariables -and
            $key -match '(?i)(TOKEN|SECRET|PASSWORD|CREDENTIAL|_KEY$|^INPUT_|^ACTIONS_|^GITHUB_)') {
            [void]$info.Environment.Remove($key)
        }
    }
    $info.Environment['GITHUB_WORKSPACE'] = $candidate
    $info.Environment['GITHUB_SHA'] = $state.candidateCommit
    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $info
    $outFile = [System.IO.File]::Create((Join-Path $private "$Name.stdout"))
    $errFile = [System.IO.File]::Create((Join-Path $private "$Name.stderr"))
    try {
        if (-not $process.Start()) { throw 'Process not started.' }
        return @{
            process = $process; outFile = $outFile; errFile = $errFile
            stdout = $process.StandardOutput.BaseStream.CopyToAsync($outFile)
            stderr = $process.StandardError.BaseStream.CopyToAsync($errFile)
        }
    } catch {
        $outFile.Dispose()
        $errFile.Dispose()
        throw 'Process not started.'
    }
}

function Wait-PrivateProcess($Child, [int] $TimeoutSeconds, [switch] $Collect) {
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        while (-not $Child.process.WaitForExit(250)) {
            if ($Collect) {
                # Leave delivery marked on error; restore wait only after success.
                $preProbeDrain = $state.collectorPreProbeSubphase -eq 2
                if ($preProbeDrain) { $state.collectorPreProbeSubphase = 3 }
                Receive-ProcessEvents
                if ($preProbeDrain) { $state.collectorPreProbeSubphase = 2 }
            }
            if ($watch.Elapsed.TotalSeconds -gt $TimeoutSeconds) { throw 'Process timed out.' }
        }
        if (-not $Child.stdout.Wait(10000) -or -not $Child.stderr.Wait(10000)) { throw 'Output capture incomplete.' }
        return [int]$Child.process.ExitCode
    } finally {
        if (-not $Child.process.HasExited) {
            $Child.process.Kill($true)
            $null = $Child.process.WaitForExit(5000)
        }
        $Child.outFile.Dispose()
        $Child.errFile.Dispose()
    }
}

function Start-PrivateLauncher([string] $File, [string[]] $Arguments, [string] $Name) {
    $launcher = Join-Path $private 'launcher with spaces.ps1'
    if (-not (Test-Path $launcher)) {
        # Use the ordinary PowerShell native-call path, not cmd.exe /c with one
        # prequoted command string. JSON keeps each argument (including spaced
        # results/trace paths) separate across the private wrapper boundary.
        # Windows mode handles .cmd using PowerShell's legacy batch invocation.
        # https://learn.microsoft.com/powershell/module/microsoft.powershell.core/about/about_parsing
        [System.IO.File]::WriteAllText($launcher, @'
param([string] $SpecPath)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$PSNativeCommandArgumentPassing = 'Windows'
try {
    $spec = Get-Content $SpecPath -Raw | ConvertFrom-Json
    Set-Location $spec.directory
    $arguments = [string[]]$spec.arguments
    & $spec.file @arguments
    $code = if ($null -eq $LASTEXITCODE) { 0 } else { [int]$LASTEXITCODE }
    [Environment]::Exit($code)
} catch { [Environment]::Exit(254) }
'@)
    }
    $specFile = Join-Path $private "$Name arguments.json"
    @{ file = $File; arguments = @($Arguments); directory = $candidate } |
        ConvertTo-Json -Depth 3 | Set-Content $specFile
    return Start-PrivateProcess $pwsh @('-NoProfile', '-File', $launcher, '-SpecPath', $specFile) $Name
}

function Confirm-CollectorProbe([string] $Name, [int] $Code) {
    $begin = [datetime]::UtcNow
    $preProbe = $Name -ceq 'before'
    $child = $null
    # Subphase: 0 not started, 1 launch, 2 wait/capture, 3 event delivery,
    # 4 correlation, 5 child-result assertion, 6 complete. Child result:
    # 0 wait did not return, 1 expected, 2 unexpected. Counts: 2 means >=2.
    # These describe the unchanged probe, not the cause of a collector failure.
    try {
        if ($preProbe) { $state.collectorPreProbeSubphase = 1 }
        $child = Start-PrivateProcess $pwsh @('-NoProfile', '-Command', "[Environment]::Exit($Code)") $Name
        if ($preProbe) { $script:preProbeId = $child.process.Id }
        if ($preProbe) { $state.collectorPreProbeSubphase = 2 }
        $result = Wait-PrivateProcess $child 30 -Collect
        if ($preProbe) {
            $state.collectorPreProbeChildResult = if ($result -eq $Code) { 1 } else { 2 }
            $state.collectorPreProbeSubphase = 3
        }
        Wait-ProcessTrace $child.process.Id
        if ($preProbe) { $state.collectorPreProbeSubphase = 4 }
        $life = @{ hostId = $child.process.Id; exitCode = $Code; startedUtc = $begin; exitedUtc = [datetime]::UtcNow }
        $null = Get-ProcessCorrelation $script:processEvents $life $begin.AddSeconds(-1) ([datetime]::UtcNow)
        if ($preProbe) { $state.collectorPreProbeSubphase = 5 }
        if ($result -ne $Code) { throw 'Collector probe failed.' }
        if ($preProbe) { $state.collectorPreProbeSubphase = 6 }
    } finally {
        if ($preProbe) { $script:preProbeId = 0 }
        # Project only the tracked probe's already-captured numeric records.
        # Do not receive more events here: that could mask the original error.
        if ($preProbe -and $null -ne $child) {
            $state.collectorPreProbeMatchingStarts = [math]::Min(2, @($script:processEvents | Where-Object {
                $_.processId -eq $child.process.Id -and $_.kind -eq 'start'
            }).Count)
            $state.collectorPreProbeMatchingStops = [math]::Min(2, @($script:processEvents | Where-Object {
                $_.processId -eq $child.process.Id -and $_.kind -eq 'stop'
            }).Count)
        }
    }
}

function Wait-ProcessTrace([int] $ProcessId) {
    $deadline = [datetime]::UtcNow.AddSeconds(15)
    do {
        Receive-ProcessEvents
        $starts = @($script:processEvents | Where-Object { $_.processId -eq $ProcessId -and $_.kind -eq 'start' })
        $stops = @($script:processEvents | Where-Object { $_.processId -eq $ProcessId -and $_.kind -eq 'stop' })
        if ($starts.Count -gt 1 -or $stops.Count -gt 1) { throw 'Ambiguous process trace.' }
        if ($starts.Count -eq 1 -and $stops.Count -eq 1) { return }
        Start-Sleep -Milliseconds 250
    } while ([datetime]::UtcNow -lt $deadline)
    throw 'Matching process start and stop not received.'
}

if ($FunctionsOnly) { return }

try {
    $expectedRef = 'radical/aspire/.github/workflows/reproduce-flaky-tests-worker-validation.yml@refs/heads/windows-test-host-crash'
    if (-not $IsWindows -or $env:RUNNER_ARCH -cne 'X64' -or
        [System.Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture.ToString() -cne 'X64' -or
        [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() -cne 'X64' -or
        $env:GITHUB_REPOSITORY -cne 'radical/aspire' -or $env:GITHUB_EVENT_NAME -cne 'workflow_dispatch' -or
        $env:GITHUB_REF -cne 'refs/heads/windows-test-host-crash' -or $env:WORKER_REF -cne $expectedRef -or
        $env:WORKER_MODE -cnotin @('synthetic', 'baseline') -or
        $env:WORKER_SHA -cnotmatch '^[a-f0-9]{40}$' -or
        $env:GITHUB_RUN_ID -cnotmatch '^[1-9]\d{0,17}$' -or
        $env:GITHUB_RUN_ATTEMPT -cnotmatch '^[1-9]\d{0,3}$' -or
        $env:WORKER_LEG -cnotmatch '^(?:[1-9]|[1-9][0-9]|1[0-9]{2}|2[0-4][0-9]|250)$' -or
        ($env:WORKER_MODE -ceq 'synthetic' -and $env:WORKER_LEG -cne '1') -or
        $env:ACTIONS_STEP_DEBUG -eq 'true' -or $env:RUNNER_DEBUG -eq '1') {
        throw 'Invalid execution identity.'
    }
    $candidate = Join-Path $env:GITHUB_WORKSPACE 'candidate'
    $worker = Join-Path $env:GITHUB_WORKSPACE 'worker'
    $sourceHead = & git --no-pager -C $candidate rev-parse HEAD 2>$null
    if ($LASTEXITCODE -ne 0 -or $sourceHead -cne $state.candidateCommit) { throw 'Wrong candidate.' }
    $workerHead = & git --no-pager -C $worker rev-parse HEAD 2>$null
    if ($LASTEXITCODE -ne 0 -or $workerHead -cne $env:WORKER_SHA) { throw 'Wrong worker.' }
    $state.workflowCommit = $workerHead
    $state.identityVerified = $true
    $state.runId = [long]$env:GITHUB_RUN_ID
    $state.runAttempt = [int]$env:GITHUB_RUN_ATTEMPT
    $state.leg = [int]$env:WORKER_LEG
    $state.syntheticControl = $env:WORKER_MODE -eq 'synthetic'

    $private = Join-Path $env:RUNNER_TEMP 'windows-cli-private'
    $public = Join-Path $env:GITHUB_WORKSPACE 'windows-cli-public'
    if (-not (Test-Path $private -PathType Container) -or (Test-Path $public)) { throw 'Invalid output directories.' }
    $null = New-Item -ItemType Directory $public
    # Runner metadata and C:\imagedata.json default:
    # https://github.com/actions/runner-images/tree/fb760e6754e21454952fdfe402861e0d4ec54757/images/windows
    # Hosted labels select a FAMILY, not the historical 20261129.326.1 build.
    $image = @(Get-Content 'C:\imagedata.json' -Raw | ConvertFrom-Json |
        Where-Object { $_.group -ceq 'Runner Image' })
    if ($image.Count -ne 1 -or $image[0].detail -cnotmatch '(?m)^Image: windows-2025-vs2026\r?$') {
        throw 'Wrong image family.'
    }
    $state.imageFamilyVerified = $true
    $state.exactIncidentImageBuild = $image[0].detail -cmatch '(?m)^Version: 20261129\.326\.1\r?$'
    $pwsh = (Get-Process -Id $PID).Path
    $env:DOTNET_ROOT = Join-Path $candidate '.dotnet'
    $env:PATH = "$env:DOTNET_ROOT;$env:PATH"
    $env:NUGET_PACKAGES = Join-Path $candidate '.nuget/packages'
    $env:ASPIRE_CONTAINER_RUNTIME = 'docker'
    $env:ASPIRE_CLI_NUGET_SERVICE_INDEX = 'https://packagefeedproxy.microsoft.io/nuget/v3/index.json'
    $env:TESTCONTAINERS_HUB_IMAGE_NAME_PREFIX = 'netaspireci.azurecr.io'
    $env:PLAYWRIGHT_INSTALLED = 'false'
    $env:TEST_LOG_PATH = Join-Path $private 'test-logs'
    $env:ASPIRE__TEST__DCPLOGBASEPATH = Join-Path $private 'dcp'
    $env:TEMP = $private
    $env:TMP = $private

    if (-not $state.syntheticControl) {
        $state.phase = 2
        # Preserve the ordinary candidate build and its default Debug configuration.
        # Only private destinations and Arcade's supported no-binlog switch differ.
        $null = New-Item -ItemType Directory (Join-Path $candidate 'artifacts')
        $null = New-Item -ItemType Directory (Join-Path $private 'build-logs')
        $null = New-Item -ItemType Junction -Path (Join-Path $candidate 'artifacts/log') -Target (Join-Path $private 'build-logs')
        $build = Start-PrivateLauncher (Join-Path $candidate 'build.cmd') @('-restore', '-ci', '-build', '-projects', 'tests/Aspire.Cli.Tests/Aspire.Cli.Tests.csproj', '/p:InstallBrowsersForPlaywright=false', '-excludeCIBinarylog') 'build'
        if ((Wait-PrivateProcess $build 1800) -ne 0) { throw 'Build failed.' }
        $shutdown = Start-PrivateLauncher (Join-Path $candidate 'dotnet.cmd') @('build-server', 'shutdown') 'shutdown'
        if ((Wait-PrivateProcess $shutdown 120) -ne 0) { throw 'Build server shutdown failed.' }
        $state.buildSucceeded = $true
    }

    $state.phase = 3
    # Native WMI indications, not polling Win32_Process snapshots. Only numeric
    # properties are retained. ExitStatus is uint32; reinterpret it as signed OS
    # status (4294967295 -> -1). StopTrace does NOT identify who issued a kill.
    # https://learn.microsoft.com/previous-versions/windows/desktop/krnlprov/win32-processstoptrace
    foreach ($kind in @('Start', 'Stop')) {
        $id = "cli-host-$($kind.ToLowerInvariant())"
        # Use the documented class subscription, eliminating WQL property
        # projection as a variable. Raw queued indications remain runner-local;
        # ConvertTo-ProcessEvent immediately retains only typed allowlisted data.
        # https://learn.microsoft.com/powershell/module/cimcmdlets/register-cimindicationevent
        # PowerShell v7.6.6 translates ClassName to SELECT * and waits for the
        # subscription acknowledgement; no speculative readiness delay is added.
        $null = Register-CimIndicationEvent -Namespace root/cimv2 -ClassName "Win32_Process${kind}Trace" -SourceIdentifier $id
        $subscriptions += $id
    }
    $state.collectorStarted = $true
    Confirm-CollectorProbe 'before' 0
    $state.collectorPreProbeVerified = $true
    $begin = [datetime]::UtcNow
    $results = Join-Path $private 'results with spaces'
    $trace = Join-Path $private 'trace with spaces'
    $null = New-Item -ItemType Directory $results, $trace
    if ($state.syntheticControl) {
        # NOT a reproduction. Exercise the SAME private PowerShell -> .cmd launcher
        # with spaced destinations. The real child checks its received arguments,
        # writes the fixture to disk, and exits -1. Discovery below is shared with
        # baseline; there is no in-memory trace shortcut.
        $canary = 'PRIVATE_CANARY_' + [guid]::NewGuid().ToString('N') + ' C:\Users\private ghp_fake'
        @{ trace = $trace; canary = $canary } | ConvertTo-Json | Set-Content (Join-Path $private 'control fixture.json')
        [System.IO.File]::WriteAllText((Join-Path $private 'control host.ps1'), @'
param([string] $TraceDirectory, [string] $Canary)
$ErrorActionPreference = 'Stop'
try {
    $fixture = Get-Content (Join-Path $PSScriptRoot 'control fixture.json') -Raw | ConvertFrom-Json
    if ($TraceDirectory -cne $fixture.trace -or $Canary -cne $fixture.canary -or
        -not $TraceDirectory.Contains('trace with spaces')) { [Environment]::Exit(253) }
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $category = 'Microsoft.Testing.Platform.Hosts.TestHostControllersTestHost'
    $started = [datetimeoffset]::UtcNow.ToString('O')
    [Console]::WriteLine($Canary)
    [Console]::Error.WriteLine($Canary)
    Start-Sleep -Seconds 1
    $ended = [datetimeoffset]::UtcNow.ToString('O')
    $lines = @(
        "$started $category DEBUG Started test host process '$PID' HasExited: False"
        $Canary
        "$ended $category DEBUG Fire OnTestHostProcessExitedAsync: ExitCode: -1"
        "$ended $category WARNING Test host did not exit gracefully."
        "  OS exit code: '-1'"
        "  IPC-reported exit code: '<not received>'"
        "  TestHostCompletedRequest received: 'False'"
        "  PID: '$PID'"
        "  CancellationRequested: 'False'"
        "$ended $category INFORMATION TestHostControllersTestHost ended with exit code '7' (real test host exit code '-1') in '$($watch.Elapsed)'"
    )
    [IO.File]::WriteAllText((Join-Path $TraceDirectory 'control.diag'), ($lines -join "`n"))
    [Environment]::Exit(-1)
} catch { [Environment]::Exit(254) }
'@)
        [System.IO.File]::WriteAllText((Join-Path $private 'control batch.cmd'), @'
@echo off
pwsh -NoProfile -File "%~dp0control host.ps1" %*
exit /b %ERRORLEVEL%
'@)
        $child = Start-PrivateLauncher (Join-Path $private 'control batch.cmd') @('-TraceDirectory', $trace, '-Canary', $canary) 'control'
        $code = Wait-PrivateProcess $child 30 -Collect
        if ($code -ne -1) { throw 'Control exit mismatch.' }
        $text = Read-ControllerTrace $trace
        $state.launcherArgumentsVerified = $true
        $state.privateCanaryObserved = (Get-Content (Join-Path $private 'control.stdout') -Raw).Contains($canary) -and
            (Get-Content (Join-Path $private 'control.stderr') -Raw).Contains($canary) -and $text.Contains($canary)
    } else {
        # Same wrapper/heartbeat, CI properties, exclusions and MTP defaults as the
        # incident's run-tests.yml. No test/class filter; active tests remain included.
        # Raw output, TRX, trace, heartbeat, DCP logs and native dumps stay private.
        $env:UseSharedCompilation = 'false'
        $heartbeat = Start-PrivateLauncher (Join-Path $candidate 'dotnet.cmd') @('tools/scripts/Heartbeat.cs', '60') 'heartbeat'
        $null = New-Item -ItemType Junction -Path (Join-Path $candidate 'testresults') -Target $results
        # tests.yml passes these exclusions explicitly after --; Arcade's
        # TestRunnerAdditionalArguments does NOT supply native GitHub dotnet test.
        # See docs/ci/mtp-args-pipeline.md and the pinned tests.yml, line 511.
        $testArguments = @('test', '--project', 'tests/Aspire.Cli.Tests/Aspire.Cli.Tests.csproj',
            '/p:ContinuousIntegrationBuild=true', '/p:TrxFileNamePrefix=Cli',
            '--no-launch-profile', '--no-restore', '--no-build', '--',
            '--ignore-exit-code', '8', '--crashdump', '--hangdump', '--hangdump-type', 'none',
            '--hangdump-timeout', '10m', '--timeout', '20m', '--report-trx',
            '--results-directory', $results, '--filter-not-trait', 'quarantined=true',
            '--filter-not-trait', 'outerloop=true', '--diagnostic',
            '--diagnostic-verbosity', 'Trace', '--diagnostic-output-directory', $trace)
        $child = Start-PrivateLauncher (Join-Path $candidate 'dotnet.cmd') $testArguments 'test'
        $state.baselineInvocations = 1
        $code = Wait-PrivateProcess $child 1500 -Collect
        $state.dotnetTestExitCode = $code
        if ($code -lt 0 -or $code -gt 255) { throw 'Unexpected controller status.' }
        # Execute the pinned candidate helper (8 -> 0; all other 0..255 unchanged).
        # Evidence below independently rejects zero executed tests even after remapping.
        $normalize = Start-PrivateLauncher $pwsh @('-NoProfile', '-File', (Join-Path $candidate '.github/workflows/normalize-mtp-exit-code.ps1'), '-ExitCode', "$code") 'normalize'
        $state.normalizedDotnetTestExitCode = Wait-PrivateProcess $normalize 30 -Collect
        $state.phase = 4
        $expectedNormalized = if ($code -eq 8) { 0 } else { $code }
        if ($code -lt 0 -or $code -gt 255 -or $state.normalizedDotnetTestExitCode -ne $expectedNormalized) {
            throw 'Invalid normalization evidence.'
        }
        $text = Read-ControllerTrace $trace
    }

    Start-Sleep -Seconds 2
    Receive-ProcessEvents
    $end = [datetime]::UtcNow
    $state.rawTracePresent = $true
    $state.phase = 4
    $lifecycle = Read-HostLifecycle $text
    $state.hostId = [int]$lifecycle.hostId
    $state.mtpStartedUtc = $lifecycle.startedUtc
    $state.mtpExitedUtc = $lifecycle.exitedUtc
    $state.cancellationTerminationUtc = $lifecycle.cancelUtc
    $state.hostExitCode = [int]$lifecycle.exitCode
    $state.ungraceful = $lifecycle.ungraceful
    $state.cancellationRequested = $lifecycle.cancellationRequested
    $state.cancellationTerminationLogged = $null -ne $lifecycle.cancelUtc
    $verdict = Read-ControllerVerdict $text $lifecycle
    $state.mtpControllerVerdict = $verdict.code
    $state.mtpVerdictUtc = $verdict.utc
    $state.mtpElapsedMilliseconds = $verdict.elapsedMilliseconds
    # Under 10m excludes both configured 10m hang and 20m suite timeouts; require
    # the explicit warning cancellation flag as well, not merely absence of logs.
    $state.defaultMtpTimeoutExcluded = Test-DefaultMtpTimeoutExcluded $state
    Wait-ProcessTrace $lifecycle.hostId
    $end = [datetime]::UtcNow
    if ($verdict.utc -gt $end) { throw 'MTP verdict outside capture window.' }
    $state.events = @(Get-ProcessCorrelation $script:processEvents $lifecycle $begin $end)
    if ($state.cancellationTerminationLogged) {
        $state.cancellationBeforeStop = $lifecycle.cancelUtc -le $state.events[1].utc
    }
    $state.phase = 3
    Confirm-CollectorProbe 'after' 0
    $state.collectorPostProbeVerified = $true
    # Recheck host and parent after draining both post-probe subscriptions too.
    $state.events = @(Get-ProcessCorrelation $script:processEvents $lifecycle $begin ([datetime]::UtcNow))
    $state.phase = 4
    $parentStarts = @($script:processEvents | Where-Object {
        $_.processId -eq $state.events[0].parentId -and $_.kind -eq 'start'
    })
    $state.parentStartObserved = $parentStarts.Count -eq 1 -and $parentStarts[0].utc -le $state.events[0].utc
    $parentStops = @($script:processEvents | Where-Object {
        $_.processId -eq $state.events[0].parentId -and $_.kind -eq 'stop'
    })
    if ($parentStops.Count -gt 1 -or
        ($parentStops.Count -eq 1 -and $parentStops[0].utc -lt $state.events[0].utc)) {
        throw 'Ambiguous parent lifetime.'
    }
    if (-not $state.syntheticControl -and -not $state.parentStartObserved) { throw 'Missing parent start.' }
    $state.selectedProcessCoverageVerified = $true

    # Exact PID-scoped default MTP crashdump filename, in this fresh private run.
    # Presence is NOT verification of dump contents, and absence is not proof that
    # Windows captured no dump elsewhere. No dump is ever uploaded.
    if (-not $state.syntheticControl) {
        $dumps = @(Get-ChildItem $results -File -Recurse -Filter "Aspire.Cli.Tests_$($lifecycle.hostId)_crash.dmp")
        $state.matchingDumpPresent = @($dumps | Where-Object { $_.Length -gt 0 }).Count -gt 0
        $state.dumpSearchCompleted = $true
        $state.phase = 5
        $trx = @(Get-ChildItem $results -File -Recurse -Filter '*.trx')
        $state.trxPresent = $trx.Count -gt 0
        if ($trx.Count -ne 1 -or $trx[0].Length -gt 67108864) { throw 'Missing or ambiguous test counters.' }
        $counters = Get-TrxCounters ([System.IO.File]::ReadAllText($trx[0].FullName))
        $state.countersAvailable = $true
        $state.testsTotal = $counters.total
        $state.testsExecuted = $counters.executed
        $state.testsPassed = $counters.passed
        $state.testsFailed = $counters.failed
        $state.zeroTestsExecuted = $counters.executed -eq 0
        if ($state.zeroTestsExecuted) { throw 'Zero executed tests.' }
        $state.originalFailureQualified = Test-OriginalFailureQualification $state
        $state.phase = 7
        if ($state.normalizedDotnetTestExitCode -ne 0 -or $state.mtpControllerVerdict -ne 0 -or
            $lifecycle.exitCode -ne 0 -or $counters.failed -ne 0) {
            throw 'Test outcome was not successful.'
        }
    }
    $state.phase = 6
    if ($state.syntheticControl) {
        if (-not $state.privateCanaryObserved -or -not $state.launcherArgumentsVerified -or
            $state.hostExitCode -ne -1 -or -not $state.parentStartObserved -or
            $state.mtpControllerVerdict -ne 7) { throw 'Control not verified.' }
        $state.publicCanaryAbsent = -not (ConvertTo-PublicEvidence $state).Contains($canary)
        if (-not $state.publicCanaryAbsent) { throw 'Canary leaked.' }
        $state.controlVerified = $true
    }
    $state.phase = 0
} catch {
    # Deliberately do not emit $_, ErrorRecord, stderr, paths, or exception text.
} finally {
    if ($null -ne $heartbeat) {
        try {
            if (-not $heartbeat.process.HasExited) { $heartbeat.process.Kill($true) }
            $null = Wait-PrivateProcess $heartbeat 30
        } catch { if ($state.phase -eq 0) { $state.phase = 3 } }
    }
    foreach ($subscription in $subscriptions) {
        Unregister-Event -SourceIdentifier $subscription -ErrorAction SilentlyContinue
        Get-Event -SourceIdentifier $subscription -ErrorAction SilentlyContinue | Remove-Event -ErrorAction SilentlyContinue
    }
}

try {
    if ($null -eq $public) { throw 'No safe publication directory.' }
    $json = ConvertTo-PublicEvidence $state
    if ($null -ne $canary -and $json.Contains($canary)) { throw 'Unsafe receipt.' }
    if (@(Get-ChildItem $public -Force).Count -ne 0) { throw 'Publication directory not empty.' }
    [System.IO.File]::WriteAllText((Join-Path $public 'evidence.json'), $json)
    if ($null -ne $canary -and [System.IO.File]::ReadAllText((Join-Path $public 'evidence.json')).Contains($canary)) {
        Remove-Item (Join-Path $public 'evidence.json') -Force
        throw 'Unsafe receipt.'
    }
    $consoleReceipt = $json | ConvertFrom-Json | ConvertTo-Json -Depth 5 -Compress
    "receipt_json=$consoleReceipt" >> $env:GITHUB_OUTPUT
    'receipt_ready=true' >> $env:GITHUB_OUTPUT
} catch {
    Write-Host 'Diagnostic receipt rejected; no raw diagnostics will be published.'
    exit 1
}
if ($state.phase -ne 0) {
    Write-Host 'Diagnostic leg failed; only the typed receipt is publishable. Raw evidence remains private on the ephemeral runner.'
    exit 1
}
Write-Host 'Diagnostic leg completed; only the typed receipt is publishable.'
exit 0
