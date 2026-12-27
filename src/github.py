"""GitHub API requests and pull request state."""

import json
import subprocess
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from errors import ReviewError

STATUS_CONTEXT = "Open-weight security review"

COMMENT_MARKER = "<!-- open-weight-security-review -->"

MAX_DIFF_CHARS = 100_000


class GitHubClient:
    """GitHub REST API access through the gh CLI."""

    def get(self, path: str) -> dict:
        return self._json(path)

    def get_pages(self, path: str) -> list[dict]:
        """Return the items of every page of a list endpoint."""
        return [item for page in self._json(path, "--paginate", "--slurp") for item in page]

    def get_diff(self, path: str) -> str:
        return self._run(path, media_type="application/vnd.github.diff")

    def send(self, method: str, path: str, data: dict) -> None:
        # The body goes through stdin to keep it out of the process list.
        self._json(path, "--input", "-", method=method, body=json.dumps(data))

    def _json(self, path: str, *options: str, method: str = "GET", body: str | None = None) -> Any:
        response = self._run(path, *options, method=method, body=body)
        try:
            return json.loads(response)
        except ValueError:
            raise ReviewError("GitHub API request failed") from None

    def _run(
        self,
        path: str,
        *options: str,
        method: str = "GET",
        body: str | None = None,
        media_type: str = "application/vnd.github+json",
    ) -> str:
        args = [
            "gh",
            "api",
            f"repos/{path}",
            "--hostname",
            "github.com",
            "--method",
            method,
            "--header",
            f"Accept: {media_type}",
            *options,
        ]
        try:
            return subprocess.run(
                args,
                input=body,
                capture_output=True,
                encoding="utf-8",
                check=True,
                timeout=90,
            ).stdout
        except FileNotFoundError:
            raise ReviewError("GitHub CLI (gh) is required") from None
        except subprocess.TimeoutExpired:
            raise ReviewError("GitHub API request timed out") from None
        except (OSError, subprocess.CalledProcessError, ValueError):
            raise ReviewError("GitHub API request failed") from None


@dataclass(frozen=True)
class Changes:
    diff: str
    paths: set[str]
    deleted_lines: dict[str, int]


@dataclass(frozen=True)
class PullRequest:
    client: GitHubClient = field(repr=False)
    repository: str
    number: int
    run_id: str
    head_repository: str
    head_sha: str
    base_sha: str
    state: str
    file_count: int

    @classmethod
    def fetch(
        cls, client: GitHubClient, repository: str, number: int, run_id: str
    ) -> "PullRequest":
        data = client.get(f"{repository}/pulls/{number}")
        head = data["head"]
        if not head.get("repo"):
            raise ReviewError("The PR source repository is unavailable")
        return cls(
            client,
            repository,
            number,
            run_id,
            head["repo"]["full_name"],
            head["sha"],
            data["base"]["sha"],
            data["state"],
            data["changed_files"],
        )

    @property
    def path(self) -> str:
        return f"{self.repository}/pulls/{self.number}"

    @property
    def run_url(self) -> str:
        return f"https://github.com/{self.repository}/actions/runs/{self.run_id}"

    def matches(self, snapshot: dict) -> bool:
        return self.head_sha == snapshot["head"]["sha"] and self.base_sha == snapshot["base"]["sha"]

    def skip_reason(self, event_pr: dict) -> str | None:
        if self.head_repository.casefold() != self.repository.casefold():
            return "Fork PRs are not reviewed"
        if not self.matches(event_pr):
            return "This PR event has been superseded"
        if self.state != "open":
            raise ReviewError("The PR is no longer open")
        return None

    def ensure_current(self) -> None:
        current = self.client.get(self.path)
        if current["state"] != "open" or not self.matches(current):
            raise ReviewError("PR changed during review; rerun before publishing results")

    def changes(self) -> Changes:
        if self.file_count > 3000:
            raise ReviewError("PR exceeds GitHub's 3000-file API limit")
        diff = self.client.get_diff(self.path)
        if len(diff) > MAX_DIFF_CHARS:
            raise ReviewError(f"PR diff exceeds {MAX_DIFF_CHARS:,} characters")
        files = self.client.get_pages(f"{self.path}/files")
        paths = {file["filename"] for file in files}
        if len(paths) != self.file_count or len(files) != self.file_count:
            raise ReviewError("GitHub returned an incomplete changed-file list")
        if bool(paths) != bool(diff.strip()):
            raise ReviewError("GitHub's diff and changed-file list disagree")
        deleted_lines = {f["filename"]: f["deletions"] for f in files if f["status"] == "removed"}
        self.ensure_current()
        return Changes(diff, paths, deleted_lines)

    def file_url(self, path: str, line: int, *, deleted: bool) -> str:
        if deleted:
            return f"https://github.com/{self.repository}/pull/{self.number}/files"
        return (
            f"https://github.com/{self.head_repository}/blob/{self.head_sha}/{quote(path)}#L{line}"
        )

    def status(self, state: str, description: str) -> None:
        self.client.send(
            "POST",
            f"{self.repository}/statuses/{self.head_sha}",
            {
                "state": state,
                "context": STATUS_CONTEXT,
                "description": description[:140],
                "target_url": self.run_url,
            },
        )

    def comment(self, body: str) -> None:
        if len(body) > 60_000:
            raise ReviewError("Review is too long for one PR comment")
        path = f"{self.repository}/issues/{self.number}/comments"
        for comment in self.client.get_pages(path):
            author = comment.get("user") or {}
            if author.get("login") == "github-actions[bot]" and comment["body"].startswith(
                COMMENT_MARKER
            ):
                self.client.send(
                    "PATCH",
                    f"{self.repository}/issues/comments/{comment['id']}",
                    {"body": body},
                )
                return
        self.client.send("POST", path, {"body": body})
