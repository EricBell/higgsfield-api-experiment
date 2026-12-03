# higgsfield-api-experiement — Overview

> A small Python CLI for exploring the Higgsfield API: browse a model registry, generate images and videos, and resume jobs by request id.

## Purpose

A learning project for the Higgsfield API (see `pyproject.toml`). The CLI shows each stage of the job lifecycle (submit, poll, result), validates arguments locally before spending credits, and downloads generated images.

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Language | Python 3.12 (`.python-version`) |
| Package manager | uv (`uv.lock`) |
| API client | `higgsfield-client >=0.2.0` |
| Config | `python-dotenv >=1.2.4` |
| CLI | stdlib `argparse`, `json`, `urllib` |

## Directory Structure

```
main.py        # the whole CLI
models.json    # curated model registry (parameters, allowed values, docs links)
output/        # downloaded images, output/<request_id>/NN.ext (gitignored)
.env.local     # HF_KEY credential (gitignored)
```

## Usage

```
uv run main.py models [--type image|video]     # list registry models
uv run main.py models show <id>                # parameters and constraints
uv run main.py image "<prompt>" [--model ID] [--aspect-ratio X] [--resolution X] \
                    [--num-images N] [--image PATH_OR_URL] [--arg KEY=VALUE] [--dry-run]
uv run main.py video "<prompt>" [--duration N] [--resolution X] [--aspect-ratio X] [--dry-run]
uv run main.py --resume <request_id>           # status + result from a fresh process
```

Defaults: image model `higgsfield-ai/soul/v2/standard` at its lowest resolution; video model `bytedance/seedance-2.5/text-to-video` at 5s, 720p, 16:9.

## Architecture

- **Registry:** the API has no model-list endpoint, and `openapi.json` is stale and partial. `models.json` was built from the per-model pages at `docs.higgsfield.ai/docs/models/<slug>.md`. Each entry carries its `docs_url` for re-checking.
- **Validation:** `build_arguments` / `validate` in `main.py` check unknown parameters, allowed values, numeric ranges and required fields against the registry before any request is sent.
- **Job lifecycle:** `run_job` calls `hf.submit()`, iterates `poll_request_status()`, then `controller.get()`. The raw result JSON is always printed. `resume` uses `hf.status(id)` / `hf.result(id)`.
- **Results:** images are at `result["images"][i]["url"]`, video at `result["video"]["url"]`. Output URLs expire after about 7 days, so images are downloaded to `output/`.

## Integrations

Higgsfield API (`https://api.higgsfield.ai`) via `higgsfield_client`.

## Database & Data Layer

None. `models.json` is a static registry file.

## Connectivity & Configuration

| Variable | Purpose |
|----------|---------|
| `HF_KEY` | Credential in `key-id:key-secret` form, read from `.env.local` |

Exit codes: 0 success, 1 error / job not completed / invalid arguments, 2 missing `HF_KEY` (argparse usage errors also exit 2).

## Key Entry Points

`main.py:main()` dispatches to `cmd_models`, `cmd_image`, `cmd_video` and `resume`.

## Notes & Gotchas

- Real runs spend credits. `--dry-run` prints the validated request without submitting or needing credentials.
- The registry covers 16 of the 17 image entries in the docs catalog plus 1 video model (Seedance 2.5 text-to-video). Soul ID is excluded (character training, `POST /v1/custom-references`, not a queued generation). The other 66 video models are not in it yet.
- `--image` is repeatable for models whose reference parameter is an array (e.g. Qwen Image 3 Edit requires it). Images are attached before validation.
- Marketing Studio and Ads Studio were dry-run only; their live result shape is unverified. Live-tested: SOUL V2 and Qwen Image 3 text-to-image.
- SOUL (`higgsfield-ai/soul/standard`) and SOUL V2 (`.../soul/v2/standard`) are separate models. `openapi.json` still shows an older SOUL schema (`num_images`, 2K/4K); the docs pages (720p/1080p, `batch_size`) are what the registry follows.
- The Higgsfield MCP model IDs (e.g. `gpt_image_2_6`) are a different namespace from the API paths.
- The `video` command was dry-run tested only; a live video generation has not been run.
- No automated tests.
