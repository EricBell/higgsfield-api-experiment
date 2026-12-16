# higgsfield-api-experiement

Experiments with the Higgsfield API. `main.py` is a CLI (see its docstring); `mcp_server.py` exposes the same code to Claude as MCP tools.

## MCP server (API-key billing)

`mcp_server.py` is a local stdio MCP server built on FastMCP (`mcp` 1.x). It signs in with the `HF_KEY` API key in `.env.local`, so generations bill your **API balance**, not subscription credits. The official Higgsfield MCP server (`mcp.higgsfield.ai`) does the opposite: OAuth login, subscription credits.

Register it with Claude Code:

```
claude mcp add higgsfield-api -- uv run --project /path/to/higgsfield-api-experiement /path/to/higgsfield-api-experiement/mcp_server.py
```

Tools (images only for now): `list_models`, `show_model`, `estimate_cost`, `generate_image`, `get_result`, `usage`.

Spend safety:

- `generate_image` requires `max_cost` (USD). It estimates first and refuses to submit if the estimate is over `max_cost`, over the server-wide cap, or not a known USD total.
- The server-wide cap is the `HIGGSFIELD_MAX_COST_USD` env var, default `1.00`. Tool calls cannot raise it. To change it: `claude mcp add -e HIGGSFIELD_MAX_COST_USD=0.25 higgsfield-api -- ...`
- Submissions are logged to `output/ledger.jsonl` (tagged `"via": "mcp"`). Images are saved to `output/<request_id>/`.
- A job still running after 90 s returns its `request_id`; call `get_result` to finish it.
- Local reference-image paths are resolved from the repo directory.
