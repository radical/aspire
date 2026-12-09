# Factory timeout baseline

The dispatch-only `reproduce-flaky-tests-worker-validation.yml` is an
investigation route, not a product fix or an efficacy test. It admits only
`radical/aspire:hosting-test-timeout`, attempt 1. No upstream jobs are dispatched.

## Claim and admission

The claim under test is that the original regular Ubuntu x64 project workload
can reproduce the factory's 60-second `Application started.` wait timeout.
The source is pinned to `f78127d6deba38e5d27566627097faeb69f08cc2`.

The launch matches that revision's `run-tests.yml` regular Linux project
command, verified against upstream job `145455185245` of run `47451544527`,
attempt 1:

- Full `Aspire.Hosting.Testing.Tests`, normal xUnit parallelism, Debug CI build.
- Regular quarantine and outerloop exclusions; no method or class selection.
- Original MTP arguments: 10-minute hang timeout and 20-minute session timeout.
  The launcher allows 25 minutes; its step reserves another two for finalization.
  Step deadlines total 59 minutes inside the 60-minute job, including one minute
  for private cleanup and five for upload. Prerequisites/build have separate
  four-/15-minute caps; their failures are setup failures, not reproductions.
- Original Linux prerequisites, package cache, container-image prefix and
  heartbeat. Artifact paths differ because source and diagnostics are checked
  out separately.

Each runner executes the project **once**. There is no pre-test discovery
launch; colored discovery output is not an admission dependency. The recorded
fixed command, privately parsed linked target TRX, and published real
full-project counters are the admission evidence instead.

Before any dispatch, the owner must verify the exact candidate SHA, registered
workflow/ref, available runner budget, absence of duplicate runs, current
authorization, and the intended scale. The default is one runner. Explicit
choices are 1, 10, 50, 100 and 250 distinct runners, with at most ten concurrent
jobs and matrix fail-fast disabled. These are ceilings, not a claim about hosted
capacity or cost entitlement. No setup, summary, automatic canary or fanout job
adds another runner. Workflow concurrency serializes builds; it does not
deduplicate dispatches.

The runner guard requires `RUNNER_ENVIRONMENT=github-hosted`, Linux and x64.
GitHub documents standard Ubuntu runners as
[new VMs per job](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).
Run/attempt, matrix index and allowlisted image metadata are recorded for
admission. Runner names and arbitrary environment values are not published.

## Opt-in failure-retention control

`failure_retention_control` is a typed boolean, default `false`. When enabled,
the job-level guard admits only `runners=1`; invalid combinations cannot start
a runner. The same Ubuntu x64 job runs the unchanged original workload once.
The control remains inside the existing 27-minute collector step, preserving
the 59-minute total step budget and the cleanup/upload reserve.

Every control run is **NON-SAMPLE**, even when the real workload passes or
naturally fails. `runner.json` records `mode=failure_retention_control` and
`baseline_sample_eligible=false` at startup, independently of collector output.
The initial and final control `result.json` use `sample=non_sample`. Consumers
must exclude any run with that mode or eligibility marker; a native receipt
left by an interrupted collector must never override the startup marker.

The wrapper preserves the real result as an allowlisted `workload_sample`,
target outcome/timestamps and numeric counters; native `status.json` remains
unchanged. Only a zero collector exit with a finalized, identity-verified,
cleaned-up receipt, a written status receipt, and all 159 tests passed reaches
the deliberate exit **86**. `injected_failure=true` identifies that path.
This exit occurs after collector finalization but before the unchanged
always-cleanup/upload sequence.

A natural collector/workload failure keeps its native nonzero exit and
`injected_failure=false`; it is control evidence, not a baseline reproduction.
A zero exit with missing, malformed or incomplete finalization fails closed
with exit 1, without claiming injection. Always-cleanup restores a minimal
non-sample receipt if the wrapper was interrupted before projection.
Setup failures retain the startup non-sample marker. The four-file upload
allowlist and seven-day retention are unchanged.

## Diagnostic overlay

The incident checkout must initially be clean. The helper applies a separately
identified, diagnostic-only overlay to `DistributedApplicationFixtureOfT.cs`.
The original checkout HEAD remains pinned; `overlay.json` records its original
and overlaid Git blob IDs and the overlay implementation identity. The helper
checks the exact allowed source diff before and after the test launch.

Only `DistributedApplicationFixture<Projects.TestingAppHost1_AppHost>` receives
a private DCP folder, debug diagnostics and preserved executable logs. Its
atomically renamed fixture marker binds that folder to the entry point,
test-host PID and unique fixture instance. A matching shutdown marker freezes
capture after the existing fixture disposal; the remaining project workload
continues unchanged. Stable raw tails are recorded only when they change,
and terminal records have reserved capacity within the 400-observation limit.
Controllers outside this folder are never inspected. A missing marker or
ambiguous controller is a gap, never a reason to probe another `mywebapp1`.

The fixture adds a bounded passive logger sink, not a resource-log subscriber
or filter. Its lifetime does **not** prove that `ResourceLoggerForwarderService`
or the independent waiter's subscription was active. The sink buffers only
the fixture's `.Resources.mywebapp1` category and writes it during fixture
disposal. Test source, readiness wait, existing application log levels,
filters, parallelism and timeouts are not changed. Instrumentation still has
overhead; this is an instrumented baseline, not an identical timing environment.

## Receipts and qualifying outcomes

`result.json` distinguishes:

- `target_passed`: one linked literal target result is Passed, with 159
  executed project tests and internally consistent counters.
- `reproduced_banner_timeout`: the same workload's target failed with
  `System.TimeoutException : The operation has timed out.` at
  `TestingFactoryTests.HttpClientGetTest`, `TestingFactoryTests.cs:line 53`.
- `unrelated_target_failure`: the target failed for another reason.
- `invalid_sample`: setup, identity, zero/short workload, missing/ambiguous
  result, skipped target or inconsistent counters prevented admission.

The launcher exit code is retained independently: an unrelated project failure
can fail a job even if its target passed. Neither job success nor passing
builder controls substitutes for the target result. The initial receipt stays
invalid if setup never reaches the test step.

A timeout alone is not a diagnosis. `confirmed_in_window_response` requires
a positive HTTPS response wholly inside the target's exact TRX window, linked
to the selected fixture's direct HTTPS backend and a stable listener owner.
It is an independent discriminator, not proof of why the banner wait failed.
Absent sink/raw lines remain inconclusive for delivery and subscriptions.

The resolver reads the incident DCP `New Endpoint(s) created` record for the
selected executable and HTTPS service, not the proxy's separately configured
listener or initially empty backend configuration. It requires a unique exact
Linux listener inode and an owning process in the recorded executable's
bounded descendant tree. PID/start ticks, parent chain and socket ownership
are checked independently **before and after every address's probe**.
`dotnet run` can have a child listener; neither its root PID nor an earlier
IPv4 check is sufficient to attribute a later IPv6 response.
Backend reassignment or ambiguous linkage invalidates its cached positives,
including probes overlapping a later-read DCP change. A terminal Linux state
(`Z`/`X`/`x`) with unchanged PID/start ticks stops probing but preserves earlier
valid evidence; actual PID/start-time drift still invalidates attribution.

Linux `/proc/PID/net/tcp*` describes the network namespace, whereas `/fd`
provides socket ownership. Live `/task/TID/children` is only candidate discovery,
never evidence of absence. Reads are capped: 16 processes, four ancestry
levels, 128 threads and 512 descriptors per process, and 256 KiB per TCP table.
Missing, changing, ambiguous or over-limit linkage is unknown:
[TCP tables](https://docs.kernel.org/networking/proc_net_tcp.html),
[descriptor inodes](https://man7.org/linux/man-pages/man5/proc_pid_fd.5.html),
[live-child limitations](https://man7.org/linux/man-pages/man5/proc_tid_children.5.html).

Each loopback address has its own exact-window state:

- `confirmed_attributable_response`: stable attributable HTTPS 200 with the
  expected nonempty JSON array.
- `transport_indeterminate`: sampled in-window but not a confirmed attributable
  response, including curl 28/status 0 or changing ownership.
- `not_sampled`: no probe wholly in-window; samples outside it do not substitute.

Transport failures never establish app unavailability. One confirmed address
can be a positive discriminator while the other address remains unknown.
A fast normal pass may have no in-window probe and still qualify as a target
pass; it provides no timeout diagnosis. Each address retains at most one
allowlisted positive control, preferring an in-window response, otherwise
before/after or boundary-overlapping evidence. The receipt includes its
explicit window label, numeric backend port and before/after listener proof.
An out-of-window control distinguishes successful diagnostic probing from
transport/no sample; it never changes the target outcome or qualifies as
in-window timeout evidence.

`status.json` also reports `dcp_milestones` independently of TLS probing.
The collector recognizes the selected executable's `Starting Executable...`,
`Starting process...`, and `Executable run changed` records, the validated HTTPS
backend mapping, and stdout/stderr path declarations. These are observations
of records, not proof of successful process creation, a listening app, or
delivery through the log pipeline. `run_other` reports a parsed state other
than `Running`; it is not a startup failure signal. Compare declarations with
`raw_streams_observed` to see which streams were actually captured.

Each recorded milestone has one or more `before_test`, `during_test`, or
`after_test` labels, based on the record timestamp within the fixture lifetime
and its relation to the exact TRX window. A later shutdown record does not
replace earlier evidence. In `verified` scope an omitted milestone has no
matching record in the bounded controller scan, not evidence that the event
didn't occur. `incomplete` scope may retain individually attributable records
but does not support even a no-matching-record conclusion. `invalid` or
`ambiguous` scope suppresses all milestones.

For an unavailable sink, `sink.failure_reason` distinguishes `missing`,
`oversized`, `malformed`, `truncated`, `invalid_open`, `invalid_close`,
`invalid_order`, `test_window_unavailable`, and `unknown` (no typed parse
result). It does not change sink admission or imply a subscription state.

Artifacts are isolated by matrix index and expire after seven days:

- `runner.json` and `overlay.json`: bounded allowlisted runner/source identities.
- `result.json`: allowlisted classification, numeric project counters, exact
  target timestamps/outcome, and independent launcher exit.
- `status.json`: bounded marker/status observations, typed DCP and sink
  evidence, per-address window counters, and typed before/after positive
  listener proofs. It explicitly leaves forwarder/waiter subscriptions unknown.

Only these four explicit files are uploaded. No launcher/TRX/sink/raw tails,
stacks, error strings, URLs, bodies or arbitrary payloads are public—even
after regex redaction. Prerequisite/build/test/heartbeat output is drained into
bounded 256 KiB runner-private tails, not workflow stdout/stderr. Captured raw
streams are 64 KiB each; sink output is bounded at 80 KiB, observations at
400 × 4 KiB, and reduced private TRX at 256 KiB. Original generated project
results are parser inputs (64 MiB TRX limit), not additional retained copies.
Private captures/results are purged before upload, including setup failures.
The hosted VM's original generated build/DCP files remain runner-private and
are removed with the VM. Missing evidence is reported, never inferred from
a shared resource name.

## Local checks and next gate

```bash
python3 -m unittest discover -s .github/workflows -p 'test_aspire_factory_timeout.py' -v
actionlint .github/workflows/reproduce-flaky-tests-worker-validation.yml
git --no-pager diff --check
```

The offline suite exercises routing, linked full-project TRX admission,
negative/zero cases, boundedness, real-helper result replay and the control's
actual workflow shell/admission conditions; it is not automatically
executed by regular CI. All files remain covered by the existing workflow
infrastructure selection rule. This manual diagnostic lane is not a new
regular-product test target.

Offline checks and an unreproduced hosted baseline establish no fix efficacy.
After a genuine baseline reproduction, any product fix requires separate
authorization and verification at least twice the reproducing baseline scale,
with contemporaneous arms. A fresh independent review of the exact candidate
diff is required before any push; dispatch needs its own owner admission.
