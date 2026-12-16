"""Local MCP server wrapping the Higgsfield API (images only, for now).

Unlike the official Higgsfield MCP server (OAuth, bills subscription credits),
this one uses the API key in .env.local (HF_KEY) and bills the API balance.
It reuses the registry, validation, estimate and ledger code in main.py.

Run it (stdio):   uv run mcp_server.py
Register it:      claude mcp add higgsfield-api -- uv run --project <repo> <repo>/mcp_server.py

Spend safety: a generation is refused, before anything is submitted, unless the
estimate is a known USD total at or below BOTH the call's max_cost and the
server-wide cap HIGGSFIELD_MAX_COST_USD (default 1.00). The cap is read from
the server's environment, so a tool call cannot raise it.

stdout is the MCP protocol channel here, so nothing in this module (or any
main.py helper it calls) may print to it.
"""

import contextlib
import io
import os
import sys
import time
from argparse import Namespace
from pathlib import Path

# main.py uses cwd-relative paths (.env.local, output/); pin cwd to the repo
# before importing it, whatever directory the MCP client launched us from.
os.chdir(Path(__file__).resolve().parent)

import higgsfield_client as hf  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

import main as cli  # noqa: E402

mcp = FastMCP("higgsfield-api")

DEFAULT_SERVER_CAP_USD = 1.00
WAIT_SECONDS = 90   # how long generate_image waits before handing back a request_id
POLL_SECONDS = 2


def server_cap() -> float:
    raw = os.environ.get("HIGGSFIELD_MAX_COST_USD")
    if raw is None:
        return DEFAULT_SERVER_CAP_USD
    try:
        cap = float(raw)
    except ValueError:
        raise ToolError(f"HIGGSFIELD_MAX_COST_USD={raw!r} is not a number; refusing to generate.")
    if cap < 0:
        raise ToolError("HIGGSFIELD_MAX_COST_USD must not be negative.")
    return cap


@contextlib.contextmanager
def guarded():
    """Turn the CLI's exceptions into clean tool errors; keep stdout clean."""
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    except ToolError:
        raise
    except hf.CredentialsMissedError:
        raise ToolError("Missing HF_KEY. Put HF_KEY=key-id:key-secret in .env.local.") from None
    except hf.InsufficientCreditsError:
        raise ToolError("Insufficient API balance. Top up at the Higgsfield console.") from None
    except cli.CliError as exc:
        raise ToolError(str(exc)) from None
    except Exception as exc:  # SDK/HTTP errors
        raise ToolError(f"Request error: {type(exc).__name__}: {exc}") from None


def image_args(model, prompt, aspect_ratio, resolution, num_images, images, extra) -> Namespace:
    return Namespace(
        model=model, prompt=prompt, aspect_ratio=aspect_ratio, resolution=resolution,
        num_images=num_images, image=images or [],
        arg=[f"{k}={v}" for k, v in (extra or {}).items()],
    )


def describe_model(m: dict, full: bool) -> dict:
    out = {"id": m["id"], "name": m["name"], "type": m["type"],
           "resolutions": cli.allowed(m, "resolution"),
           "aspect_ratios": cli.allowed(m, "aspect_ratio"),
           "accepts_reference_images": bool(m.get("image_param"))}
    if full:
        out["docs_url"] = m["docs_url"]
        out["params"] = m["params"]
    return out


def result_payload(result: dict, request_id: str) -> dict:
    """Summarise a finished job, downloading images to output/<request_id>/."""
    status = result.get("status")
    payload = {"request_id": request_id, "status": status}
    if status != "completed":
        payload["note"] = "No output generated; only completed requests are charged."
        return payload
    urls, _ = cli.collect_urls(result)
    if not urls:
        payload["note"] = "Completed but no image URL was returned."
        return payload
    payload["image_urls"] = urls
    payload["saved_files"] = [str(p.resolve()) for p in cli.download(urls, request_id)]
    return payload


@mcp.tool()
def list_models() -> list[dict]:
    """List the image models in the local registry (id, resolutions, aspect ratios)."""
    return [describe_model(m, full=False) for m in cli.load_registry() if m["type"] == "image"]


@mcp.tool()
def show_model(model_id: str) -> dict:
    """Show one image model's full parameter list and constraints."""
    with guarded():
        return describe_model(cli.find_model(model_id, "image"), full=True)


@mcp.tool()
def estimate_cost(
    prompt: str,
    model: str = cli.DEFAULT_IMAGE_MODEL,
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    num_images: int | None = None,
    extra: dict | None = None,
) -> dict:
    """Estimate an image generation's cost in USD. Submits nothing and is free."""
    with guarded():
        m, arguments = cli.prepare_image(
            image_args(model, prompt, aspect_ratio, resolution, num_images, None, extra), offline=True)
        est = cli.estimate(m["id"], arguments)
        return {"model": m["id"], "estimate": est, "summary": cli.format_estimate(est),
                "server_cap_usd": server_cap()}


@mcp.tool()
def generate_image(
    prompt: str,
    max_cost: float,
    model: str = cli.DEFAULT_IMAGE_MODEL,
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    num_images: int | None = None,
    images: list[str] | None = None,
    extra: dict | None = None,
) -> dict:
    """Generate images (spends API balance). Refused if the estimate exceeds max_cost
    (USD) or the server-wide cap. Files are saved under output/<request_id>/.
    If the job outlives the wait window, returns its request_id; poll get_result.
    `images` are reference image URLs or paths relative to the repo; `extra` holds
    model-specific parameters.
    """
    with guarded():
        if max_cost <= 0:
            raise ToolError("max_cost must be a positive USD amount.")
        limit = min(max_cost, server_cap())
        m, arguments = cli.prepare_image(
            image_args(model, prompt, aspect_ratio, resolution, num_images, images, extra), offline=True)

        # Check cost on the offline arguments, so no file is uploaded for a refused job.
        est = cli.estimate(m["id"], arguments)
        if "usd" not in est:
            raise ToolError("Refusing: this model reports rates, not a total, so the cost cap "
                            f"cannot be verified. Pricing: {est.get('pricing_description')}")
        usd = float(est["usd"])
        if usd > limit:
            raise ToolError(f"Estimate ${usd:.4f} exceeds the limit ${limit:.4f} "
                            f"(max_cost ${max_cost:.4f}, server cap ${server_cap():.4f}); "
                            "nothing was submitted.")

        if images:  # now safe to upload local files
            m, arguments = cli.prepare_image(
                image_args(model, prompt, aspect_ratio, resolution, num_images, images, extra), offline=False)

        controller = hf.submit(m["id"], arguments=arguments)
        request_id = controller.request_id
        cli.ledger("submitted", request_id=request_id, model=m["id"], estimate_usd=usd, via="mcp")

        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline:
            if type(hf.status(request_id)).__name__ not in ("Queued", "InProgress"):
                break
            time.sleep(POLL_SECONDS)
        else:
            return {"request_id": request_id, "status": "pending", "estimate_usd": usd,
                    "note": f"Still running after {WAIT_SECONDS}s. Call get_result with this request_id."}

        result = hf.result(request_id)
        cli.ledger("finished", request_id=request_id, model=m["id"],
                   status=result.get("status"), estimate_usd=usd, via="mcp")
        return {**result_payload(result, request_id), "estimate_usd": usd}


@mcp.tool()
def get_result(request_id: str) -> dict:
    """Fetch a job by request_id (for jobs that were still running); downloads images when done."""
    with guarded():
        state = type(hf.status(request_id)).__name__
        if state in ("Queued", "InProgress"):
            return {"request_id": request_id, "status": state.lower(), "note": "Not finished yet."}
        result = hf.result(request_id)
        cli.ledger("finished", request_id=request_id, status=result.get("status"), via="mcp")
        return result_payload(result, request_id)


@mcp.tool()
def usage(days: int = 7, models: list[str] | None = None) -> str:
    """Spend by day and model over the last `days` (1-31). Covers everything made with this API key."""
    buf = io.StringIO()
    with guarded(), contextlib.redirect_stdout(buf):
        cli.cmd_usage(Namespace(days=days, model=models or []))
    return buf.getvalue()


if __name__ == "__main__":
    mcp.run()
