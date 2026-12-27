"""GitHub Action entry point."""

import logging
import os
import sys
import time
from collections.abc import Mapping
from contextlib import suppress

from agent import Reviewer
from chat import ChatClient
from errors import ReviewError
from github import GitHubClient, PullRequest
from report import Report, failure_comment
from runner import Runner, Settings
from source import Source

REVIEW_SECONDS = 600


def error_message(error: Exception, env: Mapping[str, str]) -> str:
    # Unexpected exceptions can contain credentials or raw model output.
    message = (
        str(error) if isinstance(error, ReviewError) else f"Review failed ({type(error).__name__})"
    )
    for key in ("REVIEW_API_KEY", "GH_TOKEN"):
        if secret := env.get(key):
            message = message.replace(secret, "[redacted]")
    return message


class ReviewAction:
    """One run of the action, from the workflow event to the published verdict."""

    def __init__(self, env: Mapping[str, str], client: GitHubClient) -> None:
        self._env = env
        self._client = client
        self._runner = Runner(env)
        self._deadline = time.monotonic() + REVIEW_SECONDS
        self._metadata: dict[str, object] = {"schema_version": 1}
        self._eligible_pr: PullRequest | None = None

    def run(self) -> int:
        """Run the action and return its exit code."""
        try:
            return self._run()
        except Exception as error:  # Sanitize all errors at the CLI boundary.
            self._report_failure(error)
            return 1

    def _run(self) -> int:
        self._runner.create_report(
            self._metadata | {"status": "error", "error": "Review did not finish"}
        )
        event = self._runner.load_event()
        pr = PullRequest.fetch(
            self._client,
            self._env["GITHUB_REPOSITORY"],
            int(event["number"]),
            self._env["GITHUB_RUN_ID"],
        )
        self._metadata |= {
            "pr_number": pr.number,
            "head_sha": pr.head_sha,
            "head_repository": pr.head_repository,
        }
        if reason := pr.skip_reason(event["pull_request"]):
            self._runner.update_report(self._metadata | {"status": "skipped", "reason": reason})
            return 0

        self._eligible_pr = pr
        report = self._review(pr, Settings.from_env(self._env))
        self._publish(report)
        return int(report.blocked)

    def _review(self, pr: PullRequest, settings: Settings) -> Report:
        pr.status("pending", "Reviewing PR security")
        changes = pr.changes()
        source = Source(self._client, pr.head_repository, pr.head_sha)
        client = ChatClient(settings.base_url, settings.api_key, settings.model)
        review = Reviewer(client, changes, source).review(self._deadline)
        return Report(pr, changes, review, settings.model, settings.threshold)

    def _publish(self, report: Report) -> None:
        pr = report.pr
        pr.ensure_current()
        body = report.to_markdown()
        pr.comment(body)
        self._runner.append_summary(body)
        # The PR may change while GitHub is updating a comment.
        pr.ensure_current()
        pr.status(
            "failure" if report.blocked else "success",
            f"Risk {report.score:g}; blocks above {report.threshold:g}",
        )
        self._runner.update_report(self._metadata | report.to_dict())
        self._runner.set_outputs(
            {"risk-score": report.score, "blocked": str(report.blocked).lower()}
        )
        if report.blocked:
            self._runner.log(f"Risk {report.score:g} exceeds threshold {report.threshold:g}")

    def _report_failure(self, error: Exception) -> None:
        message = error_message(error, self._env)
        self._runner.log_error(message)
        try:
            self._runner.update_report(self._metadata | {"status": "error", "error": message})
        except OSError:
            self._runner.log("Unable to write the JSON report")
        if self._eligible_pr:
            with suppress(ReviewError, KeyError, TypeError):
                self._eligible_pr.ensure_current()
                self._eligible_pr.status("error", "Security review incomplete; see workflow logs")
                self._eligible_pr.comment(failure_comment(self._eligible_pr, message))


def main() -> int:
    logging.basicConfig(format="%(message)s", level=logging.INFO)
    return ReviewAction(os.environ, GitHubClient()).run()


if __name__ == "__main__":
    sys.exit(main())
