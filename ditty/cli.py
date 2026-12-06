from __future__ import annotations

import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import typer
from google import genai
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table

from ditty import config
from ditty.brief import SongBrief
from ditty.chat import SongCoach, history_to_dicts
from ditty.cost import SessionCost
from ditty.music import LyriaBlockedError, generate
from ditty.session import (
    CostSnapshot,
    DiscoveryProgress,
    SessionState,
    load_resume,
    new_session_dir,
    persist_session,
    resolve_session_path,
)
from ditty.settings import Settings, settings_path
from ditty.voice import (
    VoiceError,
    VoiceOption,
    list_voices,
    mic_diagnostics,
    record_utterance,
    speak,
    speakable,
    spoken_command,
    transcribe,
)
from ditty.tools import ToolRunner, fail, ok

PICKER_MAX_ROWS = 50

app = typer.Typer(
    add_completion=False,
    invoke_without_command=True,
    pretty_exceptions_show_locals=False,
    help="ditty — chat a personal song into existence, then generate it with Lyria.",
)
console = Console()

COMMANDS_HELP = """\
[bold]/commands[/bold]
  /brief     Show the current song brief
  /lyrics    Show the current lyrics only
  /progress  Show first-pass question progress + intent
  /save      Persist the session (brief, progress, cost)
  /preview   Generate a ~30s Lyria clip ($0.04)
  /full      Generate a full Lyria song ($0.08)
  /play      Play the last generated audio
  /cost      Show session spend
  /voice     Toggle voice mode (Enter on an empty line to talk)
  /change-voice [name] ["style"]  Pick the voice ditty speaks with
  /help      Show this help
  /quit      Exit
"""

COMPLIANCE_NOTICE = """\
[bold]A few notes[/bold]
• 18+ — this tool isn’t for under-18s
• Songs are [bold]AI-generated[/bold] (SynthID watermarked) — don’t pass them off as
  purely human-made
• Naming a vibe is welcome (“sounds like Take That”) — ditty will aim for that
  style without cloning a real artist’s voice
• If the song is about someone else, you’re responsible for their privacy / consent
"""


def _print_assistant(text: str) -> None:
    console.print()
    console.print(Panel(Markdown(text), title="ditty", border_style="cyan"))


def _print_cost(cost: SessionCost) -> None:
    console.print(f"[dim]{cost.summary_line()}[/dim]")


def _print_progress(progress: DiscoveryProgress) -> None:
    console.print(Panel(progress.line(), title="progress", border_style="green"))


def _play_audio(
    path: Path, *, quiet: bool = False, debug: Callable[[str], None] | None = None
) -> None:
    if not path.exists():
        console.print(f"[red]No audio file at {path}[/red]")
        return

    players = [
        ["afplay", str(path)],
        ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)],
        ["mpg123", "-q", str(path)],
    ]
    for cmd in players:
        if shutil.which(cmd[0]):
            if not quiet:
                console.print(f"[green]Playing[/green] {path.name} via {cmd[0]}…")
            t0 = time.perf_counter()
            # stdin=DEVNULL: a player must never read (or hold) the terminal's input.
            result = subprocess.run(cmd, check=False, stdin=subprocess.DEVNULL)
            if debug:
                debug(
                    f"play: {cmd[0]} exit={result.returncode} "
                    f"took {time.perf_counter() - t0:.2f}s ({path.name})"
                )
            return

    console.print(
        f"[yellow]Saved to {path}[/yellow] — no audio player found "
        "(tried afplay, ffplay, mpg123). Open the file yourself."
    )


def _resolve_voice(choice: str, options: list[VoiceOption]) -> VoiceOption:
    if choice.isdigit() and 1 <= int(choice) <= min(len(options), PICKER_MAX_ROWS):
        return options[int(choice) - 1]
    lowered = choice.lower()
    for opt in options:
        if lowered in {opt.id.lower(), opt.label.lower()}:
            return opt
    # Unlisted names (e.g. a custom voice_... ID) are validated by the audition call.
    return VoiceOption(id=choice, label=choice, description="")


def _ensure_brief_ready(brief: SongBrief | None) -> SongBrief:
    if brief is None or not brief.is_ready():
        raise typer.BadParameter(
            "No complete brief yet. Keep chatting until ditty drafts lyrics, "
            "title, and style — then try again. Use /brief to inspect."
        )
    return brief


def _apply_coach_turn(
    turn,
    *,
    brief: SongBrief | None,
    coach: SongCoach,
    cost: SessionCost,
    debug: bool,
) -> SongBrief | None:
    if turn.brief is not None:
        brief = turn.brief
        status = "ready for /preview" if brief.is_ready() else "still drafting"
        console.print(f"[dim]Brief updated ({status}).[/dim]")
    _print_assistant(turn.display_text)
    _print_progress(coach.progress)
    if turn.brief is not None:
        console.print(
            Panel(turn.brief.display(), title="song brief", border_style="blue")
        )
    if debug:
        console.print(
            f"[dim]debug> turn {turn.elapsed_s:.2f}s · model={turn.model} · "
            f"in={turn.input_tokens} out={turn.output_tokens} "
            f"thinking={turn.thinking_tokens}[/dim]"
        )
    _print_cost(cost)
    return brief


def _finish_generation(
    result,
    *,
    cost: SessionCost,
    coach: SongCoach,
    preview: bool,
) -> Path:
    if preview:
        cost.add_clip()
    else:
        cost.add_full()
    coach.progress.phase = "iterating"

    audio_abs = result.audio_path.resolve()
    brief_abs = result.brief_path.resolve()
    console.print(Rule(f"{result.kind} ready"))
    console.print(f"[green]Audio:[/green]  {audio_abs}")
    console.print(f"[green]Brief:[/green]  {brief_abs}")
    console.print(
        "[dim]AI-generated audio (SynthID watermarked) — "
        "do not present as solely human-made.[/dim]"
    )
    if result.lyrics_text:
        console.print(
            Panel(
                result.lyrics_text[:2000],
                title="lyria lyrics / structure",
                border_style="dim",
            )
        )
    _print_cost(cost)
    _play_audio(result.audio_path)
    return result.audio_path


@app.callback()
def main(
    debug: bool = typer.Option(
        False,
        "--debug",
        "-d",
        help="Log model, retries, timing, and token usage for each chat turn.",
    ),
    brief_path: Path | None = typer.Option(
        None,
        "--brief",
        "-b",
        exists=True,
        dir_okay=False,
        readable=True,
        help="Resume from session.json or brief.json.",
    ),
    latest: bool = typer.Option(
        False,
        "--latest",
        help="Resume from output/latest-session.json (falls back to latest-brief).",
    ),
    voice: bool = typer.Option(
        False,
        "--voice",
        "-v",
        help="Voice mode: talk to ditty (Enter to start/stop) and hear its replies.",
    ),
) -> None:
    """Start an interactive songwriting session."""
    run_session(debug=debug, brief_path=brief_path, latest=latest, voice=voice)


def run_session(
    *,
    debug: bool = False,
    brief_path: Path | None = None,
    latest: bool = False,
    voice: bool = False,
) -> None:
    api_key = config.require_api_key()
    client = genai.Client(api_key=api_key)

    def _debug(msg: str) -> None:
        if debug:
            console.print(f"[dim yellow]debug>[/dim yellow] {msg}")

    settings = Settings.load()
    voice_on = voice  # opt-in each run: voice adds cost, so it is never remembered
    voice_name = settings.voice_name
    voice_style = settings.voice_style

    cost = SessionCost()
    coach = SongCoach(client, cost, debug=_debug)
    coach.voice = voice_on

    brief: SongBrief | None = None
    session_dir: Path | None = None
    saved_session_path: Path | None = None
    last_audio: Path | None = None
    progress = DiscoveryProgress()

    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    def _save_settings() -> Path | None:
        try:
            path = Settings(voice_name=voice_name, voice_style=voice_style).save()
        except OSError as exc:
            console.print(f"[yellow]Couldn't save your settings: {exc}[/yellow]")
            return None
        _debug(f"settings: saved voice={voice_name!r} style={voice_style!r} → {path}")
        return path

    def _say(text: str) -> None:
        if not voice_on:
            return
        line = speakable(text)
        _debug(f"say: reply {len(text)} chars → speaking {len(line)} chars")
        if not line:
            return
        try:
            with console.status("[cyan]Speaking…[/cyan]"):
                speech = speak(
                    client, line, voice=voice_name, style=voice_style, debug=_debug
                )
        except VoiceError as exc:
            console.print(f"[yellow]{exc}[/yellow] [dim](reply shown as text)[/dim]")
            return
        except KeyboardInterrupt:
            console.print("[dim](skipped)[/dim]")
            return
        spend = cost.add_tts_usage(speech.input_tokens, speech.output_tokens)
        _debug(f"say: tts cost ${spend:.4f} · {cost.summary_line()}")
        try:
            _play_audio(speech.audio_path, quiet=True, debug=_debug)
        except KeyboardInterrupt:
            console.print("[dim](skipped)[/dim]")
        finally:
            speech.audio_path.unlink(missing_ok=True)

    def _voice_diagnostics() -> None:
        if not debug:
            return
        path = settings_path()
        _debug(
            f"voice: stt={config.STT_MODEL} tts={config.TTS_MODEL} "
            f"voice={voice_name!r} style={voice_style!r}"
        )
        _debug(f"voice: settings file={path} exists={path.exists()}")
        players = [p for p in ("afplay", "ffplay", "mpg123") if shutil.which(p)]
        _debug(f"voice: players on PATH={players or 'none'} python={sys.version.split()[0]}")
        _debug(f"voice: audio devices {mic_diagnostics()}")

    def _wait_for_enter() -> None:
        console.input("")
        console.print("[dim]■ Stopped[/dim]")

    def _listen() -> str | None:
        t0 = time.perf_counter()
        status = console.status(
            "[cyan]Starting microphone…[/cyan] "
            "[dim](the first time, macOS may ask for permission)[/dim]"
        )

        def _live() -> None:
            status.stop()
            console.print(
                "[bold red]● Recording[/bold red] — speak, then press Enter to stop "
                "(Ctrl+C cancels)"
            )

        status.start()
        try:
            wav = record_utterance(_wait_for_enter, on_ready=_live, debug=_debug)
            with console.status("[cyan]Transcribing…[/cyan]"):
                heard = transcribe(client, wav, debug=_debug)
        except KeyboardInterrupt:
            status.stop()
            console.print("[dim]Cancelled.[/dim]")
            _debug(f"listen: cancelled by Ctrl+C after {time.perf_counter() - t0:.2f}s")
            return None
        except VoiceError as exc:
            status.stop()
            console.print(f"[yellow]{exc}[/yellow] [dim]You can type instead.[/dim]")
            _debug(f"listen: failed after {time.perf_counter() - t0:.2f}s — {exc}")
            return None
        finally:
            status.stop()
        spend = cost.add_stt_usage(heard.input_tokens, heard.output_tokens)
        _debug(
            f"listen: total {time.perf_counter() - t0:.2f}s · stt cost ${spend:.4f} · "
            f"heard={heard.text!r}"
        )
        if not heard.text:
            console.print("[yellow]Didn't catch that — try again or type.[/yellow]")
            return None
        console.print(f"[bold green]you (heard)>[/bold green] {heard.text}")
        command = spoken_command(heard.text)
        if command:
            console.print(f"[dim]→ {command}[/dim]")
        _debug(f"listen: routed to {command or 'coach (free text)'}")
        return command or heard.text

    def _audition(option: VoiceOption, style: str) -> bool:
        sample = (
            f"Hi, I'm {option.label}. This is how I'll sound while we write your song."
        )
        try:
            with console.status(f"[cyan]Generating a sample of {option.label}…[/cyan]"):
                speech = speak(client, sample, voice=option.id, style=style, debug=_debug)
        except VoiceError as exc:
            console.print(f"[red]{exc}[/red]")
            return False
        except KeyboardInterrupt:
            console.print("[dim](skipped)[/dim]")
            return False
        cost.add_tts_usage(speech.input_tokens, speech.output_tokens)
        try:
            _play_audio(speech.audio_path, quiet=True, debug=_debug)
        except KeyboardInterrupt:
            pass
        finally:
            speech.audio_path.unlink(missing_ok=True)
        return True

    def _pick_voice() -> tuple[VoiceOption, str] | None:
        while True:
            query = console.input(
                "Filter voices (e.g. [cyan]British[/cyan], [cyan]warm[/cyan], "
                "[cyan]en-GB[/cyan]) or Enter for all: "
            ).strip()
            with console.status("[cyan]Fetching voices from Gemini…[/cyan]"):
                options, from_api = list_voices(client, query, debug=_debug)
            if not from_api:
                console.print(
                    "[yellow]Couldn't reach the Gemini voice library — "
                    "showing the built-in voices.[/yellow]"
                )
            if not options:
                console.print("[yellow]No voices match that — try another filter.[/yellow]")
                continue

            table = Table(title=f"voices (current: {voice_name})", show_lines=False)
            table.add_column("#", justify="right", style="dim")
            table.add_column("voice", style="cyan")
            table.add_column("character")
            for i, opt in enumerate(options[:PICKER_MAX_ROWS], start=1):
                table.add_row(str(i), opt.label, opt.description)
            console.print(table)
            if len(options) > PICKER_MAX_ROWS:
                console.print(
                    f"[dim]Showing {PICKER_MAX_ROWS} of {len(options)} — "
                    "filter to narrow, or type a voice name directly.[/dim]"
                )

            choice = console.input("Pick a number or name (Enter to cancel): ").strip()
            if not choice:
                return None
            picked = _resolve_voice(choice, options)

            style = console.input(
                f"Delivery style, e.g. [cyan]warm and playful[/cyan] "
                f"(Enter to keep {voice_style or 'none'!r}, '-' to clear): "
            ).strip()
            if style == "-":
                style = ""
            elif not style:
                style = voice_style

            if not _audition(picked, style):
                continue
            keep = console.input("Keep this voice? [Y/n] ").strip().lower()
            if keep in {"", "y", "yes"}:
                return picked, style

    def _change_voice(args: str) -> None:
        nonlocal voice_name, voice_style
        if args:
            name, _, style = args.partition(" ")
            picked = _resolve_voice(name, [])
            style = style.strip().strip("\"'")
            if not _audition(picked, style):
                console.print(f"[dim]Keeping {voice_name}.[/dim]")
                return
            result: tuple[VoiceOption, str] | None = (picked, style)
        else:
            result = _pick_voice()
        if result is None:
            console.print(f"[dim]Keeping {voice_name}.[/dim]")
            return
        picked, voice_style = result
        voice_name = picked.id
        console.print(
            f"[green]Voice set to {picked.label}[/green]"
            + (f" [dim]({voice_style})[/dim]" if voice_style else "")
        )
        saved = _save_settings()
        if saved is not None:
            console.print(f"[dim]Remembered in {saved}[/dim]")

    def _set_voice_from_tool(voice: str, style: str) -> dict[str, Any]:
        nonlocal voice_name, voice_style
        query = voice.strip()
        options, from_api = list_voices(client, query, debug=_debug)
        picked = None
        for opt in options:
            if opt.id.lower() == query.lower() or opt.label.lower() == query.lower():
                picked = opt
                break
        if picked is None:
            picked = VoiceOption(id=query, label=query, description="")
        voice_name = picked.id
        voice_style = style
        saved = _save_settings()
        return ok(
            voice=picked.label,
            voice_id=picked.id,
            style=style,
            source="gemini" if from_api else "fallback",
            saved=str(saved) if saved is not None else "",
        )

    def _generate_song(*, preview: bool) -> dict[str, Any]:
        nonlocal brief, session_dir, last_audio
        try:
            ready = _ensure_brief_ready(brief)
        except typer.BadParameter as exc:
            console.print(f"[red]{exc}[/red]")
            return fail(str(exc))

        label = "preview clip" if preview else "full song"
        price = config.CLIP_PRICE if preview else config.FULL_PRICE

        if session_dir is None:
            session_dir = new_session_dir(config.OUTPUT_DIR, slug=ready.slug())
        _autosave(force=True)

        console.print(f"[dim]Ditty: I’m generating your {label} now.[/dim]")
        _say(f"Okay — I’m generating your {label} now.")
        console.print(
            f"[cyan]Generating {label}[/cyan] with "
            f"{'Lyria clip' if preview else 'Lyria Pro'} "
            f"(~${price:.2f})…"
        )
        try:
            with console.status(f"[cyan]Calling Lyria for {label}…[/cyan]"):
                result = generate(client, ready, session_dir, preview=preview)
        except LyriaBlockedError as exc:
            console.print(f"[red]Generation blocked:[/red] {exc}")
            console.print(
                "[yellow]Feeding the refusal back to the song coach "
                "to revise lyrics/style (keeping personal names & places)…[/yellow]"
            )
            with console.status(
                f"[cyan]Revising brief after Lyria block…[/cyan] "
                f"[dim]({coach.model})[/dim]"
            ):
                turn = coach.revise_after_lyria_block(error=str(exc), prompt=exc.prompt)
            brief = _apply_coach_turn(
                turn, brief=brief, coach=coach, cost=cost, debug=debug
            )
            _autosave(force=True)
            _say(turn.display_text)

            if brief is None or not brief.is_ready():
                console.print(
                    "[yellow]Brief needs another chat pass before retrying.[/yellow]"
                )
                return fail("brief needs another chat pass before retrying")

            console.print(
                f"[cyan]Retrying {label}[/cyan] with the revised brief "
                f"(~${price:.2f})…"
            )
            try:
                with console.status(
                    f"[cyan]Calling Lyria for {label} (retry)…[/cyan]"
                ):
                    result = generate(client, brief, session_dir, preview=preview)
            except LyriaBlockedError as retry_exc:
                console.print(f"[red]Still blocked:[/red] {retry_exc}")
                console.print(
                    "[yellow]Coach will revise once more — "
                    "then you can /preview when ready.[/yellow]"
                )
                with console.status(
                    f"[cyan]Second revision after Lyria block…[/cyan] "
                    f"[dim]({coach.model})[/dim]"
                ):
                    turn = coach.revise_after_lyria_block(
                        error=str(retry_exc), prompt=retry_exc.prompt
                    )
                brief = _apply_coach_turn(
                    turn, brief=brief, coach=coach, cost=cost, debug=debug
                )
                _autosave(force=True)
                _say(turn.display_text)
                console.print(
                    "[dim]Run /preview or /full again when you're happy "
                    "with the revised brief.[/dim]"
                )
                return fail("still blocked after revision")
            except Exception as retry_exc:
                console.print(f"[red]Retry failed:[/red] {retry_exc}")
                return fail(str(retry_exc))
        except Exception as exc:
            console.print(f"[red]Generation failed:[/red] {exc}")
            return fail(str(exc))

        _say(f"Your {label} is ready. Here it is.")
        last_audio = _finish_generation(result, cost=cost, coach=coach, preview=preview)
        _autosave(force=True)
        return ok(
            audio_path=str(last_audio),
            brief_path=str(result.brief_path),
            kind=result.kind,
            preview=preview,
        )

    tool_runner = ToolRunner(
        {
            "show_brief": lambda _args: (
                ok(message=brief.display(), ready=brief.is_ready())
                if brief is not None
                else fail("No brief yet.")
            ),
            "show_lyrics": lambda _args: (
                ok(
                    message=brief.lyrics.strip(),
                    title=brief.title.strip() or "current lyrics",
                )
                if brief is not None and brief.lyrics.strip()
                else fail("No lyrics yet.")
            ),
            "show_progress": lambda _args: ok(
                message=coach.progress.line(), progress=coach.progress.model_dump()
            ),
            "show_cost": lambda _args: ok(message=cost.detail(), summary=cost.summary_line()),
            "save_session": lambda _args: (
                _autosave(force=True) or ok(path=str(saved_session_path))
            ),
            "play_last_audio": lambda _args: (
                ok(path=str(last_audio))
                if last_audio is not None
                and not _play_audio(last_audio, quiet=True, debug=_debug)
                else fail("Nothing to play yet.")
            ),
            "generate_preview": lambda args: _generate_song(preview=True),
            "generate_full_song": lambda args: _generate_song(preview=False),
            "find_voices": lambda args: (
                lambda voices, from_api: ok(
                    source="gemini" if from_api else "fallback",
                    voices=[
                        {
                            k: v
                            for k, v in vars(opt).items()
                            if k in {"id", "label", "description"}
                        }
                        for opt in voices[: args.limit]
                    ],
                )
            )(*list_voices(client, args.query, debug=_debug)),
            "change_voice": lambda args: _set_voice_from_tool(args.voice, args.style),
        },
        debug=_debug,
    )

    console.print(
        Panel.fit(
            "[bold]ditty[/bold] — personal songs from a conversation\n"
            "Chat about a person, family, occasion, or place.\n"
            "When the brief is ready: [cyan]/preview[/cyan] → tweak → [cyan]/full[/cyan]",
            border_style="magenta",
        )
    )
    console.print(Panel(COMPLIANCE_NOTICE, title="policy", border_style="dim", expand=False))
    if debug:
        console.print(
            f"[dim]debug mode on — primary={config.CHAT_MODEL} "
            f"fallback={config.CHAT_FALLBACK_MODEL}[/dim]"
        )
    console.print(COMMANDS_HELP)
    if voice_on:
        console.print(
            f"[dim]Voice mode on — speaking as {voice_name}"
            + (f" ({voice_style})" if voice_style else "")
            + ". Press Enter on an empty line to talk; /change-voice to switch.[/dim]"
        )
        _voice_diagnostics()

    def _build_state() -> SessionState:
        return SessionState(
            progress=coach.progress,
            brief=brief,
            cost=CostSnapshot.from_cost(cost),
            history=history_to_dicts(coach.history),
            model=coach.model,
        )

    def _autosave(*, force: bool = False) -> None:
        nonlocal session_dir, saved_session_path, progress
        progress = coach.progress
        # Save during discovery too (force), or whenever we have any progress/cost/brief.
        if not force and brief is None and progress.answered == 0 and cost.chat_turns == 0:
            return
        state = _build_state()
        session_path, _latest = persist_session(state, config.OUTPUT_DIR, session_dir)
        session_dir = session_path.parent
        saved_session_path = session_path
        console.print(
            f"[dim]Session saved → {session_path} "
            f"(also latest-session.json)[/dim]"
        )

    resume_path = resolve_session_path(
        brief_path, latest=latest, output_root=config.OUTPUT_DIR
    )
    if latest and resume_path is None:
        console.print(
            f"[red]No {config.OUTPUT_DIR / 'latest-session.json'} "
            f"(or latest-brief.json) yet.[/red]"
        )
        raise typer.Exit(1)

    if resume_path is not None:
        try:
            state = load_resume(resume_path)
        except Exception as exc:
            console.print(f"[red]Could not load session {resume_path}:[/red] {exc}")
            raise typer.Exit(1) from None

        brief = state.brief
        progress = state.progress.clamp()
        cost = state.cost.to_cost()
        coach = SongCoach(client, cost, debug=_debug)
        coach.model = state.model or config.CHAT_MODEL
        coach.voice = voice_on
        coach.seed_from_session(
            brief=brief, progress=progress, history=state.history
        )

        if resume_path.name.endswith(".json"):
            session_dir = resume_path.parent if resume_path.parent != config.OUTPUT_DIR else None
            if resume_path.name in {"latest-session.json", "latest-brief.json"}:
                # Prefer the non-latest session folder if brief title exists
                session_dir = None
        saved_session_path = resume_path

        console.print(f"[green]Resumed session from[/green] {resume_path}")
        _print_progress(progress)
        _print_cost(cost)
        if brief is not None:
            console.print(Panel(brief.display(), title="song brief", border_style="blue"))
            if brief.is_ready():
                console.print(
                    "[dim]Ready for /preview or /full — or chat to tweak.[/dim]"
                )
            else:
                console.print("[yellow]Brief incomplete — keep chatting.[/yellow]")
        else:
            console.print(
                "[dim]No brief yet — continuing discovery from saved progress.[/dim]"
            )
        _autosave(force=True)
        _say("Welcome back. Tell me what you'd like to change.")
    else:
        session_dir = new_session_dir(config.OUTPUT_DIR)

        with console.status("[cyan]Starting song coach…[/cyan]"):
            try:
                opening = coach.start()
            except Exception as exc:
                msg = str(exc)
                if "503" in msg or "high demand" in msg.lower() or "UNAVAILABLE" in msg:
                    console.print(
                        "[yellow]Gemini is capacity-bound right now "
                        f"(tried {config.CHAT_MODEL} → {config.CHAT_FALLBACK_MODEL}). "
                        "Wait a few seconds and run `uv run ditty` again.[/yellow]"
                    )
                    raise typer.Exit(1) from None
                raise
        if opening.brief is not None:
            brief = opening.brief
        progress = coach.progress
        _print_assistant(opening.display_text)
        _print_progress(progress)
        if debug:
            console.print(
                f"[dim]debug> turn {opening.elapsed_s:.2f}s · "
                f"thinking={opening.thinking_tokens} tokens[/dim]"
            )
        _print_cost(cost)
        _autosave(force=True)
        _say(opening.display_text)

    while True:
        prompt = (
            "\n[bold green]you>[/bold green] [dim](Enter to talk)[/dim] "
            if voice_on
            else "\n[bold green]you>[/bold green] "
        )
        try:
            user = console.input(prompt).strip()
            if not user and voice_on:
                user = _listen() or ""
        except (EOFError, KeyboardInterrupt):
            _autosave(force=True)
            console.print("\n[dim]Bye — " + cost.summary_line() + "[/dim]")
            raise typer.Exit(0) from None

        if not user:
            continue

        lowered = user.lower()
        if lowered in {"/quit", "/exit", "/q"}:
            _autosave(force=True)
            console.print(cost.detail())
            if saved_session_path is not None:
                console.print(
                    f"[dim]Resume later with:[/dim] "
                    f"uv run ditty --latest"
                )
            console.print("[dim]Bye![/dim]")
            raise typer.Exit(0)

        if lowered in {"/help", "/?"}:
            console.print(COMMANDS_HELP)
            continue

        if lowered == "/cost":
            console.print(cost.detail())
            continue

        if lowered == "/voice":
            voice_on = not voice_on
            coach.voice = voice_on
            if voice_on:
                console.print(
                    f"[green]Voice mode on[/green] — press Enter on an empty line "
                    f"to talk. Speaking as {voice_name}. Try /change-voice."
                )
                _voice_diagnostics()
                _say("Voice mode on. Press Enter and talk to me.")
            else:
                console.print("[dim]Voice mode off — back to text.[/dim]")
            continue

        if lowered == "/change-voice" or lowered.startswith("/change-voice "):
            _change_voice(user[len("/change-voice"):].strip())
            continue

        if lowered == "/progress":
            _print_progress(coach.progress)
            continue

        if lowered == "/brief":
            if brief is None:
                console.print("[yellow]No brief yet — keep chatting.[/yellow]")
                _print_progress(coach.progress)
            else:
                console.print(Panel(brief.display(), title="song brief", border_style="blue"))
                if saved_session_path is not None:
                    console.print(f"[dim]On disk: {saved_session_path}[/dim]")
            continue

        if lowered in {"/lyrics", "/lyric"}:
            if brief is None or not brief.lyrics.strip():
                console.print("[yellow]No lyrics yet — keep chatting.[/yellow]")
            else:
                title = brief.title.strip() or "current lyrics"
                console.print(
                    Panel(
                        brief.lyrics.strip(),
                        title=title,
                        border_style="blue",
                    )
                )
            continue

        if lowered == "/save":
            _autosave(force=True)
            continue

        if lowered == "/play":
            if last_audio is None:
                console.print("[yellow]Nothing to play yet. Run /preview or /full first.[/yellow]")
            else:
                _play_audio(last_audio)
            continue

        if lowered in {"/preview", "/full"}:
            preview = lowered == "/preview"
            _generate_song(preview=preview)
            continue

        if user.startswith("/"):
            console.print(
                f"[yellow]Unknown command {user!r}.[/yellow] Type /help for the list."
            )
            continue

        with console.status(
            f"[cyan]Thinking…[/cyan] [dim]({coach.model})[/dim]"
        ):
            turn = coach.send(user, tools=tool_runner)
        brief = _apply_coach_turn(
            turn, brief=brief, coach=coach, cost=cost, debug=debug
        )
        _autosave(force=True)
        _say(turn.display_text)


if __name__ == "__main__":
    app()
