# Issue delivery and acceptance

The Personal composite action runs the same authored work-item scripts as the native skills. It needs
Python 3.12, GitHub CLI and a step-scoped `GH_TOKEN`. Its pinned action bundle contains the runtime.
It never checks out or executes a contributor's PR code. Personal repository setup owns its caller.

Every operation verifies explicit `personal@tj-agents` selection from the current default branch.
Employer repositories are excluded. Existing merge and approval rules remain in force.

## Link the PR

Use a JSON fence in the PR body. Each issue is a positive number in the same repository. A partial
contribution records delivery; a full contribution can close the issue after its acceptance passes.

```personal-work-items
[{"issue": 42, "completion": "full"}]
```

Closing keywords in descriptions or commit messages and native closing issue links are rejected because
they can close an issue before acceptance. Maintainers should also disable GitHub's **Auto-close issues
with merged linked pull requests** setting. This native administrator control has no verified public API
in this implementation. The action does not claim to configure it.

A default-branch merge receives one delivery comment with its exact commit and frozen issue criteria.
The issue stays open until acceptance. A merge only into a stack parent does not count as delivered.
Changed criteria or a changed PR declaration require reconciliation instead of silently changing an old
receipt's meaning.

## Set acceptance requirements

Typed create/update input can include an `acceptance_gate`. The renderer puts it in a
`personal-acceptance` JSON fence. Missing gates default to manual approval, including imported issues.
Configure automatic checks only when they cover the actual remaining acceptance criteria.

```json
{
  "acceptance_gate": {
    "checks": [
      {"workflow": ".github/workflows/acceptance.yml", "job": "Native acceptance"}
    ],
    "manual": false
  }
}
```

Each selected workflow needs a successful push run on the exact delivered commit in the repository's
default branch. Its exact named job must succeed. Skipped jobs, unrelated builds, PR-only runs, forks,
other commits and earlier success superseded by failure cannot satisfy the gate. Set manual true to
require approval as well as checks. Empty checks with manual false are invalid.

For approval, a maintainer posts this on the issue, replacing the PR number, commit and evidence:

```text
/personal-accept 123 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
Installed Windows and Linux checks passed; evidence: <links to results>.
```

The action fetches the real comment from GitHub and verifies its author and maintainer permission.
The approval applies only to that issue and commit. A bot cannot supply it, and it cannot close other
issues linked to the PR. The action records acceptance before closing and reads back the completed state.

## Record and recover

Personal issue forms provide an explicit Kind and the schema's fields. The issue event normalizes that
same record through the existing renderer, then reconciles repository/owner board placement. Missing
Project permissions fail visibly while retaining the issue number. Supply a separately provisioned
`PERSONAL_PROJECTS_TOKEN` only to the update step if Projects need additional access. CI never discovers
workstation logins.

Routine events use no model. Writes use the tracker's request markers and GitHub readback. Reruns
reconcile an uncertain write before another POST. Scheduled/manual reconciliation provides recovery
for missed events. The manual acceptance dispatch takes an existing approval comment ID.

Source checks, publication, consumer installation, effective required checks and a real issue/PR/acceptance
exercise are separate delivery gates.
