Title: Show rolling CI health in the Aspire Team App

## Description

Add a rolling CI health view to the Aspire Team App canvas, with repository and lane details, recent runs, freshness, and locally generated reports. Bundle the local report runtime and read compatible provider-scoped snapshots from `memory/ci-health` (`ci-health-seed.json.gz`, envelope v3/state v6/evidence v3).

Depends on #23283. Open against `main` after that PR merges; the patch series currently uses its head as a base.

Validation:
- `node --test .github/extensions/aspire-team-app/*.test.mjs` — passed, 362 tests.
- `node .github/extensions/validate-extensions.mjs` — passed.
- `cd .github/extensions/aspire-team-app/ci-health && python3 -m unittest discover -s tests` — passed, 64 tests.
- `dotnet test --project tests/CiHealth.Tests/CiHealth.Tests.csproj --no-launch-profile -p:NuGetAudit=false -- --filter-not-trait 'quarantined=true' --filter-not-trait 'outerloop=true'` — passed, 164 tests. NuGet vulnerability-data access failed without `NuGetAudit=false`.
- Rendered the standalone report offline from the public `memory/ci-health` snapshot at `c79c4b8645c4a561b7908633226d0cbc389f9233`. Azure and release discovery were not collected in this check; an end-to-end canvas generation with Azure credentials remains unverified.

The extension validation workflow runs JavaScript tests but not the bundled Python tests; adding CI coverage requires a follow-up outside this patch's team-app-only scope.

## Checklist

- Is this feature complete?
  - [ ] Yes. Ready to ship.
  - [x] No. Follow-up changes expected.
- Are you including unit tests for the changes and scenario tests if relevant?
  - [x] Yes
  - [ ] No
- Did you add public API?
  - [ ] Yes
    - If yes, did you have an API Review for it?
      - [ ] Yes
      - [ ] No
    - Did you add `<remarks />` and `<code />` elements on your triple slash comments?
      - [ ] Yes
      - [ ] No
  - [x] No
- Does the change make any security assumptions or guarantees?
  - [x] Yes
    - If yes, have you done a threat model and had a security review?
      - [ ] Yes
      - [x] No
  - [ ] No
