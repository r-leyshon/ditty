from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel

from ditty import config


def settings_path() -> Path:
    """User-level settings, shared by every checkout/worktree of ditty.

    Override the folder with DITTY_CONFIG_DIR (used by tests).
    """
    override = os.getenv("DITTY_CONFIG_DIR", "").strip()
    root = Path(override).expanduser() if override else Path.home() / ".config" / "ditty"
    return root / "settings.json"


class Settings(BaseModel):
    voice_name: str = config.DEFAULT_VOICE
    voice_style: str = ""

    @classmethod
    def load(cls) -> Settings:
        """Read settings; a missing or unreadable file just means defaults."""
        try:
            loaded = cls.model_validate_json(settings_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not loaded.voice_name.strip():
            loaded.voice_name = config.DEFAULT_VOICE
        return loaded

    def save(self) -> Path:
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        return path
