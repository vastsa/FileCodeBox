# MCP 2.0 Integration

FileCodeBox exposes a **Model Context Protocol (MCP) 2.0** endpoint over Streamable HTTP so compatible AI clients can share text and files, bundle multi-file parcels, retrieve codes, open reverse drop slots, and mint one-time streaming upload tickets.

## Connection

Add a remote HTTP server in your MCP client:

- **Transport**: Streamable HTTP
- **Server URL**: `http://<FileCodeBox host>:12345/mcp`
- **Authentication**: no token required by default

For a local instance, use `http://localhost:12345/mcp`. If guest uploads are disabled or `mcp_require_token` is enabled in admin settings, configure `Authorization: Bearer <admin token>` in the client. Never commit tokens to public configs or source control.

## Available tools (7)

| Tool | Purpose | Key parameters |
|------|---------|----------------|
| `share_text` | Create a text share | Required `text`; optional `expire_value`, `expire_style` |
| `share_file` | Upload a Base64-encoded file | Required `filename`, `content_base64`; optional `content_type`, `expire_value`, `expire_style` |
| `share_parcel` | Bundle multiple texts or files under one pickup code | Required `items[]` (each with `filename` plus `text` or `content_base64`); optional `title`, `note`, `expire_value`, `expire_style` |
| `pickup_code` | Read text, file info/preview, or parcel manifest (controlled by `mcp_allow_pickup`; does not decrypt E2EE shares) | Required `code`; optional `max_text_chars` (256–100000), `include_binary_base64` |
| `create_drop_slot` | Create a reverse collect box so users can drop files/logs for the agent | Required `title`; optional `description`, `max_files` (1–50), `expire_minutes` (1–10080), `allowed_exts` |
| `check_drop_slot` | Inspect submitted items, with optional long-polling up to 30s | Required `manage_token`; optional `wait_seconds` (0–30), `max_text_chars` |
| `create_upload_ticket` | Issue a one-time streaming upload ticket and `curl -T` command (no Base64, no admin token exposure) | Required `filename`; optional `expire_value`, `expire_style` |

`expire_style` accepts `day`, `hour`, `minute`, `forever`, or `count`; `expire_value` must be greater than zero.

### Two-step ticket upload for large files

When an agent needs to upload a large file from a local shell or container, call `create_upload_ticket` first and stream the file with `curl -T`:

```bash
curl -T ./large-archive.tar.gz "http://localhost:12345/mcp/upload/<ticket>"
```

The ticket expires immediately after one successful upload or timeout, avoiding exposing the admin token to shell environments.

## Security and limits

- `mcp_require_token` (default `0`): require an admin Bearer token on all MCP requests.
- `mcp_allow_pickup` (default `1`): allow AI clients to call `pickup_code`; disable for write-only setups.
- All uploads honor the guest-upload switch, file-size and file-type limits, and rate limits.
- End-to-end encrypted (E2EE) shares never send keys to the server; `pickup_code` cannot decrypt them server-side.

Use HTTPS for public deployments and keep the admin token secure.
