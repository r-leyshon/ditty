from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# Project root (parent of the ditty/ package)
ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "output"

# Prefer the quieter sibling first — 3.8 is often capacity-bound for new keys.
CHAT_MODEL = "gemini-3.6-flash"
CHAT_FALLBACK_MODEL = "gemini-3.8-flash"
CLIP_MODEL = "lyria-3-clip-preview"
FULL_MODEL = "lyria-3-pro-preview"
# Lyria lives on the Interactions API (v1beta) and must be stateless.
LYRIA_API_VERSION = "v1beta"

# Paid-tier Gemini 3.x Flash intro pricing through 2026-12-31 (USD per 1M tokens)
CHAT_INPUT_PER_MTOK = 0.75
CHAT_OUTPUT_PER_MTOK = 3.75

# One quick retry per model, then hop to the next — don't burn ~10s on a hot endpoint.
CHAT_RETRIES = 2
CHAT_RETRY_BASE_DELAY = 0.8  # seconds; doubles each attempt

# Lyria fixed per-generation prices (USD)
CLIP_PRICE = 0.04
FULL_PRICE = 0.08


def load_env() -> None:
    load_dotenv(ROOT / ".env")


def require_api_key() -> str:
    load_env()
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        print(
            "Missing GEMINI_API_KEY.\n"
            "1. Copy .env.example to .env\n"
            "2. Paste a key from https://aistudio.google.com/apikey",
            flush=True,
        )
        raise SystemExit(1)
    return key
