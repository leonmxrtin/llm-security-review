"""Validated findings, scoring, and report rendering."""

import html
import re
from dataclasses import asdict, dataclass
from typing import ClassVar

from chat import object_schema
from github import COMMENT_MARKER, Changes, PullRequest

WEIGHTS = {"low": 0.25, "medium": 0.5, "high": 0.8, "critical": 1.0}


def text_schema(max_length: int, min_length: int = 1) -> dict:
    # No pattern: some model hosts match it against the whole string, which garbles the text.
    return {"type": "string", "minLength": min_length, "maxLength": max_length}


@dataclass(frozen=True)
class Finding:
    SCHEMA: ClassVar[dict] = object_schema(
        title=text_schema(200),
        path=text_schema(4096),
        line={"type": "integer", "minimum": 1},
        severity={"type": "string", "enum": list(WEIGHTS)},
        confidence={"type": "number", "minimum": 0, "maximum": 1},
        description=text_schema(1000),
        evidence=text_schema(500),
        remediation=text_schema(500),
    )

    title: str
    path: str
    line: int
    severity: str
    confidence: float
    description: str
    evidence: str
    remediation: str

    @property
    def risk(self) -> float:
        return round(WEIGHTS[self.severity] * self.confidence, 12)


@dataclass(frozen=True)
class Review:
    SCHEMA: ClassVar[dict] = object_schema(
        complete={"type": "boolean"},
        summary=text_schema(2000, min_length=20),
        findings={"type": "array", "maxItems": 20, "items": Finding.SCHEMA},
    )

    complete: bool
    summary: str
    findings: list[Finding]

    @classmethod
    def from_dict(cls, data: dict) -> "Review":
        """Build a review from data that matches the schema."""
        findings = [Finding(**finding) for finding in data["findings"]]
        return cls(data["complete"], data["summary"], findings)


def escape_markdown(text: str) -> str:
    escaped = re.sub(r"([\\`*_{}\[\]()#!|>])", r"\\\1", html.escape(text, quote=False))
    return escaped.replace("@", "@\u200b")


def failure_comment(pr: PullRequest, message: str) -> str:
    """Render the comment that replaces any earlier verdict when a review fails."""
    return f"""{COMMENT_MARKER}
## Security review: Incomplete

{escape_markdown(message)}

Commit `{pr.head_sha}` has no verdict. See the [workflow run]({pr.run_url}).
"""


@dataclass(frozen=True)
class Report:
    """The verdict on a completed review, rendered for people and machines."""

    pr: PullRequest
    changes: Changes
    review: Review
    model: str
    threshold: float

    @property
    def score(self) -> float:
        return max((finding.risk for finding in self.review.findings), default=0.0)

    @property
    def blocked(self) -> bool:
        return self.score > self.threshold

    def to_dict(self) -> dict:
        return {
            "status": "completed",
            "model": self.model,
            "summary": self.review.summary,
            "findings": [dict(asdict(f), risk_score=f.risk) for f in self.review.findings],
            "risk_score": self.score,
            "risk_threshold": self.threshold,
            "blocked": self.blocked,
            "deleted_paths": list(self.changes.deleted_lines),
        }

    def to_markdown(self) -> str:
        title = "Blocked" if self.blocked else "Passed"
        header = f"""{COMMENT_MARKER}
## Security review: {title}

Risk **{self.score:g} / 1** · threshold **{self.threshold:g}** (blocks when risk > threshold)

Reviewed commit `{self.pr.head_sha}`.

{escape_markdown(self.review.summary)}"""
        findings = sorted(self.review.findings, key=lambda item: item.risk, reverse=True)
        return "\n\n".join([header, *map(self._finding_section, findings)]) + "\n"

    def _finding_section(self, finding: Finding) -> str:
        deleted = finding.path in self.changes.deleted_lines
        url = self.pr.file_url(finding.path, finding.line, deleted=deleted)
        return f"""### {escape_markdown(finding.title)}

**{finding.severity}** · confidence {finding.confidence:g} · risk {finding.risk:g}

[{escape_markdown(finding.path)}:{finding.line}]({url})

{escape_markdown(finding.description)}

Evidence: {escape_markdown(finding.evidence)}

Suggested fix: {escape_markdown(finding.remediation)}"""
