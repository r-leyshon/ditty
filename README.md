# ditty

A personal CLI that **chats a song into existence**, then generates it with Google Lyria.

Talk through the story — a person, family, occasion, place, any genre — until the brief feels right. Preview cheap 30s clips, tweak via chat, then generate a full sung track.

```text
you> a folk song for my sister's 40th — she restored a red bike all summer
ditty> …drafts lyrics and style…
you> /preview
you> make the chorus brighter, mention the basket of sunflowers
you> /preview
you> /full
```

## How it works

```mermaid
flowchart TD
  U[You] --> CMD{Input}

  CMD -->|free text / tweak| Coach
  CMD -->|/preview| Clip
  CMD -->|/full| Full

  subgraph gemini [Gemini chat]
    Coach["Song coach<br/>gemini-3.6-flash<br/>(fallback: gemini-3.8-flash)"]
    Revise["Revise brief<br/>same coach models"]
  end

  Coach --> Brief[SongBrief<br/>title · style · vocals · lyrics]
  Brief --> Ready{Ready?}
  Ready -->|keep chatting| U
  Ready -->|/preview or /full| CMD

  subgraph lyria [Lyria music]
    Clip["Clip preview<br/>lyria-3-clip-preview<br/>~30s · $0.04"]
    Full["Full song<br/>lyria-3-pro-preview<br/>$0.08"]
  end

  Clip --> Out[Audio + optional lyrics]
  Full --> Out
  Out --> U

  Clip -.->|prohibited_content| Blocked
  Full -.->|prohibited_content| Blocked
  Blocked[Opaque Lyria refusal] --> Revise
  Revise --> Brief
  Revise --> Retry[Auto-retry once]
  Retry --> Clip
  Retry --> Full
```

Chat always goes through the Gemini coach (builds and updates the brief). Music calls Lyria only on `/preview` or `/full`. If Lyria blocks a prompt, the coach revises the brief and ditty retries once automatically.

## Setup

Requires Python 3.12+ and a Gemini API key on a **paid** billing tier. Chat may work on free tier; **Lyria has 0 free-tier quota** — without billing, `/preview` / `/full` return 429.

### Gemini API key (paid / Tier 1)

1. Open [Google AI Studio → API keys](https://aistudio.google.com/api-keys) and create a key (or use an existing one).
2. On the [Projects](https://aistudio.google.com/projects) page, find the project that owns that key.
3. Under **Billing Tier**, click **Set up billing** and link a Google Cloud billing account.
4. Complete setup (usually **prepay at least $5** / local equivalent) so the project leaves Free → **Tier 1**.
5. Confirm the project shows a paid tier (not Free). See [Billing](https://aistudio.google.com/docs/billing) and [rate limits](https://ai.google.dev/gemini-api/docs/rate-limits).

Same key works for chat + Lyria once that project is paid. Put it in `.env` as `GEMINI_API_KEY=...` (never commit `.env`).

```bash
cd ditty
uv sync

cp .env.example .env
# edit .env and set GEMINI_API_KEY=...
```

## Usage

```bash
uv run ditty
# slow chat / retries? see timing + token counts:
uv run ditty --debug

# resume a saved session (progress, intent, lyrics, spend):
uv run ditty --latest
uv run ditty --brief output/<session>/session.json
```

During discovery you’ll see **First pass: N/5** as topics fill in (subject, anecdotes, setting, genre, vocal).

### Commands

| Command | What it does |
|---|---|
| *(free text)* | Chat with the song coach; updates the brief when ready |
| `/brief` | Show the current title, style, vocals, lyrics |
| `/lyrics` | Show the current lyrics only |
| `/progress` | Show first-pass N/5 progress + song intent |
| `/save` | Persist session now (progress, brief, cost, chat) |
| `/preview` | ~30s Lyria clip (**$0.04**) — use this to iterate |
| `/full` | Full Lyria Pro song (**$0.08**) |
| `/play` | Replay the last audio (`afplay` on macOS) |
| `/cost` | Session spend so far |
| `/quit` | Exit |

If Lyria refuses a prompt (`prohibited_content`), ditty feeds the opaque error + prompt back into the coach, revises the brief (keeping personal names/places), and retries once automatically.

Sessions auto-save to `output/<session>/session.json` and `output/latest-session.json` (plus `brief.json` when ready). Resume restores progress, intent, lyrics, chat context, and cumulative spend. Generations add versioned audio in the same folder. `output/` is gitignored.

## Cost

Approximate paid-tier rates baked into the session total:

- Chat (`gemini-3.6-flash`, fallback `gemini-3.8-flash`): usage tokens × published Flash prices
- Preview (`lyria-3-clip-preview`): **$0.04** each
- Full (`lyria-3-pro-preview`): **$0.08** each

The status line after each turn shows `Session: $X (chat $Y · music $Z)`.

## Safety / public repo

- Never commit `.env` — only `.env.example` is tracked
- `output/` is gitignored (audio + briefs stay local)

## Policy & compliance

ditty is a thin client for the [Gemini API](https://ai.google.dev/gemini-api/terms) and [Lyria](https://ai.google.dev/gemini-api/docs/music-generation). Operators must follow Google’s [Generative AI Prohibited Use Policy](https://policies.google.com/terms/generative-ai/use-policy).

**Users** can name artists as inspiration (“sounds like Take That”). **ditty** translates that into genre/instrument/vocal traits and keeps real artist names out of Lyria prompts so generation stays policy-safe.

| Requirement | Who | How |
|---|---|---|
| 18+ / not directed at minors | User notice | Startup reminder |
| Artist inspiration vs voice clone | Client | Coach accepts names in chat; strips them from SongBrief JSON sent to Lyria |
| No copyrighted lyrics | Client + API | Coach instructions + Lyria filters |
| Do not bypass safety filters | Client | No jailbreak features |
| Do not misrepresent AI provenance | User notice | Startup + post-generation reminder; SynthID left intact |
| Privacy / consent for songs about others | User | Startup reminder |
| Paid vs unpaid data use | Operator | Lyria needs paid tier; paid Gemini does not train on prompts |

This is not legal advice. Terms change — check Google’s docs before shipping widely.

## v2 ideas

- Optional “sing in my voice” via a second backend (not supported by Lyria today; would need verified consent audio)
- Vertex AI instead of AI Studio keys
- Image → mood board → song
