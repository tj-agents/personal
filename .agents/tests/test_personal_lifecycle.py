import base64
import json
import sys
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "personal/utility/work-item"
sys.path.insert(0, str(SCRIPTS))
lifecycle = import_module("lifecycle")
github = import_module("github_tracker")
records = import_module("tj_personal_work_items.records")
gate_module = import_module("tj_personal_work_items.acceptance")

REPO = "owner/project"
SHA = "a" * 40
BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}
GATE = {
    "checks": [
        {"workflow": ".github/workflows/acceptance.yml", "job": "Native acceptance"}
    ],
    "manual": False,
}


def contribution(completion: str = "full") -> str:
    return (
        "Changes the requested behavior.\n\n```personal-work-items\n"
        + json.dumps([{"issue": 1, "completion": completion}])
        + "\n```"
    )


def item(gate: object = None) -> dict[str, Any]:
    value = {key: "Observed " + key for key in records.skeleton("feature")}
    value["kind"] = "feature"
    if gate is not None:
        value["acceptance_gate"] = gate
    return value


class FakeForge:
    def __init__(self, gate: object = None) -> None:
        self.issue: dict[str, Any] = {
            "number": 1,
            "node_id": "issue-1",
            "state": "open",
            "title": "Observed title",
            "html_url": f"https://github.com/{REPO}/issues/1",
            "body": github.body_for(item(gate), "issue-request-0001"),
        }
        self.pr: dict[str, Any] = {
            "number": 2,
            "body": contribution(),
            "merged": True,
            "merge_commit_sha": SHA,
            "merged_at": "2026-10-26T20:00:00Z",
            "base": {"ref": "main", "repo": {"full_name": REPO}},
        }
        self.comments: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str, Any]] = []
        self.runs: list[dict[str, Any]] = [
            {
                "id": 10,
                "run_attempt": 1,
                "head_sha": SHA,
                "head_branch": "main",
                "head_repository": {"full_name": REPO},
                "event": "push",
                "path": ".github/workflows/acceptance.yml",
                "status": "completed",
                "conclusion": "success",
            }
        ]
        self.jobs: list[dict[str, Any]] = [
            {"name": "Native acceptance", "conclusion": "success"}
        ]
        self.selected = True
        self.commits = [{"commit": {"message": "Implement requested behavior"}}]
        self.closing: list[dict[str, int]] = []
        self.lost_comment_response = False
        self.contained = True
        self.permission = "maintain"
        self.human_comment: dict[str, Any] = {
            "id": 50,
            "user": {"login": "maintainer", "type": "User"},
            "body": f"/personal-accept 2 {SHA}\nInstalled acceptance passed.",
            "issue_url": f"https://api.github.com/repos/{REPO}/issues/1",
        }

    def request(
        self, method: str, endpoint: str, payload: Any = None, paginate: bool = False
    ) -> Any:
        self.calls.append((method, endpoint, deepcopy(payload)))
        prefix = f"repos/{REPO}"
        if endpoint == prefix:
            return {"full_name": REPO, "default_branch": "main"}
        if endpoint.startswith(prefix + "/contents/.agents/plugins.json"):
            selection = {
                "schema_version": 1,
                "plugins": ["personal@tj-agents"] if self.selected else [],
                "marketplaces": {"tj-agents": {"repository": "tj-agents/marketplace"}},
            }
            return {
                "content": base64.b64encode(json.dumps(selection).encode()).decode()
            }
        if endpoint.startswith(prefix + "/compare/"):
            return {"status": "ahead" if self.contained else "diverged"}
        if endpoint == prefix + "/pulls/2":
            return deepcopy(self.pr)
        if endpoint.startswith(prefix + "/pulls/2/commits"):
            return deepcopy(self.commits)
        if endpoint.startswith(prefix + "/pulls?"):
            return [deepcopy(self.pr)]
        if endpoint.startswith(prefix + "/commits/"):
            return [deepcopy(self.pr)]
        if endpoint == "graphql":
            if "closingIssuesReferences" in payload["query"]:
                return {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "closingIssuesReferences": {"nodes": self.closing}
                            }
                        }
                    }
                }
            raise github.APIError("Projects permission missing", 403)
        if endpoint == prefix + "/issues/1":
            if method == "PATCH":
                self.issue.update(payload)
            return deepcopy(self.issue)
        if endpoint == prefix + "/issues/comments/50":
            return deepcopy(self.human_comment)
        if endpoint.startswith(prefix + "/issues/1/comments"):
            if method == "POST":
                comment = {
                    "id": len(self.comments) + 1,
                    "body": payload["body"],
                    "html_url": (
                        f"https://github.com/{REPO}/issues/1"
                        f"#issuecomment-{len(self.comments) + 1}"
                    ),
                    "user": BOT,
                }
                self.comments.append(comment)
                if self.lost_comment_response:
                    self.lost_comment_response = False
                    raise github.APIError("response lost")
                return deepcopy(comment)
            return deepcopy(self.comments)
        if "/collaborators/" in endpoint:
            return {"permission": self.permission}
        if endpoint.startswith(prefix + "/actions/runs?"):
            return {"workflow_runs": deepcopy(self.runs)}
        if endpoint.startswith(prefix + "/actions/runs/10/attempts/"):
            return {"jobs": deepcopy(self.jobs)}
        raise AssertionError((method, endpoint, payload, paginate))


@pytest.fixture
def forge() -> FakeForge:
    return FakeForge()


def test_merge_records_pending_without_inventing_acceptance(forge: FakeForge) -> None:
    engine = lifecycle.Lifecycle(REPO, forge)
    assert engine.reconcile(2)["items"][0]["state"] == "verification-pending"
    engine.reconcile(2)
    assert len(forge.comments) == 1
    assert forge.issue["state"] == "open"


def test_exact_acceptance_closes_once_with_durable_readback() -> None:
    forge = FakeForge(GATE)
    engine = lifecycle.Lifecycle(REPO, forge)
    assert engine.reconcile(2)["items"][0]["state"] == "accepted"
    assert forge.issue["state"] == "closed"
    assert forge.issue["state_reason"] == "completed"
    assert len(forge.comments) == 2
    engine.reconcile(2)
    assert len(forge.comments) == 2


@pytest.mark.parametrize("completion", ["partial", "full"])
def test_partial_or_failed_acceptance_stays_open(completion: str) -> None:
    forge = FakeForge(GATE)
    forge.pr["body"] = contribution(completion)
    forge.jobs[0]["conclusion"] = "skipped"
    engine = lifecycle.Lifecycle(REPO, forge)
    assert engine.reconcile(2)["items"][0]["state"] == "verification-pending"
    assert forge.issue["state"] == "open"


def test_partial_work_never_closes_on_green_acceptance() -> None:
    forge = FakeForge(GATE)
    forge.pr["body"] = contribution("partial")
    lifecycle.Lifecycle(REPO, forge).reconcile(2)
    assert forge.issue["state"] == "open"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("head_sha", "b" * 40),
        ("head_branch", "Feature/Other"),
        ("event", "pull_request"),
        ("path", ".github/workflows/build.yml"),
        ("conclusion", "failure"),
        ("status", "in_progress"),
        ("head_repository", {"full_name": "fork/project"}),
    ],
)
def test_unrelated_or_incomplete_run_cannot_satisfy_gate(
    field: str, value: Any
) -> None:
    forge = FakeForge(GATE)
    forge.runs[0][field] = value
    lifecycle.Lifecycle(REPO, forge).reconcile(2)
    assert forge.issue["state"] == "open"


def test_newer_failed_run_overrides_earlier_green() -> None:
    forge = FakeForge(GATE)
    newer = {**forge.runs[0], "id": 11, "conclusion": "failure"}
    forge.runs.append(newer)
    lifecycle.Lifecycle(REPO, forge).reconcile(2)
    assert forge.issue["state"] == "open"


@pytest.mark.parametrize("base", ["Feature/Parent", "other"])
def test_stack_only_merge_does_not_record_default_branch_delivery(base: str) -> None:
    forge = FakeForge(GATE)
    forge.pr["base"]["ref"] = base
    assert lifecycle.Lifecycle(REPO, forge).reconcile(2)["state"] == "not-delivered"
    assert not forge.comments


def test_closed_unmerged_pr_has_no_delivery(forge: FakeForge) -> None:
    forge.pr["merged"] = False
    assert lifecycle.Lifecycle(REPO, forge).reconcile(2)["state"] == "not-delivered"
    assert not forge.comments


def test_merge_must_still_exist_on_default_branch(forge: FakeForge) -> None:
    forge.contained = False
    with pytest.raises(github.ItemError, match="not present"):
        lifecycle.Lifecycle(REPO, forge).reconcile(2)
    assert not forge.comments


def test_lost_post_response_reconciles_same_comment(forge: FakeForge) -> None:
    forge.lost_comment_response = True
    lifecycle.Lifecycle(REPO, forge).reconcile(2)
    assert len(forge.comments) == 1


def test_human_cannot_forge_delivery_receipt(forge: FakeForge) -> None:
    engine = lifecycle.Lifecycle(REPO, forge)
    engine.reconcile(2)
    forge.comments[0]["user"] = {"type": "User", "login": "someone", "id": 42}
    with pytest.raises(github.ItemError, match="trusted"):
        engine.reconcile(2)
    assert forge.issue["state"] == "open"


def test_changed_issue_criteria_require_reconciliation(forge: FakeForge) -> None:
    engine = lifecycle.Lifecycle(REPO, forge)
    engine.reconcile(2)
    changed = item()
    changed["acceptance"] = "Additional installed behavior"
    forge.issue["body"] = github.body_for(changed, "issue-request-0001")
    with pytest.raises(github.ItemError, match="different facts"):
        engine.reconcile(2)
    assert forge.issue["state"] == "open"


@pytest.mark.parametrize("permission", ["read", "write", "none"])
def test_read_approval_requires_real_maintainer(
    forge: FakeForge, permission: str
) -> None:
    forge.permission = permission
    with pytest.raises(github.ItemError, match="maintainer"):
        lifecycle.Lifecycle(REPO, forge).read_approval(50)


def test_verified_read_approval_is_bound_to_exact_issue_and_revision(
    forge: FakeForge,
) -> None:
    engine = lifecycle.Lifecycle(REPO, forge)
    pr, human = engine.read_approval(50)
    assert engine.reconcile(pr, human)["items"][0]["state"] == "accepted"


@pytest.mark.parametrize("field", ["issue", "commit"])
def test_read_approval_cannot_spill_into_other_issue_or_revision(
    forge: FakeForge, field: str
) -> None:
    human = lifecycle.Approval(
        issue=2 if field == "issue" else 1,
        commit="b" * 40 if field == "commit" else SHA,
        evidence="Unrelated acceptance",
    )
    lifecycle.Lifecycle(REPO, forge).reconcile(2, human)
    assert forge.issue["state"] == "open"


def test_bot_comment_cannot_impersonate_read_approval(forge: FakeForge) -> None:
    forge.human_comment["user"] = BOT
    with pytest.raises(github.ItemError, match="maintainer"):
        lifecycle.Lifecycle(REPO, forge).read_approval(50)


@pytest.mark.parametrize(
    "body",
    [
        "No reference",
        contribution() + "\nFixes #1",
        contribution() + "\nCloses owner/project#1",
    ],
)
def test_pr_admission_rejects_missing_or_early_closing_reference(body: str) -> None:
    with pytest.raises(github.ItemError):
        lifecycle.Contribution.from_body(body)


def test_native_manual_closing_link_cannot_bypass_gate(forge: FakeForge) -> None:
    forge.closing = [{"number": 1}]
    with pytest.raises(github.ItemError, match="native closing"):
        lifecycle.Lifecycle(REPO, forge).validate_pr(2)


def test_commit_closing_keyword_cannot_bypass_gate(forge: FakeForge) -> None:
    forge.commits[0]["commit"]["message"] = "Fixes #1"
    with pytest.raises(github.ItemError, match="commits"):
        lifecycle.Lifecycle(REPO, forge).validate_pr(2)


def test_pr_admission_accepts_typed_existing_issue(forge: FakeForge) -> None:
    assert lifecycle.Lifecycle(REPO, forge).validate_pr(2)[0].issue == 1
    assert not forge.comments


def test_unselected_repository_refuses_writes(forge: FakeForge) -> None:
    forge.selected = False
    with pytest.raises(github.ItemError, match="adoption"):
        lifecycle.Lifecycle(REPO, forge).reconcile(2)
    assert not forge.comments


def test_forged_event_repository_refuses_writes(forge: FakeForge) -> None:
    with pytest.raises(github.ItemError, match="event repository"):
        lifecycle.event(
            lifecycle.Lifecycle(REPO, forge),
            "issues",
            {
                "repository": {"full_name": "someone/else"},
                "issue": {"number": 1},
            },
        )
    assert not forge.comments


@pytest.mark.parametrize(
    "gate",
    [
        {"checks": [], "manual": False},
        {"checks": [], "manual": "yes"},
        {"checks": [{"workflow": "../evil.yml", "job": "Acceptance"}], "manual": False},
        {
            "checks": [{"workflow": ".github/workflows/a.yml", "job": ""}],
            "manual": False,
        },
    ],
)
def test_invalid_acceptance_contract_cannot_be_recorded(gate: object) -> None:
    with pytest.raises(github.ItemError):
        records.validate(item(gate))


def test_issue_form_normalization_preserves_identity_after_board_failure(
    forge: FakeForge,
) -> None:
    forge.issue["body"] = (
        "### Kind\n\nfeature\n\n### Summary\n\nRequested behavior\n\n"
        "### Desired outcome\n\nUseful result\n\n### Scope\n\nPersonal\n\n"
        "### Acceptance criteria\n\nObserved result\n"
    )
    engine = lifecycle.Lifecycle(REPO, forge)
    for _ in range(2):
        with pytest.raises(github.ItemError, match="board placement"):
            engine.normalize_issue(1)
    metadata, _ = github.metadata(forge.issue["body"])
    assert metadata["kind"] == "feature"
    writes = [call for call in forge.calls if call[0] == "PATCH"]
    assert len(writes) == 1
    assert not any(
        call[0] == "POST" and call[1].endswith("/issues") for call in forge.calls
    )


def test_issue_rendering_round_trips_explicit_gate() -> None:
    forge = FakeForge(GATE)
    _, gate = lifecycle._issue_body(forge.issue)
    assert gate.document() == GATE


def test_native_auto_close_without_acceptance_is_reported(forge: FakeForge) -> None:
    forge.issue.update(state="closed", state_reason="completed")
    with pytest.raises(github.ItemError, match="without matching acceptance"):
        lifecycle.Lifecycle(REPO, forge).reconcile(2)


def test_wrong_approval_comment_identity_is_rejected(forge: FakeForge) -> None:
    forge.human_comment["id"] = 51
    with pytest.raises(github.ItemError, match="comment identity"):
        lifecycle.Lifecycle(REPO, forge).read_approval(50)


def test_issue_form_cannot_silently_discard_extra_text(forge: FakeForge) -> None:
    forge.issue["body"] = "Keep this history.\n\n### Kind\n\nfeature"
    with pytest.raises(github.ItemError, match="outside its form"):
        lifecycle.Lifecycle(REPO, forge).normalize_issue(1)
    assert forge.issue["body"].startswith("Keep this history.")
    assert not any(call[0] == "PATCH" for call in forge.calls)


def test_issue_form_duplicate_fields_are_rejected(forge: FakeForge) -> None:
    forge.issue["body"] = "### Kind\n\nfeature\n\n### Kind\n\nfeature"
    with pytest.raises(github.ItemError, match="duplicate or unknown"):
        lifecycle.Lifecycle(REPO, forge).normalize_issue(1)


def test_boolean_selection_version_is_not_valid_adoption(forge: FakeForge) -> None:
    class InvalidSelection(FakeForge):
        def request(
            self,
            method: str,
            endpoint: str,
            payload: Any = None,
            paginate: bool = False,
        ) -> Any:
            value = super().request(method, endpoint, payload, paginate)
            if "/contents/" in endpoint:
                selection = json.loads(base64.b64decode(value["content"]))
                selection["schema_version"] = True
                value["content"] = base64.b64encode(
                    json.dumps(selection).encode()
                ).decode()
            return value

    with pytest.raises(github.ItemError, match="adoption"):
        lifecycle.Lifecycle(REPO, InvalidSelection()).reconcile(2)


def test_action_bundle_contains_its_referenced_runtime() -> None:
    root = Path(__file__).resolve().parents[2]
    action = root / ".github/actions/work-items"
    script = (
        action / "../../../.agents/personal/utility/work-item/lifecycle.py"
    ).resolve()
    assert script == SCRIPTS / "lifecycle.py"
    assert (
        script.parent / "runtime/src/tj_personal_work_items/acceptance.py"
    ).is_file()
