# CLAUDE.md

The working guide for Claude Code, and for people, in this repo.

## Project

A Telegram bot that answers an Instagram, X or TikTok link with the video or photo
itself. One Python process, long polling, aiogram 3 and yt-dlp. Production is a free
Render web service that deploys `main`; state lives in Turso (SQLite over the network),
or in local SQLite files when Turso is not configured.

| Path | What it holds |
|---|---|
| `bot.py`, `src/app.py` | Entry point; opening, polling and closing everything |
| `src/startup_report.py` | What the log says at startup |
| `src/core/` | Config, errors, limits, retry, pacing, queue, URL guard. Knows nothing of Telegram |
| `src/media/` | From a link to a file: `pipeline.py` decides the order of sources |
| `src/storage/` | Database connection, re-send cache, stats, rate limit |
| `src/telegram/` | Handlers, delivery, the placeholder reply, admin commands |
| `watchdog/` | A Cloudflare Worker that restarts the bot on Render. Its own tests: `npm test` |
| `docs/` | `FEATURES`, `HOSTING`, `COOKIES`. Other working notes are kept offline |

A post is tried anonymously, then through Apify (Instagram) or FxTwitter (X), then with
cookies. The
docstring of `src/media/pipeline.py` says why in that order.

## Commands

```
.venv/bin/ruff check .                     # must be clean; no ruff format here
.venv/bin/python -m pytest                 # about 11 s, no network
.venv/bin/python scripts/loadtest.py all   # load tests, both network edges stubbed
```

## Before considering work complete

1. `ruff check .` is clean and every test passes.
2. A bug fix has a test that failed before the fix.
3. The docs are true in the same unit of work: `README.md`, `docs/`, and `.env.example`
   for a setting. A new setting is also in `src/core/config.py`, and in `render.yaml`
   if Render needs it.

## Rules that matter most

- **Never commit or push without an explicit instruction.** A push to `main` deploys.
- **One poller per token.** Never run the bot locally with the production token: Telegram
  answers both copies with `409 Conflict`. Tests and load tests need no token.
- **Production is read-only for AI**: look at logs and health freely, change nothing there
  unless told to. Secrets are entered by the owner, and never printed or logged.
- **A URL we did not choose goes through `urlguard.open_public`**, never plain `urlopen`.
- **Nothing blocking on the event loop.** Storage, yt-dlp, ffmpeg and HTTP through `urllib`
  run in `asyncio.to_thread`.
- **Storage is a convenience, never a dependency.** An outage costs cache hits and stats,
  not deliveries.
- **Error text reaches the chat.** The message of a `MediaError` is shown to people, so
  write it for them; technical detail goes to the log.
- **Retry only what can end differently.** A `reason` that would repeat itself belongs in
  `retry.NOT_WORTH_RETRYING`.
- **H.264 with its audio, always.** VP9 and AV1 play as a frozen frame on many phones, and
  a video-only stream arrives silent.

## Code and tests

- Small files, about 200 lines at most, split by what each part does.
- Names in full words. A docstring or comment says why, not what.
- A limit or timeout is a named constant, not a bare number; shared ones are in
  `src/core/limits.py`.
- Tests replace the network edges (`tests/fakes.py`, `fake_ydl` in `tests/conftest.py`)
  and assert on outcomes, not internals. ffmpeg is the real one. Recorded responses live in `tests/fixtures/`, with real URLs replaced.
- Conventional commits (`fix(media): ...`), one coherent change each.
- Plain hyphens in new text, no long dashes.

## Adding a platform

Link matching in `src/media/links.py`, yt-dlp's allowed extractors in
`src/media/ytdlp.py`, a recorded result in `tests/fixtures/`, then README and
`docs/FEATURES.md`.
