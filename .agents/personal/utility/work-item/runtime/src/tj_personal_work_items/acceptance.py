"""Explicit acceptance requirements shared by issue rendering and CI."""

import re
from dataclasses import dataclass
from typing import Any, Final

FENCE: Final = "personal-acceptance"


@dataclass(frozen=True, slots=True)
class AcceptanceCheck:
    workflow: str
    job: str

    def __post_init__(self) -> None:
        if not re.fullmatch(
            r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", self.workflow
        ):
            raise ValueError(
                "acceptance workflow must be a .github/workflows YAML path"
            )
        if not self.job.strip() or "\n" in self.job or len(self.job) > 200:
            raise ValueError("acceptance job must be a nonempty single-line job name")


@dataclass(frozen=True, slots=True)
class AcceptanceGate:
    checks: tuple[AcceptanceCheck, ...] = ()
    manual: bool = True

    def __post_init__(self) -> None:
        if type(self.manual) is not bool or not (self.checks or self.manual):
            raise ValueError(
                "acceptance requires checks or an explicit manual decision"
            )
        if len(set(self.checks)) != len(self.checks):
            raise ValueError("acceptance checks must be distinct")

    @classmethod
    def parse(cls, value: object) -> "AcceptanceGate":
        if not isinstance(value, dict) or set(value) != {"checks", "manual"}:
            raise ValueError("acceptance gate requires exactly checks and manual")
        if not isinstance(value["checks"], list):
            raise ValueError("acceptance checks must be an array")
        checks = []
        for check in value["checks"]:
            if (
                not isinstance(check, dict)
                or set(check) != {"workflow", "job"}
                or not all(isinstance(v, str) for v in check.values())
            ):
                raise ValueError("each acceptance check requires workflow and job")
            checks.append(AcceptanceCheck(check["workflow"], check["job"]))
        return cls(tuple(checks), value["manual"])

    def document(self) -> dict[str, Any]:
        return {
            "checks": [
                {"workflow": check.workflow, "job": check.job} for check in self.checks
            ],
            "manual": self.manual,
        }
