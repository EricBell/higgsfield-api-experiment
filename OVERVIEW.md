# higgsfield-api-experiement — Overview

> A tiny Python script that submits a text-to-video job to the Higgsfield API and prints the resulting video URL.

## Purpose

A first-API experiment with no specific direction (per `pyproject.toml`). It calls Higgsfield's hosted `bytedance/seedance-2.5/text-to-video` model with a hard-coded prompt, waits for completion, and prints the video URL. Single run, single request. No UI or persistence.

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Language | Python 3.12 (`.python-version`, `requires-python >=3.12`) |
| Package manager | uv (`uv.lock`) |
| API client | `higgsfield-client >=0.2.0` |
| Config | `python-dotenv >=1.2.4` |

## Directory Structure

```
main.py          # the whole app (~45 lines)
pyproject.toml   # deps and metadata
uv.lock          # locked deps
.env.local       # HF_KEY credential (gitignored)
README.md        # empty
```

## Architecture

`main.py` loads `.env.local`, then calls `higgsfield_client.subscribe(MODEL, arguments=...)`. This blocks, polling the queue, until the job finishes. Callbacks print the enqueued request id and each status update's class name. Arguments are 5s duration, 720p, 16:9, prompt "A cinematic scene at sunset".

Exit codes:
- `0`: success, video URL printed
- `1`: API error, non-`completed` status (failed, nsfw, canceled), or a missing URL
- `2`: `CredentialsMissedError`

## Integrations

Higgsfield API via `higgsfield_client`, model `bytedance/seedance-2.5/text-to-video`. The SDK handles the HTTP and queue polling.

## Database & Data Layer

None. Nothing is saved; the video is only referenced by URL.

## Connectivity & Configuration

| Variable | Purpose |
|----------|---------|
| `HF_KEY` | Credential in `key-id:key-secret` form, read from `.env.local` |

`.env.local` and `.env` are gitignored. There is no `.env.example`.

## Key Entry Points

`main.py:main()` is the only code.

## Notes & Gotchas

- Run with `uv run main.py`.
- Each run submits a real generation job, which likely costs credits.
- The prompt and parameters are hard-coded, with no CLI args.
- No tests, and the README is empty.
- The repo has a single "init" commit.
