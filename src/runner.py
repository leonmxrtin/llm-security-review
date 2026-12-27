"""Action inputs, and files and log commands shared with the GitHub Actions runner."""

import json
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from errors import ReviewError


@dataclass(frozen=True)
class Settings:
    """The validated action inputs."""

    model: str
    api_key: str = field(repr=False)
    base_url: str
    threshold: float

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Settings":
        key = env.get("REVIEW_API_KEY", "")
        model = env.get("REVIEW_MODEL", "").strip()
        if not key:
            raise ReviewError("api-key is required")
        if not model:
            raise ReviewError("model is required")

        base_url = env.get("REVIEW_API_BASE_URL", "").strip()
        try:
            parsed = urlsplit(base_url)
            if parsed.scheme != "https" or not parsed.hostname:
                raise ValueError
            _ = parsed.port  # Accessing port validates its syntax and range.
        except ValueError:
            raise ReviewError("api-base-url must be an HTTPS URL") from None

        try:
            threshold = float(env.get("REVIEW_RISK_THRESHOLD", ""))
            if not 0 <= threshold <= 1:
                raise ValueError
        except ValueError:
            raise ReviewError("risk-threshold must be a finite number from 0 to 1") from None
        return cls(model, key, base_url.rstrip("/"), threshold)


class Runner:
    """The event, outputs, summary, report file, and log of the current workflow step."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self._env = env
        self._report_path: Path | None = None

    def load_event(self) -> dict:
        if self._env.get("GITHUB_EVENT_NAME") != "pull_request":
            raise ReviewError("Use the pull_request event")
        return json.loads(Path(self._env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))

    def create_report(self, data: dict) -> None:
        """Write the first report and publish its path as the results-file output."""
        directory = tempfile.mkdtemp(
            prefix="security-review-", dir=self._env.get("RUNNER_TEMP") or None
        )
        self._report_path = Path(directory).resolve() / "results.json"
        self.update_report(data)
        self.set_outputs({"results-file": self._report_path})

    def update_report(self, data: dict) -> None:
        """Atomically replace the report. Does nothing if it could not be created."""
        if self._report_path is None:
            return
        temporary = self._report_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self._report_path)

    def set_outputs(self, values: dict) -> None:
        self._append("GITHUB_OUTPUT", "".join(f"{key}={value}\n" for key, value in values.items()))

    def append_summary(self, markdown: str) -> None:
        self._append("GITHUB_STEP_SUMMARY", markdown)

    def log(self, message: str) -> None:
        print(message, file=sys.stderr)

    def log_error(self, message: str) -> None:
        """Log a message as an error annotation on the workflow run."""
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        self.log(f"::error::{escaped}")

    def _append(self, variable: str, text: str) -> None:
        if path := self._env.get(variable):
            with open(path, "a", encoding="utf-8") as file:
                file.write(text)
