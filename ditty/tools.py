"""Tools the song coach may call.

The model proposes a call; nothing runs until Pydantic has validated the
arguments. Models forbid unknown fields and bound every string and number, so a
confused (or manipulated) model can't smuggle in anything the CLI didn't define.

Deliberately NOT exposed: /quit (ending the session is the user's call) and
/voice (turning voice mode on adds cost, so it stays opt-in by the user).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Annotated, Any

from google.genai import types
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from ditty.brief import SongBrief

MAX_CALLS_PER_TURN = 6  # tool calls the model may make in one reply
MAX_PAID_PER_TURN = 1  # paid Lyria generations per reply, even if the user confirms

ToolResult = dict[str, Any]
Handler = Callable[[Any], ToolResult]

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def ok(**data: Any) -> ToolResult:
    return {"ok": True, **data}


def fail(error: str, **data: Any) -> ToolResult:
    return {"ok": False, "error": error, **data}


def _no_control_chars(value: str) -> str:
    if _CONTROL_CHARS.search(value):
        raise ValueError("must not contain control characters or newlines")
    return value


PlainStr = Annotated[str, AfterValidator(_no_control_chars)]


class ToolArgs(BaseModel):
    """Base for every tool's arguments: no extra fields, whitespace trimmed."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class NoArgs(ToolArgs):
    """For tools that take nothing."""


class GenerateArgs(ToolArgs):
    reason: PlainStr = Field(
        min_length=3,
        max_length=200,
        description=(
            "One short sentence quoting or summarising what the user asked for. "
            "Shown to the user when they confirm."
        ),
    )



class FindVoicesArgs(ToolArgs):
    query: PlainStr = Field(
        default="",
        max_length=60,
        description="Optional filter such as 'British', 'warm' or 'en-GB'. Empty lists all.",
    )
    limit: int = Field(default=10, ge=1, le=20, description="How many voices to return.")



class ChangeVoiceArgs(ToolArgs):
    voice: str = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$",
        description="A voice id exactly as returned by find_voices (or a built-in like 'Kore').",
    )
    style: PlainStr = Field(
        default="",
        max_length=120,
        description="Optional delivery style, e.g. 'warm and playful'. Empty for none.",
    )



@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args: type[ToolArgs]
    paid: bool = False


SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("show_brief", "Show the user the current song brief (like /brief).", NoArgs),
    ToolSpec("show_lyrics", "Show the user the current lyrics only (like /lyrics).", NoArgs),
    ToolSpec(
        "show_progress",
        "Show the user the first-pass question progress (like /progress).",
        NoArgs,
    ),
    ToolSpec("show_cost", "Show the user this session's spend (like /cost).", NoArgs),
    ToolSpec("save_session", "Save the session to disk (like /save).", NoArgs),
    ToolSpec(
        "play_last_audio",
        "Play the most recently generated audio again (like /play).",
        NoArgs,
    ),
    ToolSpec(
        "generate_preview",
        "Generate a ~30 second Lyria preview clip from the current brief (like "
        "/preview, costs ~$0.04). Only after the user clearly says yes to a "
        "preview offer. Ask permission first, then generate.",
        GenerateArgs,
        paid=True,
    ),
    ToolSpec(
        "generate_full_song",
        "Generate a full-length Lyria song from the current brief (like /full, "
        "costs ~$0.08). Only after the user clearly says yes to a full-song "
        "offer. Ask permission first, then generate.",
        GenerateArgs,
        paid=True,
    ),
    ToolSpec(
        "find_voices",
        "List voices ditty can speak with, from the Gemini voice library "
        "(like the /change-voice picker). Read-only.",
        FindVoicesArgs,
    ),
    ToolSpec(
        "change_voice",
        "Switch the voice ditty speaks with and remember it (like /change-voice). "
        "The user hears a sample and is asked to keep it.",
        ChangeVoiceArgs,
    ),
)

_BY_NAME = {spec.name: spec for spec in SPECS}


def _schema(model: type[ToolArgs]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema.pop("title", None)
    schema.pop("description", None)  # the model's docstring; the tool has its own
    for prop in schema.get("properties", {}).values():
        prop.pop("title", None)
    return schema


def gemini_tool() -> types.Tool:
    """The Gemini function declarations, generated from the Pydantic models."""
    return types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name=spec.name,
                description=spec.description,
                parameters_json_schema=_schema(spec.args),
            )
            for spec in SPECS
        ]
    )


def _describe(exc: ValidationError) -> str:
    # Field paths and messages only: never echo the offending input back.
    return "; ".join(
        f"{'.'.join(str(p) for p in err['loc']) or 'arguments'}: {err['msg']}"
        for err in exc.errors(include_input=False, include_url=False)
    )


class ToolRunner:
    """Validates and dispatches the model's tool calls, with per-reply limits."""

    def __init__(
        self,
        handlers: Mapping[str, Handler],
        *,
        on_brief: Callable[[SongBrief], None] | None = None,
        around: Callable[[], AbstractContextManager[Any]] | None = None,
        debug: Callable[[str], None] | None = None,
    ) -> None:
        if set(handlers) != set(_BY_NAME):
            raise ValueError(
                "handlers must match the declared tools exactly: "
                f"missing={sorted(set(_BY_NAME) - set(handlers))} "
                f"extra={sorted(set(handlers) - set(_BY_NAME))}"
            )
        self._handlers = dict(handlers)
        self._on_brief = on_brief
        self._around = around or nullcontext
        self._debug = debug or (lambda _msg: None)
        self.begin_turn()

    def begin_turn(self) -> None:
        self._calls = 0
        self._paid = 0
        self._cancelled = False

    def run(
        self, name: str, raw_args: Mapping[str, Any] | None, brief: SongBrief | None
    ) -> ToolResult:
        self._calls += 1
        if self._cancelled:
            return fail("The user cancelled; stop calling tools and reply in text.")
        if self._calls > MAX_CALLS_PER_TURN:
            return fail(f"Too many tool calls in one reply (max {MAX_CALLS_PER_TURN}).")

        spec = _BY_NAME.get(name)
        if spec is None:
            return fail(f"Unknown tool {name!r}. Available: {', '.join(_BY_NAME)}.")

        try:
            args = spec.args.model_validate(dict(raw_args or {}))
        except ValidationError as exc:
            message = _describe(exc)
            self._debug(f"tool {name}: rejected arguments — {message}")
            return fail(f"Invalid arguments for {name}: {message}")

        if spec.paid:
            if self._paid >= MAX_PAID_PER_TURN:
                return fail(
                    "Only one paid generation per reply. Tell the user to ask again."
                )
            self._paid += 1  # counts even if declined or failed, so it can't nag

        if brief is not None and self._on_brief is not None:
            self._on_brief(brief)

        self._debug(f"tool {name}: running with {args.model_dump()}")
        try:
            with self._around():
                result = self._handlers[name](args)
        except KeyboardInterrupt:
            self._cancelled = True
            result = fail(f"{name} was cancelled by the user.")
        except Exception as exc:  # a tool must never take the chat down
            result = fail(f"{name} failed: {exc}")
        self._debug(f"tool {name}: ok={result.get('ok')}")
        return result
