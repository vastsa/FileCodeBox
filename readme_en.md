<div align="center">

<img src="./docs/public/logo_small.png" alt="FileCodeBox" width="96" />

# FileCodeBox

### Share files like picking up a package

A lightweight, modern, self-hosted file sharing service. No account required—upload, share the passcode, and retrieve.

[Live Demo](https://share.lanol.cn)　·　[Documentation](https://fcb-docs.aiuo.net/en/)　·　[简体中文](./readme.md)

[![Release](https://img.shields.io/github/v/release/vastsa/FileCodeBox?style=flat-square&color=111111)](https://github.com/vastsa/FileCodeBox/releases/latest)
[![Docker Pulls](https://img.shields.io/docker/pulls/lanol/filecodebox?style=flat-square&logo=docker&color=111111)](https://hub.docker.com/r/lanol/filecodebox)
[![Stars](https://img.shields.io/github/stars/vastsa/FileCodeBox?style=flat-square&logo=github&color=111111)](https://github.com/vastsa/FileCodeBox/stargazers)
[![License](https://img.shields.io/github/license/vastsa/FileCodeBox?style=flat-square&color=111111)](./LICENSE)

<br />

<img src="./.github/images/readme/banner_en.webp" alt="FileCodeBox" width="100%" />

</div>

## Default 2026 theme (master branch)

New installations use **2026**, with pickup and sending on one page and support for dark mode. Upgrades keep the saved theme. To switch, set the theme directory to `themes/2026` in the admin panel. The image still bundles **2023** and **2024**, which are now frozen in maintenance mode (compatibility and security fixes only); all new features land in **2026** (`FileCodeBoxNext`).

Edit text or links under **Admin → Settings → Site → Footer**. Clear the field to restore the [FileCodeBox repository](https://github.com/vastsa/FileCodeBox) link. Theme assets support isolated paths (`/themes/<name>/assets/*`, with `/assets/*` retained for legacy theme compatibility). For source installs, clone [FileCodeBoxNext](https://github.com/vastsa/FileCodeBoxNext) alongside the backend and run `pnpm install --frozen-lockfile` and `pnpm build:theme` in the frontend directory.

> **Deployment note**: FileCodeBox is explicitly designed as a **single-worker async service** (`server_workers` is fixed to `1`, matching SQLite WAL, in-process rate limiting, and built-in cleanup tasks). Multi-replica deployments require an external database and shared rate-limit store.

## Start with one command

```bash
docker run -d --restart unless-stopped \
  -p 12345:12345 \
  -v ./data:/app/data \
  -e APP_ENV=production \
  -e LOG_LEVEL=warning \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  --name filecodebox \
  lanol/filecodebox:2.10.3 # x-release-please-version
```

Open `http://localhost:12345` and complete first-run setup. Pin a version in production; `latest` tracks the newest stable release.
## CLI quick transfer

Upload and fetch straight from your terminal with `curl`:

```bash
# Upload a file (returns pickup code; supports ?format=code|url|raw|json)
curl -T ./archive.zip http://localhost:12345/upload/archive.zip

# Pipe text with optional expiry headers
echo "hello locker" | curl -T - \
  -H "X-FCB-Expire-Style: hour" \
  -H "X-FCB-Expire-Value: 2" \
  http://localhost:12345/upload/note.txt

# Fetch raw file or text
curl -fsSL http://localhost:12345/raw/<code>
```

## MCP 2.0 for AI clients

FileCodeBox supports **MCP 2.0 (Streamable HTTP)** at `http://<your-server>:12345/mcp` (or `http://localhost:12345/mcp` locally), with no token required by default. It exposes 7 bidirectional tools:

- **Share**: `share_text`, `share_file`, `share_parcel` (multi-file/text bundle), `create_upload_ticket` (issues a one-time `PUT /mcp/upload/{ticket}` streaming URL — no Base64, no admin token exposure)
- **Pickup & Collect**: `pickup_code` (controlled by `mcp_allow_pickup`; does not decrypt E2EE shares), `create_drop_slot` (reverse collect box), `check_drop_slot` (supports up to 30s long-polling)

If guest uploads are disabled or `mcp_require_token` is enabled, configure `Authorization: Bearer <admin token>` in the client. See the [MCP integration guide](https://fcb-docs.aiuo.net/en/guide/mcp).

## Simple, yet capable

<table>
<tr>
<td width="33%" valign="top"><b>Instant share & parcels</b><br /><sub>Files and text in one flow with drag, paste, chunked resume, native multi-file parcels, and streaming ZIP downloads.</sub></td>
<td width="33%" valign="top"><b>Zero-knowledge E2EE & burn</b><br /><sub>Browser-side AES-256-GCM framed encryption (optional PBKDF2 passphrase) with keys kept in the URL <code>#</code> fragment; burn-after-read deletes immediately.</sub></td>
<td width="33%" valign="top"><b>Reverse collect boxes</b><br /><sub>Write-isolated drop codes and links so submitters cannot see each other’s files; manage, close, or download ZIP via an owner token.</sub></td>
</tr>
<tr>
<td width="33%" valign="top"><b>Hybrid P2P & PWA share</b><br /><sub>WebRTC direct transfer with zero server storage and one-click fallback to the locker, plus PWA Web Share Target integration.</sub></td>
<td width="33%" valign="top"><b>CLI & hardened webhooks</b><br /><sub>Native <code>curl -T</code> and <code>/raw/</code> endpoints; Feishu, DingTalk, Bark, and HMAC-SHA256 webhooks with SSRF protection.</sub></td>
<td width="33%" valign="top"><b>Own your data</b><br /><sub>Local, S3, OneDrive, WebDAV, and OpenDAL storage on infrastructure you control.</sub></td>
</tr>
</table>

## From sharing to administration

<table>
<tr>
<td width="50%"><img src="./.github/images/readme/send.webp" alt="File sharing screen" /></td>
<td width="50%"><img src="./.github/images/readme/dashboard.webp" alt="Admin dashboard" /></td>
</tr>
</table>

<table>
<tr>
<td width="33%"><img src="./.github/images/readme/login.webp" alt="Admin login" /></td>
<td width="33%"><img src="./.github/images/readme/files.webp" alt="File management" /></td>
<td width="33%"><img src="./.github/images/readme/settings.webp" alt="System settings" /></td>
</tr>
</table>

<div align="center">

`FastAPI`　`Vue 3`　`SQLite`　`Docker`　`Web Crypto`　`WebRTC`　`MCP 2.0`　`S3`　`WebDAV`　`Dark Mode`

</div>

## Learn more

- [Getting started](https://fcb-docs.aiuo.net/en/guide/getting-started) · deployment, setup, and upgrades
- [Storage](https://fcb-docs.aiuo.net/en/guide/storage) · local and object storage
- [Security](https://fcb-docs.aiuo.net/en/guide/security) · rate limits, sessions, and access protection
- [API reference](https://fcb-docs.aiuo.net/en/api/) · upload, retrieval, and administration
- [Default 2026 theme](https://github.com/vastsa/FileCodeBoxNext) · [2024 theme](https://github.com/vastsa/FileCodeBoxFronted)

## Contributing

[Issues](https://github.com/vastsa/FileCodeBox/issues/new/choose) and pull requests are welcome. FileCodeBox is released under [LGPL-3.0](./LICENSE).

## Disclaimer

Use FileCodeBox only for lawful file and text sharing. Do not upload, store, or distribute illegal, infringing, or unauthorized content. Operators are responsible for deployment security, data compliance, and content moderation.

<div align="center">

**If FileCodeBox helps you, consider leaving a Star.**

</div>
