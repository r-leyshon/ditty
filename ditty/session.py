from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Self

from pydantic import BaseModel, Field

from ditty.brief import BRIEF_FILENAME, LATEST_BRIEF_NAME, SongBrief
from ditty.cost import SessionCost

SESSION_FILENAME = "session.json"
LATEST_SESSION_NAME = "latest-session.json"

# First-pass discovery topics before drafting the initial SongBrief.
DISCOVERY_TOPICS = ("subject", "anecdotes", "setting", "genre", "vocal")
DISCOVERY_TOTAL = len(DISCOVERY_TOPICS)


class DiscoveryProgress(BaseModel):
    answered: int = 0
    total: int = DISCOVERY_TOTAL
    filled: list[str] = Field(default_factory=list)
    intent: str = ""
    phase: str = "discovery"  # discovery | draft_ready | iterating

    def clamp(self) -> DiscoveryProgress:
        filled = []
        for topic in self.filled:
            key = str(topic).strip().lower()
            if key in DISCOVERY_TOPICS and key not in filled:
                filled.append(key)
        answered = min(max(int(self.answered), len(filled)), self.total)
        phase = self.phase
        if answered >= self.total and phase == "discovery":
            phase = "draft_ready"
        return DiscoveryProgress(
            answered=answered,
            total=self.total,
            filled=filled,
            intent=self.intent.strip(),
            phase=phase,
        )

    def line(self) -> str:
        bar_done = "█" * self.answered
        bar_todo = "░" * max(self.total - self.answered, 0)
        topics = ", ".join(self.filled) if self.filled else "none yet"
        intent = self.intent or "(still gathering)"
        return (
            f"First pass: {self.answered}/{self.total} {bar_done}{bar_todo}\n"
            f"Covered: {topics}\n"
            f"Intent: {intent}"
        )


class CostSnapshot(BaseModel):
    chat_usd: float = 0.0
    music_usd: float = 0.0
    voice_usd: float = 0.0
    chat_turns: int = 0
    clip_gens: int = 0
    full_gens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    @classmethod
    def from_cost(cls, cost: SessionCost) -> CostSnapshot:
        return cls(
            chat_usd=cost.chat_usd,
            music_usd=cost.music_usd,
            voice_usd=cost.voice_usd,
            chat_turns=cost.chat_turns,
            clip_gens=cost.clip_gens,
            full_gens=cost.full_gens,
            input_tokens=cost.input_tokens,
            output_tokens=cost.output_tokens,
        )

    def to_cost(self) -> SessionCost:
        return SessionCost(
            chat_usd=self.chat_usd,
            music_usd=self.music_usd,
            voice_usd=self.voice_usd,
            chat_turns=self.chat_turns,
            clip_gens=self.clip_gens,
            full_gens=self.full_gens,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
        )


class SessionState(BaseModel):
    progress: DiscoveryProgress = Field(default_factory=DiscoveryProgress)
    brief: SongBrief | None = None
    cost: CostSnapshot = Field(default_factory=CostSnapshot)
    history: list[dict[str, Any]] = Field(default_factory=list)
    model: str = ""
    updated_at: str = ""

    def touch(self) -> None:
        self.updated_at = datetime.now().isoformat(timespec="seconds")
        self.progress = self.progress.clamp()

    def save(self, path: Path) -> None:
        self.touch()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> Self:
        state = cls.model_validate_json(path.read_text(encoding="utf-8"))
        state.progress = state.progress.clamp()
        return state


def new_session_dir(output_root: Path, *, slug: str | None = None) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{slug}-{stamp}" if slug else f"session-{stamp}"
    path = output_root / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def persist_session(
    state: SessionState,
    output_root: Path,
    session_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Write session.json (+ brief.json if present) and latest pointers."""
    state.touch()
    if session_dir is None:
        slug = state.brief.slug() if state.brief and state.brief.title else None
        session_dir = new_session_dir(output_root, slug=slug)

    session_path = session_dir / SESSION_FILENAME
    latest_session = output_root / LATEST_SESSION_NAME
    state.save(session_path)
    state.save(latest_session)

    if state.brief is not None and state.brief.is_ready():
        brief_path = session_dir / BRIEF_FILENAME
        latest_brief = output_root / LATEST_BRIEF_NAME
        state.brief.save(brief_path)
        state.brief.save(latest_brief)

    return session_path, latest_session


def resolve_session_path(
    path: Path | None,
    *,
    latest: bool,
    output_root: Path,
) -> Path | None:
    if path is not None:
        resolved = path.expanduser().resolve()
        if resolved.name == SESSION_FILENAME or resolved.name.endswith(".json"):
            # If they passed brief.json, prefer sibling session.json
            if resolved.name == BRIEF_FILENAME or resolved.name == LATEST_BRIEF_NAME:
                sibling = resolved.parent / SESSION_FILENAME
                if sibling.exists():
                    return sibling
                latest_sib = output_root / LATEST_SESSION_NAME
                if resolved.name == LATEST_BRIEF_NAME and latest_sib.exists():
                    return latest_sib
            return resolved
        return resolved

    if latest:
        candidate = output_root / LATEST_SESSION_NAME
        if candidate.exists():
            return candidate
        # Fall back to legacy latest-brief.json
        brief_latest = output_root / LATEST_BRIEF_NAME
        return brief_latest if brief_latest.exists() else None
    return None


def load_resume(path: Path) -> SessionState:
    """Load session.json, or synthesize state from a legacy brief.json."""
    data = path.read_text(encoding="utf-8")
    if '"progress"' in data or path.name == SESSION_FILENAME or path.name == LATEST_SESSION_NAME:
        try:
            return SessionState.load(path)
        except Exception:
            pass

    brief = SongBrief.load(path)
    progress = DiscoveryProgress(
        answered=DISCOVERY_TOTAL,
        total=DISCOVERY_TOTAL,
        filled=list(DISCOVERY_TOPICS),
        intent=brief.notes or brief.title or "Resumed from saved brief",
        phase="iterating" if brief.is_ready() else "discovery",
    )
    return SessionState(brief=brief, progress=progress)
