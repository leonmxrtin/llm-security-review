"""Function tools and a client for the Chat Completions API."""

import inspect
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from errors import ReviewError

MAX_OUTPUT_TOKENS = 16_384

# Long replies can take minutes. The review deadline limits the total time.
SOCKET_TIMEOUT = 300

# Python types for the supported subset of JSON Schema.
TYPES: dict[str, Any] = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
}


def object_schema(**properties: dict) -> dict:
    """Describe an object whose properties are all required, with no others allowed."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def validate(value: Any, schema: dict, name: str = "arguments") -> None:
    """Raise ValueError, naming the invalid part, unless the decoded JSON matches the schema.

    Messages never repeat the value, so they are safe to log.
    """
    kind = schema["type"]
    # bool is a subclass of int, but JSON booleans are not numbers.
    if not isinstance(value, TYPES[kind]) or isinstance(value, bool) != (kind == "boolean"):
        raise ValueError(f"{name} must be of type {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{name} must be one of: {', '.join(schema['enum'])}")

    if kind == "object":
        properties = schema["properties"]
        if value.keys() != properties.keys():
            raise ValueError(f"{name} must have exactly these properties: {', '.join(properties)}")
        for key, item in value.items():
            validate(item, properties[key], f"{name}.{key}")
    elif kind == "array":
        _check_range(len(value), schema.get("minItems"), schema.get("maxItems"), f"{name} length")
        for index, item in enumerate(value):
            validate(item, schema["items"], f"{name}[{index}]")
    elif kind == "string":
        _check_range(len(value), schema.get("minLength"), schema.get("maxLength"), f"{name} length")
        if schema.get("minLength") and not value.strip():
            raise ValueError(f"{name} must not be blank")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            # JSON escapes can produce surrogates that cannot be written out.
            raise ValueError(f"{name} contains invalid characters") from None
    elif kind in ("integer", "number"):
        _check_range(value, schema.get("minimum"), schema.get("maximum"), name)


def _check_range(value: float, low: float | None, high: float | None, name: str) -> None:
    # Phrased so that NaN, which compares false with everything, is rejected.
    if low is not None and not value >= low:
        raise ValueError(f"{name} must be at least {low}")
    if high is not None and not value <= high:
        raise ValueError(f"{name} must be at most {high}")


@dataclass(frozen=True)
class Tool:
    """A function the model can call, named and described by the function itself."""

    function: Callable[..., Any]
    parameters: dict

    @property
    def name(self) -> str:
        return self.function.__name__

    @property
    def definition(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": inspect.getdoc(self.function),
                "parameters": self.parameters,
            },
        }

    def call(self, arguments: Any) -> Any:
        """Call the function, or raise ValueError if the arguments do not match the schema."""
        validate(arguments, self.parameters)
        return self.function(**arguments)


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Any


@dataclass(frozen=True)
class Reply:
    """A model reply, with the original message to send back in the next request."""

    message: dict
    finish_reason: str | None
    tool_calls: list[ToolCall]

    @classmethod
    def from_choice(cls, choice: dict) -> "Reply":
        message = choice["message"]
        calls = []
        for call in message.get("tool_calls") or []:
            function = call["function"]
            try:
                arguments = json.loads(function["arguments"])
            except ValueError:
                # Providers can reject a conversation that contains malformed arguments.
                function["arguments"] = "{}"
                arguments = None
            calls.append(ToolCall(call["id"], function["name"], arguments))
        return cls(message, choice.get("finish_reason"), calls)


class _RejectRedirects(HTTPRedirectHandler):
    """Fail on redirects, because urllib would send the API key to the new location."""

    def redirect_request(self, *_args: Any) -> None:
        return None


class ChatClient:
    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        self._url = f"{base_url}/chat/completions"
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            # Some providers block urllib's default user agent.
            "User-Agent": "security-review-action",
        }
        self._model = model
        self._opener = build_opener(_RejectRedirects)

    def complete(self, messages: list[dict], tools: Iterable[Tool]) -> Reply:
        """Request the next reply, which must call at least one of the tools."""
        body = {
            "model": self._model,
            "messages": messages,
            "tools": [tool.definition for tool in tools],
            "tool_choice": "required",
            "max_completion_tokens": MAX_OUTPUT_TOKENS,
        }
        request = Request(self._url, json.dumps(body).encode(), self._headers, method="POST")
        try:
            with self._opener.open(request, timeout=SOCKET_TIMEOUT) as response:
                return Reply.from_choice(json.load(response)["choices"][0])
        except HTTPError as error:
            error.close()
            raise ReviewError(f"API returned HTTP {error.code}") from None
        except (OSError, HTTPException):
            raise ReviewError("Model API request failed") from None
        except (ValueError, LookupError, TypeError, AttributeError):
            raise ReviewError("Model API returned an invalid response") from None
