import sys

import higgsfield_client
from dotenv import load_dotenv

# Loads HF_KEY ("key-id:key-secret") from .env.local into the environment.
# The SDK reads it from there; the value is never printed.
load_dotenv(".env.local")

MODEL = "bytedance/seedance-2.5/text-to-video"


def main() -> int:
    try:
        result = higgsfield_client.subscribe(
            MODEL,
            arguments={
                "prompt": "A cinematic scene at sunset",
                "duration": 5,
                "resolution": "720p",
                "aspect_ratio": "16:9",
            },
            on_enqueue=lambda rid: print(f"Enqueued request {rid}"),
            on_queue_update=lambda s: print(f"Status: {type(s).__name__}"),
        )
    except higgsfield_client.CredentialsMissedError:
        print("Missing HF_KEY. Put HF_KEY=key-id:key-secret in .env.local.", file=sys.stderr)
        return 2
    except Exception as exc:  # HTTP/API errors from the SDK
        print(f"Request error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    status = result.get("status")
    if status != "completed":
        # failed, nsfw (moderated), canceled, or anything unexpected
        print(f"No video generated. Final status: {status!r}", file=sys.stderr)
        return 1

    url = (result.get("video") or {}).get("url")
    if not url:
        print("Status was completed but no video URL was returned.", file=sys.stderr)
        return 1

    print(f"Video URL: {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
