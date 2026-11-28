from __future__ import annotations

from dataclasses import dataclass, field

from ditty import config


@dataclass
class SessionCost:
    chat_usd: float = 0.0
    music_usd: float = 0.0
    chat_turns: int = 0
    clip_gens: int = 0
    full_gens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    _events: list[str] = field(default_factory=list)

    @property
    def total_usd(self) -> float:
        return self.chat_usd + self.music_usd

    def add_chat_usage(self, input_tokens: int, output_tokens: int) -> float:
        cost = (
            input_tokens / 1_000_000 * config.CHAT_INPUT_PER_MTOK
            + output_tokens / 1_000_000 * config.CHAT_OUTPUT_PER_MTOK
        )
        self.chat_usd += cost
        self.chat_turns += 1
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self._events.append(f"chat +${cost:.4f} ({input_tokens}+{output_tokens} tok)")
        return cost

    def add_clip(self) -> float:
        self.music_usd += config.CLIP_PRICE
        self.clip_gens += 1
        self._events.append(f"clip +${config.CLIP_PRICE:.2f}")
        return config.CLIP_PRICE

    def add_full(self) -> float:
        self.music_usd += config.FULL_PRICE
        self.full_gens += 1
        self._events.append(f"full +${config.FULL_PRICE:.2f}")
        return config.FULL_PRICE

    def summary_line(self) -> str:
        return (
            f"Session: ${self.total_usd:.4f} "
            f"(chat ${self.chat_usd:.4f} · music ${self.music_usd:.2f})"
        )

    def detail(self) -> str:
        lines = [
            self.summary_line(),
            f"  Chat turns: {self.chat_turns}  "
            f"({self.input_tokens:,} in / {self.output_tokens:,} out tokens)",
            f"  Previews:   {self.clip_gens} × ${config.CLIP_PRICE:.2f}",
            f"  Full songs: {self.full_gens} × ${config.FULL_PRICE:.2f}",
        ]
        return "\n".join(lines)
