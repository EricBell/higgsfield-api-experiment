"""Small CLI for exploring the Higgsfield API.

  main.py models [--type image|video]      list models in the local registry
  main.py models show <id>                 parameters/constraints of one model
  main.py image "<prompt>" [options]       generate images, download to output/
  main.py video "<prompt>" [options]       generate a video, print its URL
  main.py --resume <request_id>            fetch a job from a fresh process

The API has no model-list endpoint, so models.json is a curated registry built
from the per-model pages on docs.higgsfield.ai. Arguments are validated against
it locally, before anything is submitted (and before any credits are spent).

Credentials: HF_KEY="key-id:key-secret" in .env.local (never printed).
Exit codes: 0 ok, 1 error / job not completed / bad arguments, 2 missing HF_KEY.
"""

import argparse
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import higgsfield_client as hf
from dotenv import load_dotenv

load_dotenv(".env.local")

REGISTRY_PATH = Path(__file__).with_name("models.json")
OUTPUT_DIR = Path("output")
DEFAULT_IMAGE_MODEL = "higgsfield-ai/soul/v2/standard"
DEFAULT_VIDEO_MODEL = "bytedance/seedance-2.5/text-to-video"
# Today's video defaults (kept from the original script).
VIDEO_DEFAULTS = {"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"}


class CliError(Exception):
    """A user-facing error: printed to stderr, exit code 1."""


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------

def load_registry() -> list[dict]:
    return json.loads(REGISTRY_PATH.read_text())["models"]


def find_model(model_id: str, kind: str | None = None) -> dict:
    models = [m for m in load_registry() if kind in (None, m["type"])]
    for m in models:
        if m["id"] == model_id:
            return m
    known = ", ".join(m["id"] for m in models)
    raise CliError(f"Unknown {kind or ''} model {model_id!r}. Registry has: {known}")


def param(model: dict, name: str) -> dict | None:
    return next((p for p in model["params"] if p["name"] == name), None)


def allowed(model: dict, name: str) -> list[str]:
    p = param(model, name)
    return (p or {}).get("allowed", [])


# --------------------------------------------------------------------------
# Argument building and validation
# --------------------------------------------------------------------------

def coerce(p: dict, raw):
    """Convert a CLI string to the parameter's type (non-strings pass through)."""
    if not isinstance(raw, str):
        return raw
    t = p["type"]
    try:
        if t.startswith("integer"):
            return int(raw)
        if t.startswith("number"):
            return float(raw)
        if t.startswith("boolean"):
            if raw.lower() in ("true", "1", "yes"):
                return True
            if raw.lower() in ("false", "0", "no"):
                return False
            raise ValueError
        if t.startswith(("array", "object")):
            return json.loads(raw)
    except ValueError:
        raise CliError(f"--{p['name']}: {raw!r} is not a valid {t}")
    return raw


def validate(model: dict, arguments: dict) -> None:
    errors = []
    for key, value in arguments.items():
        p = param(model, key)
        if p is None:
            names = ", ".join(q["name"] for q in model["params"])
            errors.append(f"unknown parameter {key!r} (valid: {names})")
            continue
        if p.get("allowed") and str(value) not in p["allowed"]:
            errors.append(f"{key}={value!r} not allowed; choose from {', '.join(p['allowed'])}")
        if p["type"].startswith(("integer", "number")) and isinstance(value, (int, float)):
            if "min" in p and value < float(p["min"]):
                errors.append(f"{key}={value} is below the minimum {p['min']}")
            if "max" in p and value > float(p["max"]):
                errors.append(f"{key}={value} is above the maximum {p['max']}")
    for p in model["params"]:
        if p["required"] and p["name"] not in arguments:
            errors.append(f"missing required parameter {p['name']!r}")
    if errors:
        raise CliError(f"Invalid arguments for {model['id']}:\n  - " + "\n  - ".join(errors))


def assemble_arguments(model: dict, prompt: str, named: dict, extra: list[str]) -> dict:
    """Merge prompt, named flags and --arg key=value pairs (not yet validated)."""
    arguments = {"prompt": prompt}
    arguments.update({k: v for k, v in named.items() if v is not None})
    for item in extra:
        if "=" not in item:
            raise CliError(f"--arg expects key=value, got {item!r}")
        key, raw = item.split("=", 1)
        p = param(model, key)
        arguments[key] = coerce(p, raw) if p else raw  # unknown keys fail validation
    return arguments


def image_count_param(model: dict) -> str | None:
    return next((n for n in ("batch_size", "num_images") if param(model, n)), None)


def attach_images(model: dict, arguments: dict, images: list[str], dry_run: bool) -> None:
    """Resolve --image values to URLs (uploading local files) and set the model's image parameter."""
    key = model.get("image_param")
    if not key:
        raise CliError(f"{model['id']} has no reference-image input in the registry.")
    is_array = param(model, key)["type"].startswith("array")
    if len(images) > 1 and not is_array:
        raise CliError(f"{model['id']} accepts a single reference image; got {len(images)}.")
    urls = []
    for image in images:
        if urllib.parse.urlparse(image).scheme in ("http", "https"):
            urls.append(image)
        elif Path(image).is_file():
            # A dry run must not upload anything or need credentials.
            urls.append("<uploaded-file-url>" if dry_run else hf.upload_file(Path(image)))
            if not dry_run:
                print(f"Uploaded {image}")
        else:
            raise CliError(f"--image {image!r} is neither an http(s) URL nor an existing file.")
    arguments[key] = urls if is_array else urls[0]


# --------------------------------------------------------------------------
# Running jobs
# --------------------------------------------------------------------------

def collect_urls(result: dict) -> tuple[list[str], str | None]:
    images = [i["url"] for i in result.get("images") or [] if i.get("url")]
    video = (result.get("video") or {}).get("url")
    return images, video


def download(urls: list[str], request_id: str) -> list[Path]:
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", request_id)
    folder = OUTPUT_DIR / safe_id
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    for n, url in enumerate(urls, 1):
        if urllib.parse.urlparse(url).scheme != "https":
            raise CliError(f"Refusing to download non-https URL: {url}")
        ext = Path(urllib.parse.urlparse(url).path).suffix or ".png"
        dest = folder / f"{n:02d}{ext}"
        with urllib.request.urlopen(url, timeout=60) as resp, open(dest, "wb") as fh:
            fh.write(resp.read())
        saved.append(dest)
    return saved


def finish(result: dict, request_id: str, save_images: bool) -> int:
    print("Raw result:")
    print(json.dumps(result, indent=2))
    status = result.get("status")
    if status != "completed":
        print(f"No output generated. Final status: {status!r}", file=sys.stderr)
        return 1
    images, video = collect_urls(result)
    if not images and not video:
        print("Status was completed but no image/video URL was returned.", file=sys.stderr)
        return 1
    for url in images:
        print(f"Image URL: {url}")
    if video:
        print(f"Video URL: {video}")
    if save_images and images:
        for path in download(images, request_id):
            print(f"Saved: {path}")
    return 0


def run_job(model_id: str, arguments: dict, save_images: bool) -> int:
    controller = hf.submit(model_id, arguments=arguments)
    print(f"Submitted. request_id={controller.request_id}")
    last = None
    for status in controller.poll_request_status():
        name = type(status).__name__
        if name != last:
            print(f"Status: {name}")
            last = name
    return finish(controller.get(), controller.request_id, save_images)


def resume(request_id: str) -> int:
    print(f"Status: {type(hf.status(request_id)).__name__}")
    return finish(hf.result(request_id), request_id, save_images=True)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_models(args) -> int:
    if args.models_cmd == "show":
        m = find_model(args.model_id)
        print(f"{m['name']}  ({m['type']}, {m['workflow']})")
        print(f"id:   {m['id']}\ndocs: {m['docs_url']}")
        if m.get("image_param"):
            print(f"reference image parameter: {m['image_param']}")
        print("\nParameters:")
        for p in m["params"]:
            bits = [p["type"], "required" if p["required"] else "optional"]
            if "default" in p:
                bits.append(f"default {p['default']}")
            if "allowed" in p:
                bits.append("one of " + ", ".join(p["allowed"]))
            if "min" in p or "max" in p:
                bits.append(f"range {p.get('min', '-')}..{p.get('max', '-')}")
            print(f"  {p['name']}: " + "; ".join(bits))
            if p.get("description"):
                print(f"      {p['description']}")
        return 0

    rows = [m for m in load_registry() if args.type in (None, m["type"])]
    print(f"{'ID':40} {'TYPE':6} {'RESOLUTIONS':18} ASPECT RATIOS")
    for m in rows:
        res = ",".join(allowed(m, "resolution")) or "-"
        ar = len(allowed(m, "aspect_ratio"))
        print(f"{m['id']:40} {m['type']:6} {res:18} {ar}")
    print(f"\n{len(rows)} model(s). Use `models show <id>` for parameters.")
    return 0


def cmd_image(args) -> int:
    model = find_model(args.model, "image")
    count_key = image_count_param(model)
    if args.num_images is not None and not count_key:
        raise CliError(f"{model['id']} has no batch_size/num_images parameter.")
    resolutions = allowed(model, "resolution")
    named = {
        "aspect_ratio": args.aspect_ratio,
        # Cheapest by default: first allowed resolution is the lowest tier.
        "resolution": args.resolution or (resolutions[0] if resolutions else None),
    }
    if count_key:
        named[count_key] = args.num_images
    arguments = assemble_arguments(model, args.prompt, named, args.arg)
    if args.image:
        attach_images(model, arguments, args.image, args.dry_run)
    validate(model, arguments)  # after images are attached: some models require them
    return submit_or_preview(model, arguments, args.dry_run, save_images=True)


def cmd_video(args) -> int:
    model = find_model(args.model, "video")
    named = {
        "duration": args.duration if args.duration is not None else VIDEO_DEFAULTS["duration"],
        "resolution": args.resolution or VIDEO_DEFAULTS["resolution"],
        "aspect_ratio": args.aspect_ratio or VIDEO_DEFAULTS["aspect_ratio"],
    }
    arguments = assemble_arguments(model, args.prompt, named, args.arg)
    validate(model, arguments)
    return submit_or_preview(model, arguments, args.dry_run, save_images=False)


def submit_or_preview(model: dict, arguments: dict, dry_run: bool, save_images: bool) -> int:
    if dry_run:
        print(f"[dry run] POST /{model['id']}")
        print(json.dumps(arguments, indent=2))
        return 0
    return run_job(model["id"], arguments, save_images)


def make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Explore the Higgsfield API.")
    ap.add_argument("--resume", metavar="REQUEST_ID", help="fetch status/result of an earlier job")
    sub = ap.add_subparsers(dest="cmd")

    models = sub.add_parser("models", help="list models or show one")
    models.add_argument("--type", choices=["image", "video"])
    msub = models.add_subparsers(dest="models_cmd")
    show = msub.add_parser("show", help="show a model's parameters")
    show.add_argument("model_id")

    def generation(name, default_model, help_):
        p = sub.add_parser(name, help=help_)
        p.add_argument("prompt")
        p.add_argument("--model", default=default_model)
        p.add_argument("--aspect-ratio")
        p.add_argument("--resolution")
        p.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE",
                       help="extra model-specific parameter (repeatable)")
        p.add_argument("--dry-run", action="store_true",
                       help="print the validated request without submitting")
        return p

    img = generation("image", DEFAULT_IMAGE_MODEL, "generate images")
    img.add_argument("--num-images", type=int)
    img.add_argument("--image", action="append", default=[], metavar="PATH_OR_URL",
                     help="reference image, repeatable (supported models only)")
    vid = generation("video", DEFAULT_VIDEO_MODEL, "generate a video")
    vid.add_argument("--duration", type=int)
    return ap


def main() -> int:
    ap = make_parser()
    args = ap.parse_args()
    try:
        if args.resume:
            return resume(args.resume)
        if args.cmd == "models":
            return cmd_models(args)
        if args.cmd == "image":
            return cmd_image(args)
        if args.cmd == "video":
            return cmd_video(args)
        ap.print_help()
        return 0
    except hf.CredentialsMissedError:
        print("Missing HF_KEY. Put HF_KEY=key-id:key-secret in .env.local.", file=sys.stderr)
        return 2
    except CliError as exc:
        print(exc, file=sys.stderr)
        return 1
    except Exception as exc:  # HTTP/API errors from the SDK
        print(f"Request error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
