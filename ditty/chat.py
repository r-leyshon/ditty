from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from ditty import config
from ditty.brief import SongBrief, SubjectType
from ditty.cost import SessionCost
from ditty.prompts import SYSTEM_PROMPT, VOICE_ADDENDUM
from ditty.session import (
    DISCOVERY_TOTAL,
    DiscoveryProgress,
)
from ditty.tools import gemini_tool

class ToolRunnerProtocol(Protocol):
    def begin_turn(self) -> None: ...

    def run(
        self, name: str, raw_args: Mapping[str, Any] | None, brief: SongBrief | None
    ) -> Any: ...


_BRIEF_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_PROGRESS_FENCE = re.compile(
    r"```progress\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE
)

DebugFn = Callable[[str], None]


@dataclass
class ChatTurn:
    display_text: str
    brief: SongBrief | None
    cost_usd: float
    progress: DiscoveryProgress | None = None
    elapsed_s: float = 0.0
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0


def _usage_breakdown(response) -> tuple[int, int, int]:
    meta = getattr(response, "usage_metadata", None)
    if meta is None:
        return 0, 0, 0
    inp = int(getattr(meta, "prompt_token_count", 0) or 0)
    out = int(getattr(meta, "candidates_token_count", 0) or 0)
    thoughts = int(getattr(meta, "thoughts_token_count", 0) or 0)
    return inp, out, thoughts


def _strip_fences(text: str) -> str:
    cleaned = _BRIEF_FENCE.sub("", text)
    cleaned = _PROGRESS_FENCE.sub("", cleaned)
    return cleaned.strip()


def _response_text(response) -> str:
    candidates = getattr(response, "candidates", None) or []
    content = getattr(candidates[0], "content", None) if candidates else None
    parts = getattr(content, "parts", None) or []
    texts: list[str] = []
    for part in parts:
        text = getattr(part, "text", None)
        if text:
            texts.append(text)
    return "".join(texts).strip()


def extract_brief(text: str) -> SongBrief | None:
    match = _BRIEF_FENCE.search(text)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None

    subject = data.get("subject_type", "other")
    try:
        subject_type = SubjectType(subject)
    except ValueError:
        subject_type = SubjectType.other

    try:
        return SongBrief(
            title=str(data.get("title", "") or ""),
            subject_type=subject_type,
            genre_style=str(data.get("genre_style", "") or ""),
            vocal=str(data.get("vocal", "") or ""),
            lyrics=str(data.get("lyrics", "") or ""),
            notes=str(data.get("notes", "") or ""),
        )
    except Exception:
        return None


def extract_progress(text: str) -> DiscoveryProgress | None:
    match = _PROGRESS_FENCE.search(text)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    try:
        return DiscoveryProgress(
            answered=int(data.get("answered", 0) or 0),
            total=int(data.get("total", DISCOVERY_TOTAL) or DISCOVERY_TOTAL),
            filled=list(data.get("filled") or []),
            intent=str(data.get("intent", "") or ""),
            phase=str(data.get("phase", "discovery") or "discovery"),
        ).clamp()
    except Exception:
        return None


def _is_capacity_error(exc: BaseException) -> bool:
    if isinstance(exc, genai_errors.ServerError) and getattr(exc, "code", None) == 503:
        return True
    msg = str(exc).lower()
    return "503" in msg and ("unavailable" in msg or "high demand" in msg)


def history_to_dicts(history: list[types.Content]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in history:
        role = getattr(item, "role", "user") or "user"
        texts: list[str] = []
        for part in getattr(item, "parts", None) or []:
            text = getattr(part, "text", None)
            if text:
                texts.append(text)
        if texts:
            out.append({"role": role, "text": "\n".join(texts)})
    return out


def history_from_dicts(rows: list[dict[str, Any]]) -> list[types.Content]:
    history: list[types.Content] = []
    for row in rows:
        role = str(row.get("role") or "user")
        text = str(row.get("text") or "")
        if not text:
            continue
        history.append(
            types.Content(role=role, parts=[types.Part.from_text(text=text)])
        )
    return history


class SongCoach:
    def __init__(
        self,
        client: genai.Client,
        cost: SessionCost,
        *,
        debug: DebugFn | None = None,
    ) -> None:
        self.client = client
        self.cost = cost
        self.debug = debug or (lambda _msg: None)
        self.history: list[types.Content] = []
        self.model = config.CHAT_MODEL
        self.progress = DiscoveryProgress()
        self.voice = False

    def start(self) -> ChatTurn:
        # One real Gemini round-trip: canned user cue → model greeting.
        return self.send(
            "Hello! I'm ready to write a personal song. "
            "Please greet me briefly, ask what (or who) the song should be about, "
            "and include a progress fence showing 0/5 topics covered so far."
        )

    def seed_from_session(
        self,
        *,
        brief: SongBrief | None,
        progress: DiscoveryProgress,
        history: list[dict[str, Any]],
    ) -> None:
        """Restore coach memory from a saved session."""
        self.progress = progress.clamp()
        if history:
            self.history = history_from_dicts(history)
            return

        if brief is None:
            self.history = []
            return

        payload = brief.model_dump_json(indent=2)
        self.history = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text=(
                            "We're resuming an existing song session. "
                            "Treat this as the current draft; I'll ask for tweaks "
                            "or generate audio with /preview and /full.\n\n"
                            f"Progress: {self.progress.answered}/{self.progress.total} "
                            f"({self.progress.phase})\n"
                            f"Intent: {self.progress.intent or '(see brief)'}\n\n"
                            f"```json\n{payload}\n```"
                        )
                    )
                ],
            ),
            types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            f"Got it — resuming **{brief.title or 'untitled'}** "
                            f"({self.progress.answered}/{self.progress.total}). "
                            "Say what to change, or run /preview / /full when ready."
                        )
                    )
                ],
            ),
        ]

    def revise_after_lyria_block(self, *, error: str, prompt: str) -> ChatTurn:
        """Ask the coach to revise the brief after an opaque Lyria refusal."""
        message = (
            "Lyria refused the last generation. The API error is opaque — it does "
            "NOT say which words caused the block.\n\n"
            f"Error: {error}\n\n"
            "Exact prompt we sent:\n"
            "----------\n"
            f"{prompt}\n"
            "----------\n\n"
            "Revise the SongBrief now: paraphrase likely blockers (artists, "
            "copyrighted titles, major franchises/games/brands) with minimal "
            "wording changes. KEEP personal names, places, schools, and local "
            "kids' team nicknames. Emit a full updated JSON brief plus a short "
            "note of what you changed. Do not ask for permission to retry — "
            "the CLI is already retrying."
        )
        return self.send(message)

    def send(
        self, user_text: str, tools: ToolRunnerProtocol | None = None
    ) -> ChatTurn:
        start = len(self.history)
        self.history.append(
            types.Content(role="user", parts=[types.Part.from_text(text=user_text)])
        )

        try:
            if tools is None:
                return self._send_plain()
            return self._send_with_tools(tools)
        except BaseException:
            del self.history[start:]
            raise

    def _send_plain(self) -> ChatTurn:
        t0 = time.perf_counter()
        response = self._generate(self.history)
        elapsed = time.perf_counter() - t0

        raw = _response_text(response) or "(No response from the model — try again.)"
        self.history.append(
            types.Content(role="model", parts=[types.Part.from_text(text=raw)])
        )

        inp, out, thoughts = _usage_breakdown(response)
        billable_out = out + thoughts
        cost_usd = (
            self.cost.add_chat_usage(inp, billable_out) if (inp or billable_out) else 0.0
        )

        self.debug(
            f"ok model={self.model} elapsed={elapsed:.2f}s "
            f"tokens in={inp} out={out} thinking={thoughts} cost=${cost_usd:.4f}"
        )

        return self._turn_from_text(raw, elapsed, cost_usd, inp, out, thoughts)

    def _send_with_tools(self, tools: ToolRunnerProtocol) -> ChatTurn:
        tools.begin_turn()
        t0 = time.perf_counter()
        texts: list[str] = []
        tool_names: list[str] = []
        inp = out = thoughts = 0
        cost_usd = 0.0
        final_raw = ""
        final_text = ""
        final_brief: SongBrief | None = None

        for round_no in range(5):
            response = self._generate(
                self.history,
                tools=True,
                may_call=round_no < 4,
            )
            r_inp, r_out, r_thoughts = _usage_breakdown(response)
            inp += r_inp
            out += r_out
            thoughts += r_thoughts
            if r_inp or r_out or r_thoughts:
                cost_usd += self.cost.add_chat_usage(r_inp, r_out + r_thoughts)

            candidates = getattr(response, "candidates", None) or []
            content = getattr(candidates[0], "content", None) if candidates else None
            if content is not None:
                self.history.append(content)

            raw = _response_text(response)
            if raw:
                texts.append(raw)
                final_raw = raw
                final_brief = extract_brief(raw) or final_brief
                final_text = _strip_fences(raw) or raw

            calls = list(getattr(response, "function_calls", None) or [])
            if not calls:
                break

            parts: list[types.Part] = []
            for call in calls:
                tool_names.append(call.name)
                self.debug(f"tool call: {call.name}({dict(call.args or {})})")
                result = tools.run(call.name, call.args, final_brief)
                parts.append(
                    types.Part.from_function_response(name=call.name, response=result)
                )
            self.history.append(types.Content(role="user", parts=parts))

        elapsed = time.perf_counter() - t0
        raw = final_raw or "(No response from the model — try again.)"
        display = final_text or raw

        if final_brief is not None:
            brief = final_brief
        else:
            brief = extract_brief(raw)

        progress = extract_progress(raw)
        if progress is not None:
            self.progress = progress
        elif brief is not None and brief.is_ready():
            self.progress = DiscoveryProgress(
                answered=DISCOVERY_TOTAL,
                total=DISCOVERY_TOTAL,
                filled=["subject", "anecdotes", "setting", "genre", "vocal"],
                intent=self.progress.intent or brief.title,
                phase="iterating" if self.progress.phase == "iterating" else "draft_ready",
            ).clamp()

        if display == "(No response from the model — try again.)" and texts:
            display = "\n\n".join(_strip_fences(text) or text for text in texts)

        self.debug(
            f"ok model={self.model} elapsed={elapsed:.2f}s "
            f"tokens in={inp} out={out} thinking={thoughts} cost=${cost_usd:.4f}"
            + (f" tools={tool_names}" if tool_names else "")
        )

        return ChatTurn(
            display_text=display,
            brief=brief,
            cost_usd=cost_usd,
            progress=self.progress,
            elapsed_s=elapsed,
            model=self.model,
            input_tokens=inp,
            output_tokens=out,
            thinking_tokens=thoughts,
        )

    def _turn_from_text(
        self,
        raw: str,
        elapsed: float,
        cost_usd: float,
        inp: int,
        out: int,
        thoughts: int,
    ) -> ChatTurn:
        brief = extract_brief(raw)
        progress = extract_progress(raw)
        if progress is not None:
            self.progress = progress
        elif brief is not None and brief.is_ready():
            self.progress = DiscoveryProgress(
                answered=DISCOVERY_TOTAL,
                total=DISCOVERY_TOTAL,
                filled=["subject", "anecdotes", "setting", "genre", "vocal"],
                intent=self.progress.intent or brief.title,
                phase="iterating" if self.progress.phase == "iterating" else "draft_ready",
            ).clamp()

        display = _strip_fences(raw) or raw
        return ChatTurn(
            display_text=display,
            brief=brief,
            cost_usd=cost_usd,
            progress=self.progress,
            elapsed_s=elapsed,
            model=self.model,
            input_tokens=inp,
            output_tokens=out,
            thinking_tokens=thoughts,
        )

    def _generate(
        self,
        contents: list[types.Content],
        *,
        tools: bool = False,
        may_call: bool = True,
    ):
        models = [self.model]
        if config.CHAT_FALLBACK_MODEL and config.CHAT_FALLBACK_MODEL not in models:
            models.append(config.CHAT_FALLBACK_MODEL)

        last_exc: BaseException | None = None
        for model in models:
            for attempt in range(config.CHAT_RETRIES):
                self.debug(
                    f"request model={model} attempt={attempt + 1}/{config.CHAT_RETRIES}"
                )
                call_t0 = time.perf_counter()
                try:
                    response = self.client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            system_instruction=(
                                SYSTEM_PROMPT + VOICE_ADDENDUM
                                if self.voice
                                else SYSTEM_PROMPT
                            ),
                            temperature=0.9,
                            **self._tool_config(tools, may_call),
                        ),
                    )
                    if model != self.model:
                        self.debug(f"switched active model → {model}")
                        self.model = model
                    self.debug(
                        f"response in {time.perf_counter() - call_t0:.2f}s from {model}"
                    )
                    return response
                except Exception as exc:
                    last_exc = exc
                    waited = time.perf_counter() - call_t0
                    if not _is_capacity_error(exc):
                        self.debug(f"error after {waited:.2f}s: {exc}")
                        raise
                    delay = config.CHAT_RETRY_BASE_DELAY * (2**attempt)
                    self.debug(
                        f"503/capacity after {waited:.2f}s on {model}: {exc} "
                        f"— sleeping {delay:.1f}s"
                        if attempt + 1 < config.CHAT_RETRIES
                        else f"503/capacity after {waited:.2f}s on {model}: {exc}"
                    )
                    if attempt + 1 < config.CHAT_RETRIES:
                        time.sleep(delay)

        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _tool_config(tools: bool, may_call: bool) -> dict[str, Any]:
        if not tools:
            return {}
        mode = (
            types.FunctionCallingConfigMode.AUTO
            if may_call
            else types.FunctionCallingConfigMode.NONE
        )
        return {
            "tools": [gemini_tool()],
            "tool_config": types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(mode=mode)
            ),
            "automatic_function_calling": types.AutomaticFunctionCallingConfig(
                disable=True
            ),
        }
