from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path

from google import genai

from ditty import config
from ditty.brief import SongBrief, next_version_stem


class LyriaBlockedError(RuntimeError):
    """Lyria refused the prompt (opaque prohibited_content / sensitive words)."""

    def __init__(self, message: str, *, prompt: str) -> None:
        super().__init__(message)
        self.prompt = prompt


@dataclass
class GenerationResult:
    audio_path: Path
    brief_path: Path
    lyrics_text: str | None
    kind: str  # "preview" | "full"
    model: str


def _extract_audio_and_text(interaction) -> tuple[bytes | None, str | None]:
    audio_bytes: bytes | None = None
    text_parts: list[str] = []

    output_audio = getattr(interaction, "output_audio", None)
    if output_audio is not None and getattr(output_audio, "data", None):
        audio_bytes = base64.b64decode(output_audio.data)

    output_text = getattr(interaction, "output_text", None)
    if output_text:
        text_parts.append(str(output_text))

    # Fall back to stepping through content blocks if convenience props miss pieces
    if audio_bytes is None or not text_parts:
        steps = getattr(interaction, "steps", None) or []
        for step in steps:
            if getattr(step, "type", None) != "model_output":
                continue
            for block in getattr(step, "content", None) or []:
                btype = getattr(block, "type", None)
                if btype == "audio" and audio_bytes is None and getattr(block, "data", None):
                    audio_bytes = base64.b64decode(block.data)
                elif btype == "text" and getattr(block, "text", None):
                    text_parts.append(block.text)

    lyrics = "\n".join(text_parts).strip() or None
    return audio_bytes, lyrics


def generate(
    client: genai.Client,
    brief: SongBrief,
    session_dir: Path,
    *,
    preview: bool,
) -> GenerationResult:
    kind = "preview" if preview else "full"
    model = config.CLIP_MODEL if preview else config.FULL_MODEL
    prompt = brief.to_lyria_prompt(preview=preview)

    try:
        interaction = client.interactions.create(
            model=model,
            input=prompt,
            store=False,  # required for Lyria (stateless only)
            api_version=config.LYRIA_API_VERSION,
        )
    except Exception as exc:
        msg = str(exc)
        lowered = msg.lower()
        if "rate limit" in lowered or "too_many_requests" in lowered or "429" in msg:
            raise RuntimeError(
                f"Lyria rate-limited ({model}). "
                "Music gen needs a paid Gemini API tier — free tier has 0 Lyria requests/day. "
                "Enable billing at https://aistudio.google.com/ or https://ai.dev/rate-limit, "
                "then retry /preview."
            ) from exc
        if "404" in msg or "not_found" in lowered or "not found" in lowered:
            raise RuntimeError(
                f"Lyria model {model!r} not found. "
                "ditty calls the Interactions API on v1beta with store=false — "
                "check https://aistudio.google.com/docs/models for current model IDs."
            ) from exc
        if "prohibited_content" in lowered or "sensitive words" in lowered:
            raise LyriaBlockedError(
                "Lyria blocked the prompt (prohibited_content). "
                "The API does not say which words tripped it. "
                "Common triggers: artist/band names, copyrighted titles "
                "(musicals/films/songs), or big game/brand names.",
                prompt=prompt,
            ) from exc
        raise

    audio_bytes, lyrics_text = _extract_audio_and_text(interaction)

    if not audio_bytes:
        # Opaque empty audio can also be a soft safety filter
        raise LyriaBlockedError(
            f"Lyria ({model}) returned no audio — often a soft safety filter. "
            "The API does not say which words tripped it.",
            prompt=prompt,
        )

    stem = next_version_stem(session_dir, kind)
    audio_path = session_dir / f"{stem}.mp3"
    brief_path = session_dir / f"{stem}-brief.json"

    audio_path.write_bytes(audio_bytes)
    brief.save(brief_path)

    if lyrics_text:
        (session_dir / f"{stem}-lyria-lyrics.txt").write_text(lyrics_text, encoding="utf-8")

    return GenerationResult(
        audio_path=audio_path,
        brief_path=brief_path,
        lyrics_text=lyrics_text,
        kind=kind,
        model=model,
    )
