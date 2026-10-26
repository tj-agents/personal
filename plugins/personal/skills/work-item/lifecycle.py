"""Deterministic Personal issue delivery and acceptance, using GitHub as truth."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Protocol, cast
from urllib.parse import quote

from github_tracker import (
    GitHub,
    Tracker,
    body_for,
    digest,
    json_text,
    metadata,
)
from tj_personal_work_items.acceptance import FENCE, AcceptanceGate
from tj_personal_work_items.records import KINDS, ItemError, schema_for, validate

type Document = dict[str, Any]
PR_FENCE: Final = "personal-work-items"
DELIVERY_MARKER: Final = "personal-delivery:v1"
ACCEPTED_MARKER: Final = "personal-accepted:v1"
SHA = re.compile(r"[a-f0-9]{40}")
CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s*"
    r"(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?\#[1-9][0-9]*",
    re.IGNORECASE,
)
RECEIPT = re.compile(rf"<!-- {re.escape(DELIVERY_MARKER)} (.+) -->")
ACCEPTANCE = re.compile(rf"<!-- {re.escape(ACCEPTED_MARKER)} (.+) -->")


class Forge(Protocol):
    def request(
        self, method: str, endpoint: str, payload: object = None, paginate: bool = False
    ) -> Any: ...


class Completion(StrEnum):
    PARTIAL = "partial"
    FULL = "full"


def _object(value: object, name: str) -> Document:
    if not isinstance(value, dict):
        raise ItemError(f"{name} must be an object")
    return value


def _number(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ItemError(f"{name} must be a positive integer")
    return value


def _sha(value: object) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ItemError("expected a complete lowercase commit SHA")
    return value


def _fence(body: str, name: str) -> object | None:
    found = re.findall(
        rf"^```{name}\r?\n(.*?)^\`\`\`[ \t]*$", body, re.MULTILINE | re.DOTALL
    )
    if len(found) > 1:
        raise ItemError(f"duplicate {name} declarations")
    if not found:
        return None
    try:
        value: object = json.loads(found[0])
        return value
    except ValueError as error:
        raise ItemError(f"{name} must contain valid JSON") from error


@dataclass(frozen=True, slots=True)
class Contribution:
    issue: int
    completion: Completion

    @classmethod
    def from_body(cls, body: str) -> tuple[Contribution, ...]:
        if CLOSING.search(body):
            raise ItemError(
                "closing keywords bypass acceptance; use personal-work-items"
            )
        value = _fence(body, PR_FENCE)
        if not isinstance(value, list) or not value:
            raise ItemError("PR requires a nonempty personal-work-items JSON fence")
        result = []
        for entry in value:
            entry = _object(entry, "contribution")
            if set(entry) != {"issue", "completion"}:
                raise ItemError("contribution requires exactly issue and completion")
            try:
                completion = Completion(entry["completion"])
            except (ValueError, TypeError) as error:
                raise ItemError("completion must be partial or full") from error
            result.append(cls(_number(entry["issue"], "issue"), completion))
        if len({entry.issue for entry in result}) != len(result):
            raise ItemError("each issue must be declared once")
        return tuple(result)


@dataclass(frozen=True, slots=True)
class Delivery:
    pull_request: int
    issue: int
    commit: str
    body_hash: str
    completion: Completion
    gate: AcceptanceGate

    def document(self) -> Document:
        return {
            "pull_request": self.pull_request,
            "issue": self.issue,
            "commit": self.commit,
            "body_hash": self.body_hash,
            "completion": self.completion.value,
            "gate": self.gate.document(),
        }


@dataclass(frozen=True, slots=True)
class Approval:
    issue: int
    commit: str
    evidence: str


def _trusted(comment: Document) -> bool:
    user = _object(comment.get("user"), "comment author")
    app = comment.get("performed_via_github_app") or {}
    return user.get("type") == "Bot" and (
        (user.get("login") == "github-actions[bot]" and user.get("id") == 41898282)
        or (user.get("login") == "tomjseery-bot[bot]" and app.get("id") == 5397553)
    )


def _issue_body(issue: Document) -> tuple[str, AcceptanceGate]:
    body = issue.get("body")
    if not isinstance(body, str):
        raise ItemError("issue body must be text")
    body = body.replace("\r\n", "\n")
    info, text = metadata(body)
    if digest(text) != info["render_hash"]:
        raise ItemError(
            "issue body changed outside its typed writer; reconcile it first"
        )
    raw = _fence(text, FENCE)
    try:
        gate = AcceptanceGate() if raw is None else AcceptanceGate.parse(raw)
    except ValueError as error:
        raise ItemError(str(error)) from error
    return body, gate


class Lifecycle:
    def __init__(
        self, repository: str, api: Forge, board_api: Forge | None = None
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ItemError("repository must be owner/name")
        owner, name = repository.casefold().split("/")
        if owner == "infonetica" or (owner == "tj-agents" and name == "infonetica"):
            raise ItemError("Personal automation cannot run in employer repositories")
        self.repository = repository
        self.api = api
        self.prefix = f"repos/{repository}"
        # Existing tracker is the untyped transport boundary shared with native skills.
        self.tracker = Tracker(  # type: ignore[no-untyped-call]
            {"repository": repository, "issue_types": {}},
            api=api,
            board_api=board_api or api,
        )

    def _repo(self) -> Document:
        repo = _object(self.api.request("GET", self.prefix), "repository")
        if repo.get("full_name", "").casefold() != self.repository.casefold():
            raise ItemError("unexpected repository response")
        return repo

    def _contents(self, path: str, revision: str) -> object:
        result = _object(
            self.api.request(
                "GET", f"{self.prefix}/contents/{path}?ref={quote(revision, safe='')}"
            ),
            "repository file",
        )
        try:
            return json.loads(base64.b64decode(result["content"], validate=False))
        except (ValueError, KeyError, TypeError) as error:
            raise ItemError(f"invalid repository file: {path}") from error

    def adopted(self) -> str:
        branch = self._repo().get("default_branch")
        if not isinstance(branch, str) or not branch:
            raise ItemError("repository has no default branch")
        selection = _object(self._contents(".agents/plugins.json", branch), "selection")
        market = _object(selection.get("marketplaces"), "marketplaces").get("tj-agents")
        if (
            type(selection.get("schema_version")) is not int
            or selection.get("schema_version") != 1
            or not isinstance(selection.get("plugins"), list)
            or any(not isinstance(plugin, str) for plugin in selection["plugins"])
            or "personal@tj-agents" not in selection["plugins"]
            or not isinstance(market, dict)
            or market.get("repository") != "tj-agents/marketplace"
        ):
            raise ItemError(
                "explicit Personal adoption is required on the default branch"
            )
        return branch

    def _pr(self, number: int) -> Document:
        pr = _object(self.api.request("GET", f"{self.prefix}/pulls/{number}"), "PR")
        if (
            pr.get("number") != number
            or pr.get("base", {}).get("repo", {}).get("full_name", "").casefold()
            != self.repository.casefold()
        ):
            raise ItemError("PR does not belong to the selected repository")
        return pr

    def _issue(self, number: int) -> Document:
        issue = _object(
            self.api.request("GET", f"{self.prefix}/issues/{number}"), "issue"
        )
        if (
            issue.get("number") != number
            or "pull_request" in issue
            or issue.get("html_url", "").casefold()
            != f"https://github.com/{self.repository}/issues/{number}".casefold()
        ):
            raise ItemError("unexpected issue identity")
        _issue_body(issue)
        return issue

    def _collection(self, endpoint: str, field: str) -> list[Document]:
        result: list[Document] = []
        page = 1
        separator = "&" if "?" in endpoint else "?"
        while True:
            response = _object(
                self.api.request(
                    "GET", f"{endpoint}{separator}per_page=100&page={page}"
                ),
                "collection",
            )
            values = response.get(field)
            if not isinstance(values, list):
                raise ItemError(f"missing collection: {field}")
            result.extend(_object(value, field) for value in values)
            if len(values) < 100:
                return result
            page += 1

    def validate_pr(self, number: int) -> tuple[Contribution, ...]:
        self.adopted()
        pr = self._pr(number)
        entries = Contribution.from_body(pr.get("body") or "")
        commits = self.api.request(
            "GET", f"{self.prefix}/pulls/{number}/commits?per_page=100", paginate=True
        )
        if not isinstance(commits, list) or any(
            CLOSING.search(commit.get("commit", {}).get("message", ""))
            for commit in commits
        ):
            raise ItemError("PR commits contain closing keywords or invalid metadata")
        owner, name = self.repository.split("/")
        query = (
            "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,"
            "name:$name){pullRequest(number:$number){closingIssuesReferences(first:100)"
            "{nodes{number}}}}}"
        )
        links = _object(
            self.api.request(
                "POST",
                "graphql",
                {
                    "query": query,
                    "variables": {
                        "owner": owner,
                        "name": name,
                        "number": number,
                    },
                },
            ),
            "PR links",
        )
        try:
            closing = links["data"]["repository"]["pullRequest"][
                "closingIssuesReferences"
            ]["nodes"]
        except (KeyError, TypeError) as error:
            raise ItemError("cannot verify native closing issue links") from error
        if not isinstance(closing, list):
            raise ItemError("cannot verify native closing issue links")
        if closing:
            raise ItemError(
                "native closing issue links bypass verification-pending state"
            )
        for entry in entries:
            self._issue(entry.issue)
        return entries

    def _comments(self, issue: int) -> list[Document]:
        values = self.api.request(
            "GET", f"{self.prefix}/issues/{issue}/comments?per_page=100", paginate=True
        )
        if not isinstance(values, list):
            raise ItemError("invalid issue comments")
        return [_object(value, "comment") for value in values]

    def _receipt(self, delivery: Delivery) -> None:
        document = delivery.document()
        body = (
            f"PR https://github.com/{self.repository}/pull/{delivery.pull_request} "
            f"merged at `{delivery.commit}`. **Verification pending**; "
            "the issue remains open.\n\n"
            f"<!-- {DELIVERY_MARKER} {json_text(document)} -->"
        )
        key = f"delivery-{delivery.pull_request}-{delivery.issue}-{delivery.commit}"
        # Existing tracker reconciles durable request markers before any POST.
        self.tracker.comment(delivery.issue, body, key, "delivery")  # type: ignore[no-untyped-call]
        matches = []
        for comment in self._comments(delivery.issue):
            match = RECEIPT.search(comment.get("body", ""))
            if match:
                try:
                    previous = json.loads(match.group(1))
                except ValueError as error:
                    raise ItemError("invalid delivery receipt") from error
                if (
                    previous.get("pull_request") == delivery.pull_request
                    and previous.get("commit") == delivery.commit
                ):
                    if not _trusted(comment) or previous != document:
                        raise ItemError(
                            "delivery receipt conflicts with trusted current facts"
                        )
                    matches.append(comment)
        if len(matches) != 1:
            raise ItemError("delivery receipt missing or ambiguous after write")

    def _delivered(self, pr: Document, branch: str) -> str | None:
        if not pr.get("merged") or pr.get("base", {}).get("ref") != branch:
            return None
        commit = _sha(pr.get("merge_commit_sha"))
        comparison = _object(
            self.api.request(
                "GET", f"{self.prefix}/compare/{commit}...{quote(branch, safe='')}"
            ),
            "default branch containment",
        )
        if comparison.get("status") not in ("ahead", "identical"):
            raise ItemError("merge commit is not present on the current default branch")
        return commit

    def _checks(
        self, commit: str, gate: AcceptanceGate, branch: str
    ) -> list[str] | None:
        if not gate.checks:
            return []
        runs = self._collection(
            f"{self.prefix}/actions/runs?head_sha={commit}&event=push", "workflow_runs"
        )
        evidence = []
        for expected in gate.checks:
            candidates = [
                run
                for run in runs
                if run.get("head_sha") == commit
                and run.get("head_branch") == branch
                and run.get("event") == "push"
                and run.get("path") == expected.workflow
                and run.get("head_repository", {}).get("full_name", "").casefold()
                == self.repository.casefold()
            ]
            if not candidates:
                return None
            latest = max(
                candidates,
                key=lambda run: (
                    _number(run.get("id"), "workflow run"),
                    run.get("run_attempt", 1),
                ),
            )
            if (
                latest.get("status") != "completed"
                or latest.get("conclusion") != "success"
            ):
                return None
            run_id = _number(latest.get("id"), "workflow run")
            attempt = _number(latest.get("run_attempt"), "run attempt")
            jobs = self._collection(
                f"{self.prefix}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs"
            )
            matches = [job for job in jobs if job.get("name") == expected.job]
            if len(matches) != 1 or matches[0].get("conclusion") != "success":
                return None
            evidence.append(
                f"https://github.com/{self.repository}/actions/runs/{run_id}/attempts/{attempt}"
            )
        return sorted(set(evidence))

    def _accepted(
        self, delivery: Delivery, evidence: list[str], approval: str | None
    ) -> None:
        document = {**delivery.document(), "evidence": evidence, "approval": approval}
        body = (
            "Acceptance satisfied for the delivered revision.\n\n"
            + "\n".join(evidence)
            + (f"\n\nApproval: {approval}" if approval else "")
            + f"\n\n<!-- {ACCEPTED_MARKER} {json_text(document)} -->"
        )
        key = f"accepted-{delivery.pull_request}-{delivery.issue}-{delivery.commit}"
        self.tracker.comment(delivery.issue, body, key, "acceptance")  # type: ignore[no-untyped-call]
        found = [
            comment
            for comment in self._comments(delivery.issue)
            if ACCEPTANCE.search(comment.get("body", ""))
            and key in comment.get("body", "")
            and _trusted(comment)
        ]
        if len(found) != 1:
            raise ItemError("acceptance receipt missing or ambiguous")
        current = self._issue(delivery.issue)
        if digest(current["body"].replace("\r\n", "\n")) != delivery.body_hash:
            raise ItemError("issue criteria changed during acceptance; closure refused")
        self.api.request(
            "PATCH",
            f"{self.prefix}/issues/{delivery.issue}",
            {
                "state": "closed",
                "state_reason": "completed",
            },
        )
        closed = self._issue(delivery.issue)
        if closed.get("state") != "closed" or closed.get("state_reason") != "completed":
            raise ItemError("issue closure did not persist")

    def reconcile(self, number: int, approval: Approval | None = None) -> Document:
        branch = self.adopted()
        pr = self._pr(number)
        commit = self._delivered(pr, branch)
        if commit is None:
            return {"pull_request": number, "state": "not-delivered"}
        entries = Contribution.from_body(pr.get("body") or "")
        results = []
        for entry in entries:
            issue = self._issue(entry.issue)
            if issue.get("state") == "closed":
                verified = []
                for comment in self._comments(entry.issue):
                    match = ACCEPTANCE.search(comment.get("body", ""))
                    if match and _trusted(comment):
                        receipt = _object(json.loads(match[1]), "acceptance receipt")
                        if (
                            receipt.get("pull_request") == number
                            and receipt.get("issue") == entry.issue
                            and receipt.get("commit") == commit
                            and receipt.get("body_hash")
                            == digest(issue["body"].replace("\r\n", "\n"))
                        ):
                            verified.append(receipt)
                if len(verified) != 1 or issue.get("state_reason") != "completed":
                    raise ItemError("issue closed without matching acceptance evidence")
                results.append({"issue": entry.issue, "state": "already-closed"})
                continue
            body, gate = _issue_body(issue)
            delivery = Delivery(
                number, entry.issue, commit, digest(body), entry.completion, gate
            )
            self._receipt(delivery)
            checks = self._checks(commit, gate, branch)
            approval_evidence = (
                approval.evidence
                if approval
                and approval.issue == entry.issue
                and approval.commit == commit
                else None
            )
            if (
                entry.completion is Completion.FULL
                and checks is not None
                and (not gate.manual or approval_evidence)
            ):
                # A rerun may have changed the checks since the first lookup.
                if self._checks(commit, gate, branch) != checks:
                    raise ItemError("acceptance changed during reconciliation")
                self._accepted(delivery, checks, approval_evidence)
                results.append({"issue": entry.issue, "state": "accepted"})
            else:
                results.append({"issue": entry.issue, "state": "verification-pending"})
        return {"pull_request": number, "items": results}

    def normalize_issue(self, number: int) -> Document:
        self.adopted()
        issue = _object(
            self.api.request("GET", f"{self.prefix}/issues/{number}"), "issue"
        )
        if issue.get("number") != number or "pull_request" in issue:
            raise ItemError("target is not the expected issue")
        try:
            info, _ = metadata((issue.get("body") or "").replace("\r\n", "\n"))
        except ItemError as metadata_error:
            sections = re.split(
                r"^### ([^\n]+)\r?\n", issue.get("body") or "", flags=re.MULTILINE
            )
            if sections[0].strip():
                raise ItemError(
                    "unmanaged issue has text outside its form fields"
                ) from metadata_error
            values = {
                sections[index].strip(): sections[index + 1].strip()
                for index in range(1, len(sections), 2)
            }
            kind = values.get("Kind")
            if kind not in KINDS:
                raise ItemError(
                    "unmanaged issue needs a Personal form with an explicit Kind"
                ) from metadata_error
            spec = schema_for(kind)
            headings = [sections[index].strip() for index in range(1, len(sections), 2)]
            allowed = {
                rule.get("title", name.replace("_", " ").capitalize())
                for name, rule in spec["properties"].items()
            }
            if len(headings) != len(set(headings)) or set(headings) - allowed:
                raise ItemError(
                    "issue form has duplicate or unknown fields"
                ) from metadata_error
            item: Document = {"kind": kind, "title": issue["title"]}
            for name, rule in spec["properties"].items():
                heading = rule.get("title", name.replace("_", " ").capitalize())
                value = values.get(heading)
                if value and value != "_No response_" and name not in ("kind", "title"):
                    item[name] = value
            if (
                values.get("Acceptance gate")
                and values["Acceptance gate"] != "_No response_"
            ):
                try:
                    item["acceptance_gate"] = json.loads(values["Acceptance gate"])
                except ValueError as error:
                    raise ItemError("Acceptance gate must be JSON") from error
            validate(item)
            self.api.request(
                "PATCH",
                f"{self.prefix}/issues/{number}",
                {
                    "body": body_for(item, f"issue-form-{number:08d}"),
                },
            )
            issue = self._issue(number)
            info, _ = metadata(issue["body"])
        else:
            self._issue(number)
        placement = self.tracker.place(issue, info["kind"])  # type: ignore[no-untyped-call]
        if "error" in placement:
            raise ItemError(placement["error"])
        return {"issue": number, "boards": placement}

    def read_approval(self, comment_id: int) -> tuple[int, Approval]:
        self.adopted()
        comment = _object(
            self.api.request("GET", f"{self.prefix}/issues/comments/{comment_id}"),
            "human acceptance comment",
        )
        if comment.get("id") != comment_id:
            raise ItemError("unexpected approval comment identity")
        principal = _object(comment.get("user"), "acceptance author")
        body = comment.get("body", "").replace("\r\n", "\n")
        decision = re.fullmatch(
            r"/personal-accept ([1-9][0-9]*) ([a-f0-9]{40})\n(\S[\s\S]*)", body
        )
        issue_url = comment.get("issue_url", "")
        expected = f"https://api.github.com/repos/{self.repository}/issues/"
        if (
            principal.get("type") != "User"
            or not decision
            or not issue_url.startswith(expected)
        ):
            raise ItemError(
                "human acceptance needs a maintainer's issue comment naming "
                "PR, exact commit and evidence"
            )
        raw_issue = issue_url[len(expected) :]
        if not raw_issue.isascii() or not raw_issue.isdecimal():
            raise ItemError("acceptance comment does not identify an issue")
        actor = principal["login"]
        permission = _object(
            self.api.request(
                "GET", f"{self.prefix}/collaborators/{quote(actor, safe='')}/permission"
            ),
            "acceptance permission",
        )
        if permission.get("permission") not in ("admin", "maintain"):
            raise ItemError("human acceptance requires a repository maintainer")
        return int(decision[1]), Approval(
            _number(int(raw_issue), "issue"),
            decision[2],
            f"{actor}: {decision[3]}\nhttps://github.com/{self.repository}/issues/{raw_issue}#issuecomment-{comment_id}",
        )

    def pending(self) -> list[Document]:
        self.adopted()
        prs = self.api.request(
            "GET", f"{self.prefix}/pulls?state=closed&per_page=100", paginate=True
        )
        results = []
        errors = []
        for pr in prs:
            if pr.get("merged_at") and PR_FENCE in (pr.get("body") or ""):
                try:
                    result = self.reconcile(_number(pr.get("number"), "PR"))
                except ItemError as error:
                    errors.append(f"PR {pr.get('number')}: {error}")
                else:
                    results.append(result)
        if errors:
            raise ItemError("reconciliation incomplete: " + "; ".join(errors))
        return results


def event(lifecycle: Lifecycle, name: str, payload: Document) -> object:
    repository = payload.get("repository", {}).get("full_name", "")
    if repository.casefold() != lifecycle.repository.casefold():
        raise ItemError("event repository does not match the selected repository")
    if name in ("pull_request", "pull_request_target"):
        number = _number(payload.get("number"), "PR")
        if payload.get("action") == "closed":
            return lifecycle.reconcile(number)
        entries = lifecycle.validate_pr(number)
        return {"validated": [entry.issue for entry in entries]}
    if name == "issues":
        return lifecycle.normalize_issue(
            _number(payload.get("issue", {}).get("number"), "issue")
        )
    if name == "issue_comment":
        body = payload.get("comment", {}).get("body", "")
        if not body.startswith("/personal-accept "):
            return {"state": "not-acceptance"}
        number, approval = lifecycle.read_approval(
            _number(payload.get("comment", {}).get("id"), "comment")
        )
        return lifecycle.reconcile(number, approval)
    if name == "workflow_run":
        incoming = _object(payload.get("workflow_run"), "workflow run event")
        run = _object(
            lifecycle.api.request(
                "GET",
                f"{lifecycle.prefix}/actions/runs/{_number(incoming.get('id'), 'run')}",
            ),
            "workflow run",
        )
        if run.get("event") != "push" or run.get("status") != "completed":
            return {"state": "not-acceptance"}
        commit = _sha(run.get("head_sha"))
        prs = lifecycle.api.request(
            "GET",
            f"{lifecycle.prefix}/commits/{commit}/pulls?per_page=100",
            paginate=True,
        )
        return [
            lifecycle.reconcile(_number(pr.get("number"), "PR"))
            for pr in prs
            if pr.get("merge_commit_sha") == commit
        ]
    if name == "schedule":
        return lifecycle.pending()
    if name == "workflow_dispatch":
        inputs = _object(payload.get("inputs"), "manual inputs")
        if inputs.get("operation") == "reconcile":
            return lifecycle.pending()
        if inputs.get("operation") == "accept":
            raw = inputs.get("acceptance-comment", "")
            if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal():
                raise ItemError("manual acceptance needs a positive comment ID")
            number, approval = lifecycle.read_approval(_number(int(raw), "comment"))
            return lifecycle.reconcile(number, approval)
        raise ItemError("unknown manual operation")
    raise ItemError("unsupported Personal lifecycle event")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--event-path", type=Path, required=True)
    args = parser.parse_args()
    try:
        if not os.environ.get("GH_TOKEN"):
            raise ItemError("workflow must supply its scoped GH_TOKEN")
        api = cast(Forge, GitHub())  # type: ignore[no-untyped-call]
        board_token = os.environ.get("PERSONAL_PROJECTS_TOKEN")
        board_api = api
        if board_token:
            board_api = cast(Forge, GitHub(token=board_token))  # type: ignore[no-untyped-call]
        payload = _object(
            json.loads(args.event_path.read_text(encoding="utf-8")), "event"
        )
        result = event(
            Lifecycle(args.repository, api, board_api),
            args.event_name,
            payload,
        )
    except (ItemError, OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
