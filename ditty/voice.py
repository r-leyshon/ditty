from __future__ import annotations

import base64
import io
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from google import genai
from google.genai import types

from ditty import config

DebugFn = Callable[[str], None]


def _noop(_msg: str) -> None:
    pass


TRANSCRIBE_PROMPT = (
    "Transcribe this speech verbatim in the speaker's language. "
    "Return only the transcript text — no quotes, labels, or commentary. "
    "If there is no intelligible speech, return an empty string."
)

# Fallback when voices.list is unavailable: the 30 prebuilt studio voices.
PREBUILT_VOICES: dict[str, str] = {
    "Zephyr": "Bright", "Puck": "Upbeat", "Charon": "Informative",
    "Kore": "Firm", "Fenrir": "Excitable", "Leda": "Youthful",
    "Orus": "Firm", "Aoede": "Breezy", "Callirrhoe": "Easy-going",
    "Autonoe": "Bright", "Enceladus": "Breathy", "Iapetus": "Clear",
    "Umbriel": "Easy-going", "Algieba": "Smooth", "Despina": "Smooth",
    "Erinome": "Clear", "Algenib": "Gravelly", "Rasalgethi": "Informative",
    "Laomedeia": "Upbeat", "Achernar": "Soft", "Alnilam": "Firm",
    "Schedar": "Even", "Gacrux": "Mature", "Pulcherrima": "Forward",
    "Achird": "Friendly", "Zubenelgenubi": "Casual", "Vindemiatrix": "Gentle",
    "Sadachbia": "Lively", "Sadaltager": "Knowledgeable", "Sulafat": "Warm",
}

_LANGUAGE_CODE = re.compile(r"^[a-z]{2,3}-[A-Za-z]{2}$")

# Short spoken utterances that map onto slash commands.
_SPOKEN_COMMANDS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(make |generate |do )?(a )?preview( clip)?( please)?$"), "/preview"),
    (re.compile(r"^(make |generate |do )?(the |a )?full( song| version)?( please)?$"), "/full"),
    (re.compile(r"^play( it| that| the song| again)?( please)?$"), "/play"),
    (re.compile(r"^(show )?(me )?(the )?lyrics( please)?$"), "/lyrics"),
    (re.compile(r"^(show )?(me )?(the )?brief( please)?$"), "/brief"),
    (re.compile(r"^change (the )?voice( please)?$"), "/change-voice"),
    (re.compile(r"^(stop|turn off|exit) voice( mode)?$"), "/voice"),
    (re.compile(r"^(quit|exit|goodbye|bye)( ditty)?$"), "/quit"),
]


class VoiceError(RuntimeError):
    """Mic, transcription, or speech synthesis failed."""


@dataclass
class VoiceOption:
    id: str
    label: str
    description: str


@dataclass
class Transcript:
    text: str
    input_tokens: int
    output_tokens: int
    elapsed_s: float = 0.0


@dataclass
class Speech:
    audio_path: Path
    input_tokens: int
    output_tokens: int
    elapsed_s: float = 0.0
    audio_seconds: float = 0.0


# --- Microphone ---------------------------------------------------------------

MIC_PERMISSION_HINT = (
    "On macOS, allow the app running ditty (Terminal, iTerm, Paseo…) under "
    "System Settings → Privacy & Security → Microphone, then try again."
)
# First use can wait on the macOS permission prompt, so starting gets a long leash.
MIC_START_TIMEOUT_S = 20.0
MIC_STOP_TIMEOUT_S = 5.0
# The audio is already saved when we reap, so don't linger on a stuck device close.
MIC_REAP_TIMEOUT_S = 0.6
MIN_UTTERANCE_S = 0.3


def _recorder_cmd(*args: str) -> list[str]:
    return [sys.executable, "-m", "ditty.recorder", *args]


def _pump_events(stream, events: queue.Queue) -> None:
    for line in stream:
        try:
            events.put(json.loads(line))
        except ValueError:
            events.put({"event": "log", "line": line.strip()})
    events.put({"event": "eof"})


def _reap(proc: subprocess.Popen, dbg: DebugFn) -> None:
    """Make sure the recorder is gone, killing it if it is stuck in the audio driver."""
    t0 = time.monotonic()
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=MIC_REAP_TIMEOUT_S)
        dbg(f"mic: recorder exited code={proc.returncode} after {time.monotonic() - t0:.2f}s")
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        dbg(
            f"mic: recorder still alive {MIC_REAP_TIMEOUT_S:.1f}s after saving "
            "(stuck closing the audio device) — killed"
        )


def mic_diagnostics(timeout: float = 8.0) -> dict | str:
    """Default input/output devices as seen by PortAudio, or why we couldn't tell."""
    try:
        result = subprocess.run(
            _recorder_cmd("--devices"),
            capture_output=True,
            text=True,
            timeout=timeout,
            start_new_session=True,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"audio system didn't answer within {timeout:.0f}s"
    except OSError as exc:
        return f"couldn't run the recorder: {exc}"
    for line in reversed(result.stdout.strip().splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        return event if event.get("event") == "devices" else event.get("message", str(event))
    return (result.stderr.strip().splitlines() or ["no output"])[-1]


def record_utterance(
    wait_for_stop: Callable[[], object],
    *,
    on_ready: Callable[[], object] | None = None,
    debug: DebugFn | None = None,
) -> bytes:
    """Record from the default mic until ``wait_for_stop`` returns; return WAV bytes.

    Recording happens in a child process (see ``ditty.recorder``) so a driver hang
    can always be cut short. ``on_ready`` fires once the mic is genuinely live.
    """
    dbg = debug or _noop
    fd, path = tempfile.mkstemp(prefix="ditty-mic-", suffix=".wav")
    os.close(fd)
    t_spawn = time.monotonic()
    try:
        proc = subprocess.Popen(
            _recorder_cmd(path, str(config.MIC_SAMPLE_RATE), str(config.VOICE_MAX_SECONDS)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,  # terminal Ctrl+C goes to us, not the recorder
        )
    except OSError as exc:
        Path(path).unlink(missing_ok=True)
        raise VoiceError(f"Could not start the recorder: {exc}") from exc

    events: queue.Queue = queue.Queue()
    stderr_lines: list[str] = []
    readers = [
        threading.Thread(target=_pump_events, args=(proc.stdout, events), daemon=True),
        threading.Thread(target=lambda: stderr_lines.extend(proc.stderr), daemon=True),
    ]
    for reader in readers:
        reader.start()
    dbg(f"mic: spawned recorder pid={proc.pid}")

    def _await(kind: str, timeout: float, what: str) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VoiceError(
                    f"The microphone didn't {what} within {timeout:.0f}s. {MIC_PERMISSION_HINT}"
                )
            try:
                event = events.get(timeout=remaining)
            except queue.Empty:
                continue
            name = event.get("event")
            dbg(f"mic: {event}")
            if name == "error":
                raise VoiceError(f"{event.get('message', 'Recorder error')}. {MIC_PERMISSION_HINT}")
            if name == "eof":
                tail = "".join(stderr_lines).strip().splitlines()
                detail = f": {tail[-1]}" if tail else ""
                raise VoiceError(f"The recorder exited unexpectedly{detail}. {MIC_PERMISSION_HINT}")
            if name == kind:
                return event

    try:
        _await("ready", MIC_START_TIMEOUT_S, "start")
        dbg(f"mic: live {time.monotonic() - t_spawn:.2f}s after spawning the recorder")
        if on_ready is not None:
            on_ready()
        t_recording = time.monotonic()
        wait_for_stop()
        dbg(f"mic: stop requested after {time.monotonic() - t_recording:.2f}s of recording")
        try:
            proc.stdin.write("stop\n")
            proc.stdin.flush()
        except OSError:
            pass  # recorder already gone; _await will say why
        t_stop = time.monotonic()
        done = _await("done", MIC_STOP_TIMEOUT_S, "finish saving")
        dbg(f"mic: audio saved {time.monotonic() - t_stop:.2f}s after stop request")
        wav = Path(path).read_bytes()
    finally:
        _reap(proc, dbg)
        for reader in readers:  # pipes hit EOF once the recorder is gone
            reader.join(timeout=1.0)
        for pipe in (proc.stdout, proc.stderr):
            pipe.close()
        Path(path).unlink(missing_ok=True)

    if not done.get("frames"):
        raise VoiceError(f"No audio arrived from the microphone. {MIC_PERMISSION_HINT}")
    if float(done.get("seconds", 0)) < MIN_UTTERANCE_S:
        raise VoiceError("That was too short — hold on a little longer before pressing Enter.")
    if not done.get("peak"):
        raise VoiceError(f"The microphone returned only silence. {MIC_PERMISSION_HINT}")
    return wav


# --- Gemini speech-to-text / text-to-speech -----------------------------------


def transcribe(client: genai.Client, wav: bytes, *, debug: DebugFn | None = None) -> Transcript:
    dbg = debug or _noop
    dbg(
        f"stt: request model={config.STT_MODEL} audio={len(wav) / 1024:.0f}KB "
        f"timeout={config.VOICE_API_TIMEOUT_S}s"
    )
    t0 = time.perf_counter()
    try:
        response = client.models.generate_content(
            model=config.STT_MODEL,
            contents=[
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_bytes(data=wav, mime_type="audio/wav"),
                        types.Part.from_text(text=TRANSCRIBE_PROMPT),
                    ],
                )
            ],
            config=types.GenerateContentConfig(
                temperature=0.0,
                http_options=types.HttpOptions(timeout=config.VOICE_API_TIMEOUT_S * 1000),
            ),
        )
    except Exception as exc:
        dbg(f"stt: failed after {time.perf_counter() - t0:.2f}s — {type(exc).__name__}: {exc}")
        raise VoiceError(f"Transcription failed: {exc}") from exc

    elapsed = time.perf_counter() - t0
    meta = getattr(response, "usage_metadata", None)
    inp = int(getattr(meta, "prompt_token_count", 0) or 0)
    out = int(getattr(meta, "candidates_token_count", 0) or 0)
    out += int(getattr(meta, "thoughts_token_count", 0) or 0)
    text = (response.text or "").strip()
    dbg(f"stt: ok {elapsed:.2f}s tokens in={inp} out={out} chars={len(text)}")
    return Transcript(text=text, input_tokens=inp, output_tokens=out, elapsed_s=elapsed)


def _wav_seconds(wav: bytes) -> float:
    try:
        with wave.open(io.BytesIO(wav)) as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, EOFError):
        return 0.0


def speak(
    client: genai.Client,
    text: str,
    *,
    voice: str,
    style: str = "",
    debug: DebugFn | None = None,
) -> Speech:
    """Synthesize ``text`` with Gemini TTS and write it to a temp WAV file."""
    dbg = debug or _noop
    content: dict = {"type": "text", "text": text}
    if style.strip():
        content["annotations"] = [{"type": "speech_metadata", "style": style.strip()}]

    dbg(
        f"tts: request model={config.TTS_MODEL} voice={voice!r} style={style!r} "
        f"chars={len(text)} timeout={config.VOICE_API_TIMEOUT_S}s"
    )
    t0 = time.perf_counter()
    try:
        interaction = client.interactions.create(
            model=config.TTS_MODEL,
            input=[{"type": "user_input", "content": [content]}],
            response_format={"type": "audio"},
            generation_config={"speech_config": [{"voice": voice}]},
            store=False,
            api_version=config.TTS_API_VERSION,
            timeout=config.VOICE_API_TIMEOUT_S,
        )
    except Exception as exc:
        dbg(f"tts: failed after {time.perf_counter() - t0:.2f}s — {type(exc).__name__}: {exc}")
        raise VoiceError(f"Speech failed with voice {voice!r}: {exc}") from exc
    elapsed = time.perf_counter() - t0

    audio = getattr(interaction, "output_audio", None)
    data = getattr(audio, "data", None)
    if not data:
        dbg(f"tts: no audio in response after {elapsed:.2f}s")
        raise VoiceError(f"Speech returned no audio for voice {voice!r}.")
    wav = base64.b64decode(data) if isinstance(data, str) else bytes(data)

    with tempfile.NamedTemporaryFile(prefix="ditty-say-", suffix=".wav", delete=False) as f:
        f.write(wav)

    usage = getattr(interaction, "usage", None)
    inp = int(getattr(usage, "total_input_tokens", 0) or 0)
    out = int(getattr(usage, "total_output_tokens", 0) or 0)
    seconds = _wav_seconds(wav)
    dbg(
        f"tts: ok {elapsed:.2f}s audio={seconds:.1f}s ({len(wav) / 1024:.0f}KB) "
        f"tokens in={inp} out={out}"
    )
    return Speech(
        audio_path=Path(f.name),
        input_tokens=inp,
        output_tokens=out,
        elapsed_s=elapsed,
        audio_seconds=seconds,
    )


def list_voices(
    client: genai.Client, query: str = "", *, debug: DebugFn | None = None
) -> tuple[list[VoiceOption], bool]:
    """Voices from the Gemini voice library; returns (voices, from_api).

    ``query`` is a language code like ``en-GB`` or free text matched against
    names and descriptions. Falls back to the prebuilt list if the API fails.
    """
    dbg = debug or _noop
    query = query.strip()
    kwargs: dict = {"page_size": 1000, "api_version": config.TTS_API_VERSION}
    if _LANGUAGE_CODE.match(query):
        kwargs["language_code"] = [query]
    elif query:
        kwargs["search"] = query

    t0 = time.perf_counter()
    try:
        response = client.voices.list(**kwargs)
    except Exception as exc:  # noqa: BLE001 - any failure falls back to the built-in list
        fallback = _fallback_voices(query)
        dbg(
            f"voices: list failed after {time.perf_counter() - t0:.2f}s "
            f"({type(exc).__name__}: {exc}) — using {len(fallback)} built-in voices"
        )
        return fallback, False

    options: list[VoiceOption] = []
    for v in response.voices or []:
        if not v.id:
            continue
        traits = [t for t in (v.accent, v.gender, v.persona) if t]
        options.append(
            VoiceOption(
                id=v.id,
                label=v.display_name or v.id,
                description=" · ".join(traits) or (v.description or ""),
            )
        )
    dbg(
        f"voices: {len(options)} from API in {time.perf_counter() - t0:.2f}s "
        f"(filter={query!r})"
    )
    return options, True


def _fallback_voices(query: str) -> list[VoiceOption]:
    q = query.lower()
    return [
        VoiceOption(id=name, label=name, description=trait)
        for name, trait in PREBUILT_VOICES.items()
        if not q or q in name.lower() or q in trait.lower()
    ]


def speakable(text: str) -> str:
    """Strip markdown and lyric section tags; truncate long replies for speech."""
    cleaned = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    cleaned = re.sub(r"\[(Verse|Chorus|Bridge|Outro|Intro|Pre-Chorus|Hook)[^\]]*\]", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[*_#`>]+", "", cleaned)
    cleaned = re.sub(r"^\s*[-•]\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > config.SPEAK_MAX_CHARS:
        cut = cleaned[: config.SPEAK_MAX_CHARS]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        cleaned = (cut[: end + 1] if end > 0 else cut) + " The rest is on screen."
    return cleaned


def spoken_command(transcript: str) -> str | None:
    normalized = re.sub(r"[^\w\s]", "", transcript.lower()).strip()
    normalized = re.sub(r"^(ok |okay |hey )?(ditty )?", "", normalized)
    normalized = re.sub(r"^slash ", "", normalized)
    for pattern, command in _SPOKEN_COMMANDS:
        if pattern.match(normalized):
            return command
    return None
