"""Read-only file tools pinned to the reviewed commit."""

import base64
import fnmatch
from functools import cached_property

from chat import Tool, object_schema
from errors import ReviewError
from github import GitHubClient

MAX_FILE_BYTES = 256 * 1024

PATH = {"type": "string"}

LINE = {"type": "integer", "minimum": 1}


class Source:
    """The repository files at one commit, fetched on demand and cached."""

    def __init__(self, client: GitHubClient, repository: str, sha: str) -> None:
        self._client = client
        self._repository = repository
        self._sha = sha
        self._lines: dict[str, list[str]] = {}

    def tools(self) -> list[Tool]:
        """Return the read-only tools offered to the model."""
        query = {"type": "string", "minLength": 1}
        paths = {"type": "array", "minItems": 1, "maxItems": 10, "items": PATH}
        return [
            Tool(self.list_files, object_schema(pattern={"type": "string"})),
            Tool(self.read_file, object_schema(path=PATH, start_line=LINE, end_line=LINE)),
            Tool(self.search_code, object_schema(query=query, paths=paths)),
        ]

    @cached_property
    def files(self) -> dict[str, dict]:
        tree = self._client.get(f"{self._repository}/git/trees/{self._sha}?recursive=1")
        if tree["truncated"]:
            raise ReviewError("Repository tree is truncated")
        return {
            entry["path"]: entry for entry in tree["tree"] if entry["mode"] in ("100644", "100755")
        }

    def lines(self, path: str) -> list[str]:
        if path in self._lines:
            return self._lines[path]
        entry = self.files.get(path)
        if entry is None:
            raise ValueError("Path is not a regular file at the reviewed commit")
        if entry["size"] > MAX_FILE_BYTES:
            raise ValueError("File exceeds the 256 KiB reading limit")
        blob = self._client.get(f"{self._repository}/git/blobs/{entry['sha']}")
        if blob["encoding"] != "base64":
            raise ReviewError("GitHub returned an unsupported blob encoding")
        try:
            data = base64.b64decode("".join(blob["content"].split()), validate=True)
            text = data.decode("utf-8")
        except ValueError:
            raise ValueError("File is binary or not UTF-8") from None
        if len(data) != entry["size"]:
            raise ReviewError("GitHub returned an incomplete blob")
        if "\0" in text:
            raise ValueError("File contains binary data")
        # Git line numbers count LF, including when file contents contain other separators.
        lines = text.removesuffix("\n").split("\n") if text else []
        self._lines[path] = [line.removesuffix("\r") for line in lines]
        return self._lines[path]

    def list_files(self, pattern: str) -> dict:
        """List up to 200 regular-file paths matching a wildcard pattern (* matches /)."""
        paths = sorted(fnmatch.filter(self.files, pattern))
        return {
            "paths": paths[:200],
            "total": len(paths),
            "truncated": len(paths) > 200,
        }

    def read_file(self, path: str, start_line: int, end_line: int) -> dict:
        """Read an inclusive range of numbered lines from a UTF-8 file at the PR head."""
        if end_line < start_line:
            raise ValueError("Line numbers must be in order")
        lines = self.lines(path)
        if start_line > max(1, len(lines)):
            raise ValueError("start_line is beyond the end of the file")
        selected = enumerate(lines[start_line - 1 : end_line], start_line)
        return {
            "lines": [f"{number}: {text}" for number, text in selected],
            "total_lines": len(lines),
        }

    def search_code(self, query: str, paths: list[str]) -> dict:
        """Search for literal text in up to ten named files, returning up to 50 matches."""
        matches: list[dict] = []
        for path in paths:
            for number, line in enumerate(self.lines(path), 1):
                if query in line:
                    if len(matches) == 50:
                        return {"matches": matches, "truncated": True}
                    matches.append({"path": path, "line": number, "text": line})
        return {"matches": matches, "truncated": False}
