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

function Get-ProcessCorrelation($Events, $Lifecycle, [datetime] $WindowStart, [datetime] $WindowEnd, [string] $ProbePrefix) {
    $records = @($Events | Where-Object { $_.processId -eq $Lifecycle.hostId })
    $starts = @($records | Where-Object { $_.kind -eq 'start' })
    $stops = @($records | Where-Object { $_.kind -eq 'stop' })
    if ($ProbePrefix -ceq 'collectorPostProbe') {
        # Compare exact native creation identity for diagnostics only. PID reuse
        # still fails the unchanged all-record cardinality check below.
        $state.collectorPostProbeWitnessMatchingStarts = [math]::Min(2, @($starts | Where-Object {
            $_.createTicks -eq $Lifecycle.nativeCreateTicks
        }).Count)
        $state.collectorPostProbeWitnessMatchingStops = [math]::Min(2, @($stops | Where-Object {
            $_.createTicks -eq $Lifecycle.nativeCreateTicks
        }).Count)
    }
    # Direct probes only: -1 unchecked, 0 checked/pass, OR of failed predicates:
    # 1 start count, 2 stop count, 4 RETIRED (start/stop parent agreement),
    # 8 start before window,
    # 16 stop after window, 32 start after stop, 64 logged start >5s after creation,
    # 128 lifecycle start after stop, 256 lifecycle exit <stop-1s,
    # 512 lifecycle exit after window, 1024 signed exit-code disagreement,
    # 2048 exact ETW process CreateTime disagreement (PID reuse/missing pair),
    # 4096 creation after logged start, 8192 independent creation-witness mismatch.
    # With ambiguous counts, only the count predicates are evaluated. Keep probe
    # IDs and timestamps private.
    $failures = 0
    if ($starts.Count -ne 1) { $failures = $failures -bor 1 }
    if ($stops.Count -ne 1) { $failures = $failures -bor 2 }
    # Multiple starts/stops mean PID reuse, duplicate delivery, or ambiguous coverage.
    if ($failures -ne 0) {
        if ($ProbePrefix) { $state["${ProbePrefix}CorrelationFailures"] = $failures }
        throw 'Ambiguous process.'
    }
    $start = $starts[0]
    $stop = $stops[0]
    if ($start.createTicks -ne $stop.createTicks) { $failures = $failures -bor 2048 }
    if ($start.utc -lt $WindowStart) { $failures = $failures -bor 8 }
    if ($stop.utc -gt $WindowEnd) { $failures = $failures -bor 16 }
    if ($start.utc -gt $stop.utc) { $failures = $failures -bor 32 }
    # Pinned MTP logs Started/HasExited:false after launch; FileLogger timestamps
    # the entry at LogAsync. A later PID lifetime must never satisfy that witness.
    # https://github.com/microsoft/testfx/blob/a81dff85c81f88b1cd0421619225b1037341d201/src/Platform/Microsoft.Testing.Platform/Hosts/TestHostControllersTestHost.ProcessLifecycle.cs
    # https://github.com/microsoft/testfx/blob/a81dff85c81f88b1cd0421619225b1037341d201/src/Platform/Microsoft.Testing.Platform/Logging/FileLogger.cs
    if ($start.utc -gt $Lifecycle.startedUtc) { $failures = $failures -bor 4096 }
    if (($Lifecycle.startedUtc - $start.utc).TotalSeconds -gt 5) { $failures = $failures -bor 64 }
    if ($Lifecycle.ContainsKey('nativeCreateTicks') -and $Lifecycle.nativeCreateTicks -ne $start.createTicks) {
        $failures = $failures -bor 8192
    }
    if ($Lifecycle.startedUtc -gt $stop.utc) { $failures = $failures -bor 128 }
    if ($Lifecycle.exitedUtc -lt $stop.utc.AddSeconds(-1)) { $failures = $failures -bor 256 }
    if ($Lifecycle.exitedUtc -gt $WindowEnd) { $failures = $failures -bor 512 }
    if ($Lifecycle.exitCode -ne $stop.exitCode) { $failures = $failures -bor 1024 }
    if ($ProbePrefix) { $state["${ProbePrefix}CorrelationFailures"] = $failures }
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

function Read-ControlCreationWitness([string] $Text) {
    # Private synthetic fixture line, emitted by the host itself using its native
    # process creation time. Never project this line or its ticks into the receipt.
    $records = [regex]::Matches($Text, '(?m)^PRIVATE_CONTROL_CREATE_TICKS:(?<ticks>[1-9]\d{0,18})\r?$')
    if ($records.Count -ne 1 -or [regex]::Matches($Text, '(?m)^PRIVATE_CONTROL_CREATE_TICKS:').Count -ne 1) {
        throw 'Missing or ambiguous control creation witness.'
    }
    $ticks = [long]::Parse($records[0].Groups['ticks'].Value, [cultureinfo]::InvariantCulture)
    if ($ticks -gt [datetime]::MaxValue.Ticks) { throw 'Invalid control creation witness.' }
    return $ticks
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
        $State.etwMetadataVerified -and $State.etwCreationIdentityVerified -and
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
                parentId = if ($record.kind -eq 'start') { [uint32]$record.parentId } else { $null }
                # Full-precision OS event times/creation witnesses remain private.
                utc = ([datetime]$record.utc).ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'", [cultureinfo]::InvariantCulture)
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
        schema = 2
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
        collectorPreProbeCorrelationFailures = [int]$State.collectorPreProbeCorrelationFailures
        collectorPreProbeDirectParent = [int]$State.collectorPreProbeDirectParent
        etwStage = [int]$State.etwStage
        etwSessionKind = [int]$State.etwSessionKind
        etwMetadataVerified = [bool]$State.etwMetadataVerified
        etwCreationIdentityVerified = [bool]$State.etwCreationIdentityVerified
        collectorPostProbeVerified = [bool]$State.collectorPostProbeVerified
        collectorPostProbeSubphase = [int]$State.collectorPostProbeSubphase
        collectorPostProbeChildResult = [int]$State.collectorPostProbeChildResult
        collectorPostProbeMatchingStarts = [int]$State.collectorPostProbeMatchingStarts
        collectorPostProbeMatchingStops = [int]$State.collectorPostProbeMatchingStops
        collectorPostProbeWitnessMatchingStarts = [int]$State.collectorPostProbeWitnessMatchingStarts
        collectorPostProbeWitnessMatchingStops = [int]$State.collectorPostProbeWitnessMatchingStops
        collectorPostProbeCorrelationFailures = [int]$State.collectorPostProbeCorrelationFailures
        collectorPostProbeDirectParent = [int]$State.collectorPostProbeDirectParent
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
        # MTP's OS exit report; ETW confirmation is separate in events.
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
    collectorPreProbeCorrelationFailures = -1
    collectorPreProbeDirectParent = 0
    etwStage = 0; etwSessionKind = 0; etwMetadataVerified = $false; etwCreationIdentityVerified = $false
    collectorPostProbeVerified = $false; collectorBoundExceeded = $false
    collectorPostProbeSubphase = 0; collectorPostProbeChildResult = 0
    collectorPostProbeMatchingStarts = 0; collectorPostProbeMatchingStops = 0
    # Witness counts: -1 unchecked, 0 absent, 1 unique, 2 means >=2.
    collectorPostProbeWitnessMatchingStarts = -1; collectorPostProbeWitnessMatchingStops = -1
    collectorPostProbeCorrelationFailures = -1; collectorPostProbeDirectParent = 0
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
$script:etwSession = $null
$script:etwPath = $null
$script:etwTemplates = @{}
$script:etwKeyword = $null
$script:processEvents = [System.Collections.Generic.List[object]]::new()
$heartbeat = $null
$canary = $null
$public = $null

function Read-PrivateXml([string] $Text) {
    if ($Text.Length -gt 65536) { throw 'XML bound exceeded.' }
    $settings = [System.Xml.XmlReaderSettings]::new()
    $settings.DtdProcessing = [System.Xml.DtdProcessing]::Prohibit
    $settings.XmlResolver = $null
    $reader = [System.Xml.XmlReader]::Create([System.IO.StringReader]::new($Text), $settings)
    try {
        $doc = [System.Xml.XmlDocument]::new()
        $doc.XmlResolver = $null
        $doc.Load($reader)
        return ,$doc
    } finally { $reader.Dispose() }
}

function Initialize-EtwProvider {
    # Stage: 0 idle, 1 installed metadata, 2 session start, 3 child wait,
    # 4 stop/flush, 5 ETL decode, 6 payload projection, 7 correlation, 8 complete.
    $state.etwStage = 1
    # Event 1/2 share ProcessID+CreateTime; stop supplies ExitTime/ExitCode, not
    # parenthood. Check the installed manifest, not assumptions about its version.
    # https://github.com/microsoft/Tx/blob/805c03848d078ba98ae3236559a5e96fff42be7d/Generated/Microsoft_Windows_Kernel_Process.cs
    $provider = Get-WinEvent -ListProvider 'Microsoft-Windows-Kernel-Process' -ErrorAction Stop
    if ($provider.Id -ne [guid]'22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716') { throw 'Wrong ETW provider.' }
    $keywords = @($provider.Keywords | Where-Object { $_.Name -ceq 'WINEVENT_KEYWORD_PROCESS' })
    if ($keywords.Count -ne 1 -or $keywords[0].Value -le 0) { throw 'Missing process keyword.' }
    $script:etwKeyword = '0x' + ([long]$keywords[0].Value).ToString('X', [cultureinfo]::InvariantCulture)
    foreach ($event in @($provider.Events | Where-Object { $_.Id -in @(1, 2) })) {
        $template = Read-PrivateXml $event.Template
        $fields = @{}
        foreach ($field in @($template.SelectNodes('//*[local-name()="data"]'))) {
            $name = $field.GetAttribute('name')
            if ($fields.ContainsKey($name)) { throw 'Duplicate template field.' }
            $fields[$name] = $field.GetAttribute('inType')
        }
        $required = @{ ProcessID = 'win:UInt32'; CreateTime = 'win:FILETIME' }
        if ($event.Id -eq 1) { $required.ParentProcessID = 'win:UInt32' }
        else { $required.ExitTime = 'win:FILETIME'; $required.ExitCode = 'win:UInt32' }
        foreach ($name in $required.Keys) {
            if ($fields[$name] -cne $required[$name]) { throw 'Unsupported ETW template.' }
        }
        if (@($event.Keywords | Where-Object { $_.Name -ceq 'WINEVENT_KEYWORD_PROCESS' }).Count -ne 1) {
            throw 'Unsupported event keyword.'
        }
        if ($event.Level.Value -ne 4) { throw 'Unsupported event level.' }
        $key = "$($event.Id)/$($event.Version)"
        if ($script:etwTemplates.ContainsKey($key)) { throw 'Duplicate ETW template.' }
        $script:etwTemplates[$key] = $true
    }
    foreach ($id in @(1, 2)) {
        if (@($script:etwTemplates.Keys | Where-Object { $_.StartsWith("$id/") }).Count -eq 0) {
            throw 'Missing process event template.'
        }
    }
    $state.etwMetadataVerified = $true
}

function Read-EtwUInt32([string] $Text) {
    # UInt32 may render as decimal or win:HexInt32 (for example 0xFFFFFFFF).
    # https://learn.microsoft.com/windows/win32/wes/eventmanifestschema-outputtype-complextype
    if ($Text -cmatch '^0x[0-9A-Fa-f]{1,8}$') {
        return [uint32]::Parse($Text.Substring(2), [System.Globalization.NumberStyles]::AllowHexSpecifier, [cultureinfo]::InvariantCulture)
    }
    if ($Text -cnotmatch '^(0|[1-9]\d{0,9})$') { throw 'Invalid ETW integer.' }
    return [uint32]::Parse($Text, [cultureinfo]::InvariantCulture)
}

function Read-EtwTime([string] $Text) {
    # Rendered win:FILETIME example: 2026-12-09T01:02:03.1234567Z.
    # Do not round/truncate: CreateTime is the exact process-instance identity.
    if ($Text -cnotmatch '^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,7})?(?:Z|\+00:00)$') {
        throw 'Invalid ETW FILETIME.'
    }
    return [datetimeoffset]::Parse($Text, [cultureinfo]::InvariantCulture).UtcDateTime
}

function ConvertTo-EtwProcessEvent([string] $Xml) {
    $doc = Read-PrivateXml $Xml
    $ns = [System.Xml.XmlNamespaceManager]::new($doc.NameTable)
    $ns.AddNamespace('e', 'http://schemas.microsoft.com/win/2004/08/events/event')
    $system = $doc.SelectSingleNode('/e:Event/e:System', $ns)
    if ($null -eq $system -or [guid]$system.Provider.Guid -ne [guid]'22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716') {
        throw 'Wrong event provider.'
    }
    $id = Read-EtwUInt32 ($system.SelectSingleNode('e:EventID', $ns).InnerText)
    $version = Read-EtwUInt32 ($system.SelectSingleNode('e:Version', $ns).InnerText)
    if ($id -notin @(1, 2) -or -not $script:etwTemplates.ContainsKey("$id/$version")) {
        throw 'Unverified event version.'
    }
    $data = @{}
    foreach ($field in @($doc.SelectNodes('/e:Event/e:EventData/e:Data', $ns))) {
        $name = $field.GetAttribute('Name')
        if ($data.ContainsKey($name)) { throw 'Duplicate event field.' }
        $data[$name] = $field.InnerText
    }
    $created = Read-EtwTime $data.CreateTime
    $exited = if ($id -eq 2) { Read-EtwTime $data.ExitTime } else { $created }
    if ($exited -lt $created) { throw 'Invalid process lifetime.' }
    return @{
        kind = if ($id -eq 1) { 'start' } else { 'stop' }
        processId = Read-EtwUInt32 $data.ProcessID
        createTicks = $created.Ticks
        parentId = if ($id -eq 1) { Read-EtwUInt32 $data.ParentProcessID } else { $null }
        utc = $exited
        exitCode = if ($id -eq 2) {
            [BitConverter]::ToInt32([BitConverter]::GetBytes((Read-EtwUInt32 $data.ExitCode)), 0)
        } else { $null }
    }
}

function Start-PrivateEtw([int] $Kind) {
    $state.etwSessionKind = $Kind
    $state.etwStage = 2
    if ($null -ne $script:etwSession -or -not $state.etwMetadataVerified) { throw 'Invalid ETW state.' }
    $script:processEvents.Clear()
    $script:etwSession = 'aspire-cli-' + [guid]::NewGuid().ToString('N')
    $script:etwPath = Join-Path $private "process-$Kind.etl"
    # Direct private ETW session, non-circular and bounded. No persistent collector,
    # public ETL/XML or global loss/killer attribution claim.
    # https://learn.microsoft.com/windows-server/administration/windows-commands/logman-create-trace
    $command = Start-PrivateProcess $logman @('create', 'trace', $script:etwSession,
        '-p', '{22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716}', $script:etwKeyword, '4',
        '-o', $script:etwPath, '-f', 'bin', '-max', '256', '-bs', '64', '-nb', '16', '64', '-ct', 'system', '-ets') "etw-start-$Kind"
    if ((Wait-PrivateProcess $command 30) -ne 0) { throw 'ETW start failed.' }
    $state.collectorStarted = $true
}

function Stop-PrivateEtw {
    $state.etwStage = 4
    if ($null -eq $script:etwSession) { throw 'ETW session absent.' }
    $command = Start-PrivateProcess $logman @('stop', $script:etwSession, '-ets') "etw-stop-$($state.etwSessionKind)"
    if ((Wait-PrivateProcess $command 30) -ne 0) { throw 'ETW flush failed.' }
    $script:etwSession = $null
}

function Read-PrivateEtw {
    $state.etwStage = 5
    if ($null -ne $script:etwSession) { throw 'ETW must be flushed before decoding.' }
    $file = Get-Item -LiteralPath $script:etwPath -ErrorAction Stop
    if ($file.Length -ge 268435456) {
        $state.collectorBoundExceeded = $true
        throw 'ETL file bound exceeded.'
    }
    if ($file.Length -le 0) { throw 'Empty ETL file.' }
    # Only this provider's process start/stop events; raw decoded fields never
    # leave the runner. ETL requires forward order (-Oldest).
    # https://learn.microsoft.com/powershell/module/microsoft.powershell.diagnostics/get-winevent
    $query = "*[System[Provider[@Guid='{22fb2cd6-0e7b-422b-a0c7-2fad1fd0e716}'] and (EventID=1 or EventID=2)]]"
    Get-WinEvent -Path $script:etwPath -Oldest -FilterXPath $query -MaxEvents 50001 -ErrorAction Stop | ForEach-Object {
        $record = $_
        try {
            if ($script:processEvents.Count -ge 50000) {
                $state.collectorBoundExceeded = $true
                throw 'ETW record bound exceeded.'
            }
            $state.etwStage = 6
            $script:processEvents.Add((ConvertTo-EtwProcessEvent $record.ToXml()))
            $state.etwStage = 5
        } finally { $record.Dispose() }
    }
    if ($script:processEvents.Count -eq 0) { throw 'No ETW process events.' }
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

function Wait-PrivateProcess($Child, [int] $TimeoutSeconds) {
    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    try {
        while (-not $Child.process.WaitForExit(250)) {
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
    $probe = if ($Name -ceq 'before') { 'collectorPreProbe' } else { 'collectorPostProbe' }
    $child = $null
    # Subphase: 0 not started, 1 launch, 2 wait/capture, 3 ETL flush/decode,
    # 4 correlation, 5 child-result assertion, 6 complete. Child result:
    # 0 wait did not return, 1 expected, 2 unexpected. Counts: 2 means >=2.
    # These describe the unchanged probe, not the cause of a collector failure.
    try {
        $state["${probe}Subphase"] = 1
        $child = Start-PrivateProcess $pwsh @('-NoProfile', '-Command', "[Environment]::Exit($Code)") $Name
        # Windows Process.StartTime uses native GetProcessTimes; capture it from
        # the launched handle before waiting, independently of the ETW payload.
        $nativeStart = $child.process.StartTime.ToUniversalTime()
        $state["${probe}Subphase"] = 2
        $state.etwStage = 3
        $result = Wait-PrivateProcess $child 30
        $state["${probe}ChildResult"] = if ($result -eq $Code) { 1 } else { 2 }
        $state["${probe}Subphase"] = 3
        Stop-PrivateEtw
        Read-PrivateEtw
        $state.etwStage = 7
        $state["${probe}Subphase"] = 4
        $life = @{
            hostId = $child.process.Id; exitCode = $Code
            startedUtc = $nativeStart; nativeCreateTicks = $nativeStart.Ticks; exitedUtc = [datetime]::UtcNow
        }
        $pair = @(Get-ProcessCorrelation $script:processEvents $life $begin.AddSeconds(-1) ([datetime]::UtcNow) $probe)
        # Direct launch only; synthetic/baseline hosts have their own launcher
        # chain and retain the existing observed-parent-lifetime validation.
        $parentMatches = $pair[0].parentId -eq $PID
        # 0 unchecked, 1 captured start parent matches worker, 2 mismatch.
        $state["${probe}DirectParent"] = if ($parentMatches) { 1 } else { 2 }
        if (-not $parentMatches) { throw 'Direct probe parent not established.' }
        $state["${probe}Subphase"] = 5
        if ($result -ne $Code) { throw 'Collector probe failed.' }
        $state["${probe}Subphase"] = 6
        $state.etwStage = 8
    } finally {
        # Project only the tracked probe's already-captured numeric records.
        # Do not receive more events here: that could mask the original error.
        if ($null -ne $child) {
            $state["${probe}MatchingStarts"] = [math]::Min(2, @($script:processEvents | Where-Object {
                $_.processId -eq $child.process.Id -and $_.kind -eq 'start'
            }).Count)
            $state["${probe}MatchingStops"] = [math]::Min(2, @($script:processEvents | Where-Object {
                $_.processId -eq $child.process.Id -and $_.kind -eq 'stop'
            }).Count)
        }
    }
}

function Read-IndependentWorkloadEvidence([string] $Trace, [string] $Results) {
    $lifecycle = $null
    try {
        $text = Read-ControllerTrace $Trace
        $state.rawTracePresent = $true
        if ($state.syntheticControl) {
            $state.launcherArgumentsVerified = $true
            $state.privateCanaryObserved = $state.privateCanaryObserved -and $text.Contains($canary)
        }
        $lifecycle = Read-HostLifecycle $text
        if ($state.syntheticControl) { $lifecycle.nativeCreateTicks = Read-ControlCreationWitness $text }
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
        # Under 10m excludes both configured timeouts only with an explicit
        # negative cancellation flag and no termination log.
        $state.defaultMtpTimeoutExcluded = Test-DefaultMtpTimeoutExcluded $state
    } catch {
        # Missing/invalid lifecycle or verdict fails acceptance, not TRX discovery.
    }

    if (-not $state.syntheticControl) {
        if ($state.hostId -gt 0) {
            try {
                # PID-scoped filename presence in this fresh private run, not dump contents
                # or proof that Windows captured no dump elsewhere.
                $dumps = @(Get-ChildItem $Results -File -Recurse -Filter "Aspire.Cli.Tests_$($state.hostId)_crash.dmp")
                $state.matchingDumpPresent = @($dumps | Where-Object { $_.Length -gt 0 }).Count -gt 0
                $state.dumpSearchCompleted = $true
            } catch {
                # An incomplete search is distinct from a completed search with no match.
            }
        }
        try {
            $trx = @(Get-ChildItem $Results -File -Recurse -Filter '*.trx')
            $state.trxPresent = $trx.Count -gt 0
            if ($trx.Count -ne 1 -or $trx[0].Length -gt 67108864) { throw 'Missing or ambiguous test counters.' }
            $counters = Get-TrxCounters ([System.IO.File]::ReadAllText($trx[0].FullName))
            $state.testsTotal = $counters.total
            $state.testsExecuted = $counters.executed
            $state.testsPassed = $counters.passed
            $state.testsFailed = $counters.failed
            $state.zeroTestsExecuted = $counters.executed -eq 0
            $state.countersAvailable = $true
        } catch {
            # Unknown counts must not be reported as zero tests executed.
        }
    }
    return $lifecycle
}

function Confirm-SelectedProcess($Lifecycle, [datetime] $Begin, [datetime] $End) {
    $state.phase = 4
    if ($null -eq $Lifecycle -or $null -eq $state.mtpControllerVerdict) { throw 'Incomplete MTP evidence.' }
    $state.etwStage = 7
    if ($state.mtpVerdictUtc -gt $End) { throw 'MTP verdict outside capture window.' }
    $pair = @(Get-ProcessCorrelation $script:processEvents $Lifecycle $Begin $End)
    $parentStarts = @($script:processEvents | Where-Object {
        $_.processId -eq $pair[0].parentId -and $_.kind -eq 'start'
    })
    $parentObserved = $parentStarts.Count -eq 1 -and $parentStarts[0].utc -le $pair[0].utc
    $parentStops = @($script:processEvents | Where-Object {
        $_.processId -eq $pair[0].parentId -and $_.kind -eq 'stop'
    })
    if ($parentStops.Count -gt 1 -or
        ($parentStops.Count -eq 1 -and ($parentStops[0].utc -lt $pair[0].utc -or
            ($parentObserved -and $parentStops[0].createTicks -ne $parentStarts[0].createTicks)))) {
        throw 'Ambiguous parent lifetime.'
    }
    if (-not $state.syntheticControl -and -not $parentObserved) { throw 'Missing parent start.' }
    $state.events = $pair
    $state.etwCreationIdentityVerified = $true
    $state.parentStartObserved = $parentObserved
    $state.cancellationBeforeStop = $state.cancellationTerminationLogged -and $Lifecycle.cancelUtc -le $pair[1].utc
    $state.selectedProcessCoverageVerified = $true
    $state.etwStage = 8
}

function Complete-WorkloadCapture([string] $Trace, [string] $Results, [datetime] $Begin, [int] $NormalizationFailurePhase) {
    # End/flush the workload session at the same point, even if the wrapper
    # returned an unsupported status. Do not let that or a collector failure
    # discard independently validated controller and test-result evidence.
    $state.phase = 3
    try {
        Confirm-CollectorProbe 'after' 0
        $state.collectorPostProbeVerified = $true
    } catch {
        # Preserve the probe's stage and fail without publishing an OS pair.
    }
    $end = [datetime]::UtcNow
    $lifecycle = Read-IndependentWorkloadEvidence $Trace $Results
    if (-not $state.collectorPostProbeVerified) { throw 'Post-probe failed.' }
    try {
        Confirm-SelectedProcess $lifecycle $Begin $end
    } finally {
        if ($NormalizationFailurePhase -ne 0) { $state.phase = $NormalizationFailurePhase }
    }
    if ($NormalizationFailurePhase -ne 0) { throw 'Invalid normalization evidence.' }
    if (-not $state.syntheticControl) {
        if (-not $state.dumpSearchCompleted) { throw 'Incomplete dump search.' }
        $state.phase = 5
        if (-not $state.countersAvailable -or $state.zeroTestsExecuted) { throw 'Invalid test counters.' }
    }
}

function Read-BaselineExitStatus([int] $Code) {
    $state.dotnetTestExitCode = $Code
    # The pinned helper accepts only 0..255 (8 -> 0, otherwise unchanged).
    # Preserve a signed outer status outside that domain, without normalizing it.
    if ($Code -lt 0 -or $Code -gt 255) { return 3 }
    try {
        $normalize = Start-PrivateLauncher $pwsh @('-NoProfile', '-File', (Join-Path $candidate '.github/workflows/normalize-mtp-exit-code.ps1'), '-ExitCode', "$Code") 'normalize'
        $state.normalizedDotnetTestExitCode = Wait-PrivateProcess $normalize 30
    } catch { return 3 }
    $expectedNormalized = if ($Code -eq 8) { 0 } else { $Code }
    if ($state.normalizedDotnetTestExitCode -ne $expectedNormalized) { return 4 }
    return 0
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
    $logman = Join-Path $env:SystemRoot 'System32/logman.exe'
    Initialize-EtwProvider
    Start-PrivateEtw 1
    Confirm-CollectorProbe 'before' 0
    $state.collectorPreProbeVerified = $true
    Start-PrivateEtw 2
    $begin = [datetime]::UtcNow
    $results = Join-Path $private 'results with spaces'
    $trace = Join-Path $private 'trace with spaces'
    $null = New-Item -ItemType Directory $results, $trace
    $normalizationFailurePhase = 0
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
        "PRIVATE_CONTROL_CREATE_TICKS:$([Diagnostics.Process]::GetCurrentProcess().StartTime.ToUniversalTime().Ticks)"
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
        $state.etwStage = 3
        $code = Wait-PrivateProcess $child 30
        if ($code -ne -1) { throw 'Control exit mismatch.' }
        $state.privateCanaryObserved = (Get-Content (Join-Path $private 'control.stdout') -Raw).Contains($canary) -and
            (Get-Content (Join-Path $private 'control.stderr') -Raw).Contains($canary)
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
        $state.etwStage = 3
        $normalizationFailurePhase = Read-BaselineExitStatus (Wait-PrivateProcess $child 1500)
    }

    Complete-WorkloadCapture $trace $results $begin $normalizationFailurePhase
    if (-not $state.syntheticControl) {
        $state.originalFailureQualified = Test-OriginalFailureQualification $state
        $state.phase = 7
        if ($state.normalizedDotnetTestExitCode -ne 0 -or $state.mtpControllerVerdict -ne 0 -or
            $state.hostExitCode -ne 0 -or $state.testsFailed -ne 0) {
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
    if ($null -ne $script:etwSession) {
        $failedStage = $state.etwStage
        try { Stop-PrivateEtw } catch { if ($state.phase -eq 0) { $state.phase = 3 } }
        $state.etwStage = $failedStage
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
