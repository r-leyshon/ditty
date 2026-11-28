from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Self

from pydantic import BaseModel, Field


class SubjectType(str, Enum):
    person = "person"
    family = "family"
    occasion = "occasion"
    place = "place"
    other = "other"


class SongBrief(BaseModel):
    title: str = ""
    subject_type: SubjectType = SubjectType.other
    genre_style: str = ""
    vocal: str = ""
    lyrics: str = ""
    notes: str = ""

    def is_ready(self) -> bool:
        return bool(self.title.strip() and self.genre_style.strip() and self.lyrics.strip())

    def slug(self) -> str:
        base = self.title.strip() or "untitled"
        slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
        return slug[:48] or "untitled"

    def to_lyria_prompt(self, *, preview: bool = False) -> str:
        parts: list[str] = []
        if preview:
            parts.append(
                "Create a ~30 second preview clip that captures the chorus "
                "and the main vocal hook of this song."
            )
        else:
            parts.append(
                "Create a full-length song (around 2 minutes) with clear "
                "intro, verses, chorus, and bridge."
            )

        if self.genre_style:
            parts.append(f"Style and arrangement: {self.genre_style}")
        if self.vocal:
            parts.append(f"Vocals: {self.vocal}")
        # Intentionally omit notes — they often hold iteration/meta text and can
        # reintroduce blocked artist names. Story lives in lyrics.
        if self.title:
            parts.append(f"Song title: {self.title}")

        lyrics = self.lyrics.strip()
        if lyrics:
            if not lyrics.lower().startswith("lyrics"):
                parts.append("Lyrics:\n" + lyrics)
            else:
                parts.append(lyrics)

        return "\n\n".join(parts)

    def display(self) -> str:
        ready = "ready" if self.is_ready() else "incomplete"
        lines = [
            f"Title:        {self.title or '(none)'}",
            f"Subject:      {self.subject_type.value}",
            f"Status:       {ready}",
            f"Genre/style:  {self.genre_style or '(none)'}",
            f"Vocal:        {self.vocal or '(none)'}",
            f"Notes:        {self.notes or '(none)'}",
            "",
            "Lyrics:",
            self.lyrics.strip() or "(none yet)",
        ]
        return "\n".join(lines)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.model_dump_json(indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls.model_validate_json(path.read_text(encoding="utf-8"))


BRIEF_FILENAME = "brief.json"
LATEST_BRIEF_NAME = "latest-brief.json"


def new_session_dir(brief: SongBrief, output_root: Path) -> Path:
    """Legacy helper — prefer ditty.session.new_session_dir for full sessions."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = output_root / f"{brief.slug()}-{stamp}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def persist_brief(
    brief: SongBrief,
    output_root: Path,
    session_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Write session brief.json + output/latest-brief.json. Creates session_dir if needed."""
    if session_dir is None:
        session_dir = new_session_dir(brief, output_root)
    session_path = session_dir / BRIEF_FILENAME
    latest_path = output_root / LATEST_BRIEF_NAME
    brief.save(session_path)
    brief.save(latest_path)
    return session_path, latest_path


def next_version_stem(session_dir: Path, kind: str) -> str:
    """Return e.g. v3-preview given existing files in session_dir."""
    pattern = re.compile(rf"^v(\d+)-{re.escape(kind)}\.mp3$")
    highest = 0
    if session_dir.exists():
        for name in session_dir.iterdir():
            match = pattern.match(name.name)
            if match:
                highest = max(highest, int(match.group(1)))
    return f"v{highest + 1}-{kind}"
