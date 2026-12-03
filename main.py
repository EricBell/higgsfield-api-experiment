"""Small CLI for exploring the Higgsfield API.

  main.py models [--type image|video]      list models in the local registry
  main.py models show <id>                 parameters/constraints of one model
  main.py image "<prompt>" [options]       generate images, download to output/
  main.py video "<prompt>" [options]       generate a video, print its URL
  main.py --resume <request_id>            fetch a job from a fresh process
  main.py cost image|video "<prompt>"      estimate cost, submit nothing
  main.py usage [--days N] [--model ID]    spend by day and model

The API has no model-list endpoint, so models.json is a curated registry built
from the per-model pages on docs.higgsfield.ai. Arguments are validated against
it locally, before anything is submitted (and before any credits are spent).

image/video print a cost estimate before submitting (--no-estimate to skip,
--max-cost USD to refuse expensive runs). Submitted jobs are logged to
output/ledger.jsonl because the API reports no per-request cost.

Credentials: HF_KEY="key-id:key-secret" in .env.local (never printed).
Exit codes: 0 ok, 1 error / job not completed / bad arguments, 2 missing HF_KEY.
"""

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import higgsfield_client as hf
from dotenv import load_dotenv
from higgsfield_client.auth import get_credential_key

load_dotenv(".env.local")

REGISTRY_PATH = Path(__file__).with_name("models.json")
OUTPUT_DIR = Path("output")
LEDGER_PATH = OUTPUT_DIR / "ledger.jsonl"
API_BASE = "https://api.higgsfield.ai"
DEFAULT_IMAGE_MODEL = "higgsfield-ai/soul/v2/standard"
DEFAULT_VIDEO_MODEL = "bytedance/seedance-2.5/text-to-video"
# Today's video defaults (kept from the original script).
VIDEO_DEFAULTS = {"duration": 5, "resolution": "720p", "aspect_ratio": "16:9"}


class CliError(Exception):
    """A user-facing error: printed to stderr, exit code 1."""


class ApiError(CliError):
    """An HTTP/network failure on a direct (non-SDK) API call."""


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
# Direct API calls: cost estimates, usage, ledger
# (the SDK has no methods for these)
# --------------------------------------------------------------------------

def api_call(method: str, path: str, body: dict | None = None) -> dict:
    """Authenticated JSON call. Raises CredentialsMissedError without a key."""
    headers = {"Authorization": f"Key {get_credential_key()}", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API_BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise ApiError(f"HTTP {exc.code} from {method} {path}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise ApiError(f"{method} {path} failed: {exc}") from exc


def estimate(model_id: str, arguments: dict) -> dict:
    """POST /estimate/<model-id>: free, same body as the generation request."""
    result = api_call("POST", f"/estimate/{model_id}", arguments)
    if "usd" in result:
        try:
            float(result["usd"])
        except (TypeError, ValueError):
            raise ApiError(f"Estimate response had an unusable 'usd' value: {result}")
    elif not result.get("pricing_description"):
        raise ApiError(f"Estimate response had neither 'usd' nor a pricing description: {result}")
    return result


def format_estimate(est: dict) -> str:
    # Some models (e.g. video) return per-unit rates as text instead of a total.
    if "usd" not in est:
        return f"no total available. Pricing: {est['pricing_description']}"
    text = f"${float(est['usd']):.4f}"
    if est.get("credits") is not None:
        text += f" ({est['credits']} credits)"
    if est.get("discount"):
        text += f", discount: {est['discount']}"
    return text


def check_cost(model: dict, arguments: dict, no_estimate: bool, max_cost: float | None):
    """Print the estimate and enforce --max-cost. Returns estimated USD or None."""
    if no_estimate:
        return None
    try:
        est = estimate(model["id"], arguments)
    except ApiError as exc:
        if max_cost is not None:
            raise CliError(f"Cannot verify --max-cost because the estimate failed: {exc}")
        print(f"Warning: no cost estimate available ({exc})", file=sys.stderr)
        return None
    print(f"Estimated cost: {format_estimate(est)}")
    if "usd" not in est:
        if max_cost is not None:
            raise CliError("Cannot verify --max-cost: this model reports rates, not a total. "
                           "Compute the cost from the rates above or drop --max-cost.")
        return None
    usd = float(est["usd"])
    if max_cost is not None and usd > max_cost:
        raise CliError(f"Estimate ${usd:.4f} exceeds --max-cost ${max_cost:.4f}; nothing was submitted.")
    return usd


def ledger(event: str, **fields) -> None:
    """Append one JSON line to output/ledger.jsonl (best effort, never fatal)."""
    entry = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **fields}
    try:
        LEDGER_PATH.parent.mkdir(exist_ok=True)
        with open(LEDGER_PATH, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError as exc:
        print(f"Warning: could not write {LEDGER_PATH}: {exc}", file=sys.stderr)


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


def run_job(model_id: str, arguments: dict, save_images: bool, estimate_usd: float | None = None) -> int:
    controller = hf.submit(model_id, arguments=arguments)
    request_id = controller.request_id
    print(f"Submitted. request_id={request_id}")
    ledger("submitted", request_id=request_id, model=model_id, estimate_usd=estimate_usd)
    last = None
    for status in controller.poll_request_status():
        name = type(status).__name__
        if name != last:
            print(f"Status: {name}")
            last = name
    result = controller.get()
    # Only completed requests are charged; failed/nsfw/canceled are not.
    ledger("finished", request_id=request_id, model=model_id,
           status=result.get("status"), estimate_usd=estimate_usd)
    return finish(result, request_id, save_images)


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


def prepare_image(args, offline: bool) -> tuple[dict, dict]:
    """Build and validate image arguments. offline=True never uploads local files."""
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
        attach_images(model, arguments, args.image, offline)
    validate(model, arguments)  # after images are attached: some models require them
    return model, arguments


def prepare_video(args, offline: bool) -> tuple[dict, dict]:
    model = find_model(args.model, "video")
    named = {
        "duration": args.duration if args.duration is not None else VIDEO_DEFAULTS["duration"],
        "resolution": args.resolution or VIDEO_DEFAULTS["resolution"],
        "aspect_ratio": args.aspect_ratio or VIDEO_DEFAULTS["aspect_ratio"],
    }
    arguments = assemble_arguments(model, args.prompt, named, args.arg)
    validate(model, arguments)
    return model, arguments


def cmd_image(args) -> int:
    model, arguments = prepare_image(args, offline=args.dry_run)
    return submit_or_preview(model, arguments, args, save_images=True)


def cmd_video(args) -> int:
    model, arguments = prepare_video(args, offline=args.dry_run)
    return submit_or_preview(model, arguments, args, save_images=False)


def submit_or_preview(model: dict, arguments: dict, args, save_images: bool) -> int:
    if args.dry_run:  # fully offline: no estimate, no credentials
        print(f"[dry run] POST /{model['id']}")
        print(json.dumps(arguments, indent=2))
        return 0
    estimate_usd = check_cost(model, arguments, args.no_estimate, args.max_cost)
    return run_job(model["id"], arguments, save_images, estimate_usd)


def cmd_cost(args) -> int:
    prepare = prepare_image if args.cost_kind == "image" else prepare_video
    # offline=True: local --image files are not uploaded just to get an estimate.
    model, arguments = prepare(args, offline=True)
    est = estimate(model["id"], arguments)
    print(f"{model['id']}: {format_estimate(est)}")
    print("Estimate only; nothing was submitted. Actual charges can differ slightly.")
    return 0


def cmd_usage(args) -> int:
    if not 1 <= args.days <= 31:
        raise CliError("--days must be between 1 and 31.")
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    start = end - timedelta(days=args.days)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    buckets, page = [], 1
    while page <= 50:
        query = [("start", start.strftime(fmt)), ("end", end.strftime(fmt)),
                 ("timeframe", "day"), ("page", page), ("limit", 100)]
        query += [("model", m) for m in args.model]
        resp = api_call("GET", "/models/usage?" + urllib.parse.urlencode(query))
        got = resp.get("time_series") or []
        buckets += got
        if not got or len(buckets) >= resp.get("total", 0):
            break
        page += 1

    rows, total = [], Decimal(0)
    for bucket in sorted(buckets, key=lambda b: b["bucket"]):
        for r in bucket.get("results", []):
            cost = Decimal(r["cost"])
            total += cost
            rows.append((bucket["bucket"][:10], r["model"], r["quantity"], r["unit_price"], cost))
    if not rows:
        print(f"No completed generations in the last {args.days} day(s).")
        return 0
    print(f"{'DAY':10} {'MODEL':40} {'QTY':>4} {'UNIT USD':>9} {'COST USD':>9}")
    for day, model_id, qty, unit, cost in rows:
        print(f"{day:10} {model_id:40} {qty:>4} {unit:>9} {cost:>9.4f}")
    print(f"{'TOTAL':10} {'':40} {'':>4} {'':>9} {total:>9.4f}")
    print("\nUsage analytics is not a billing record: it can lag and may omit requests."
          "\nIt covers everything made with this API key, not just this tool.")
    return 0


def make_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Explore the Higgsfield API.")
    ap.add_argument("--resume", metavar="REQUEST_ID", help="fetch status/result of an earlier job")
    sub = ap.add_subparsers(dest="cmd")

    models = sub.add_parser("models", help="list models or show one")
    models.add_argument("--type", choices=["image", "video"])
    msub = models.add_subparsers(dest="models_cmd")
    show = msub.add_parser("show", help="show a model's parameters")
    show.add_argument("model_id")

    def add_common(p, default_model):
        p.add_argument("prompt")
        p.add_argument("--model", default=default_model)
        p.add_argument("--aspect-ratio")
        p.add_argument("--resolution")
        p.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE",
                       help="extra model-specific parameter (repeatable)")

    def add_image_options(p):
        p.add_argument("--num-images", type=int)
        p.add_argument("--image", action="append", default=[], metavar="PATH_OR_URL",
                       help="reference image, repeatable (supported models only)")

    def add_video_options(p):
        p.add_argument("--duration", type=int)

    def add_submit_options(p):
        p.add_argument("--dry-run", action="store_true",
                       help="print the validated request without submitting (fully offline)")
        guard = p.add_mutually_exclusive_group()
        guard.add_argument("--no-estimate", action="store_true", help="skip the cost estimate")
        guard.add_argument("--max-cost", type=float, metavar="USD",
                           help="abort before submitting if the estimate exceeds this")

    kinds = (("image", DEFAULT_IMAGE_MODEL, add_image_options),
             ("video", DEFAULT_VIDEO_MODEL, add_video_options))
    for name, default_model, add_options in kinds:
        p = sub.add_parser(name, help=f"generate {'images' if name == 'image' else 'a video'}")
        add_common(p, default_model)
        add_options(p)
        add_submit_options(p)

    cost = sub.add_parser("cost", help="estimate a generation's cost without submitting")
    csub = cost.add_subparsers(dest="cost_kind", required=True)
    for name, default_model, add_options in kinds:
        p = csub.add_parser(name)
        add_common(p, default_model)
        add_options(p)

    usage = sub.add_parser("usage", help="spend by day and model (not a billing record)")
    usage.add_argument("--days", type=int, default=7, help="1-31, including today (default 7)")
    usage.add_argument("--model", action="append", default=[], help="filter by model id (repeatable)")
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
        if args.cmd == "cost":
            return cmd_cost(args)
        if args.cmd == "usage":
            return cmd_usage(args)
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
