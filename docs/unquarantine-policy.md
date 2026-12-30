# Unquarantine Policy

## Overview

Tests that have been quarantined (marked with `[QuarantinedTest]`) must meet strict criteria before they can be unquarantined. A code fix alone is not sufficient — the test must demonstrate sustained reliability on every platform it runs on.

## Policy

A quarantined test can be unquarantined when it has **zero failures for at least 21 consecutive days on every operating system the test runs on in the quarantine CI runs**: the OSes its project runs on there, except an OS where the test is skipped by design (for example a container test on Windows). A skip by design is not missing evidence; no results at all on an OS the project runs on, or any failure, blocks it.

Which OSes a project runs on:

- Its `RunOnGithubActionsWindows`, `RunOnGithubActionsLinux`, and `RunOnGithubActionsMacOS` properties decide. Windows and Linux default to on (`eng/Testing.props`); macOS defaults to off (`eng/Testing.targets`).
- `eng/SpecializedTestRunsheetBuilderBase.targets` emits a quarantine runsheet entry for an OS only when that property is `true`. For example, `tests/Aspire.Hosting.Tests` does not set `RunOnGithubActionsMacOS`, so it has no macOS quarantine job.
- Read conditional values with the scheduled run in mind: `tests/Aspire.Templates.Tests` enables macOS only outside pull requests, so its scheduled quarantine runs include macOS.

Tests skipped by design: `[RequiresFeature(TestFeature.ContainerRuntime)]` skips container tests on CI everywhere but Linux (`tests/Aspire.TestUtilities/RequiresFeatureAttribute.cs`), so a container test's window covers Linux only.

The quarantine CI workflow (`tests-quarantine.yml`) runs every 2 hours. Decide from the per-OS test results of those runs. The former tracking dashboard, https://github.com/microsoft/aspire/issues/8813, is closed and its data stops in June 2026.

## What This Means for Fixing Flaky Tests

When you fix a quarantined test:

1. **DO** apply your fix and push it
2. **DO** verify the fix via the reproduce workflow (`reproduce-flaky-tests.yml`)
3. **DO NOT** unquarantine the test in the same PR — leave the `[QuarantinedTest]` attribute in place
4. **DO NOT** close the tracking issue — a separate process monitors the 21-day window and closes issues when the criteria are met

The test will continue running in the quarantine CI. If your fix is correct, the failure rate will drop to 0%. After 21 days of zero failures, a separate process (or a human) will unquarantine the test and close the issue.

## Why 21 Days?

Some flaky tests fail rarely (1-5% rate) or only under specific conditions (load, time-of-day, runner hardware). A 21-day window with runs every 2 hours provides ~252 data points per OS (~504 for a test that runs on Windows and Linux, ~756 when it also runs on macOS), giving high confidence that the fix is durable.

## Exceptions

- If the test was quarantined due to a **test infrastructure bug** (not a timing/race issue) and the fix is clearly correct, a shorter observation period may be acceptable at maintainer discretion.
- If the failure rate was extremely high (>80%) and drops to 0% immediately after the fix, maintainers may choose to unquarantine sooner.

In all cases, the decision to unquarantine is made by reviewing the tracking data, not by the agent that applied the fix.
