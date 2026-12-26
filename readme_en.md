<div align="center">

<img src="./docs/public/logo_small.png" alt="" width="80" />

# FileCodeBox

**A self-hosted parcel locker for files and text.**

Send a pickup code to share a file or a note. Send a drop link to collect files from a group.

[Live demo](https://share.lanol.cn)　·　[Run with Docker](#run-with-docker)　·　[Terminal transfers](#terminal-transfers)　·　[Documentation](https://fcb-docs.aiuo.net/en/)　·　[简体中文](./readme.md)

[![Release](https://img.shields.io/github/v/release/vastsa/FileCodeBox?style=flat-square&color=111111)](https://github.com/vastsa/FileCodeBox/releases/latest)
[![Docker Pulls](https://img.shields.io/docker/pulls/lanol/filecodebox?style=flat-square&logo=docker&color=111111)](https://hub.docker.com/r/lanol/filecodebox)
[![Stars](https://img.shields.io/github/stars/vastsa/FileCodeBox?style=flat-square&logo=github&color=111111)](https://github.com/vastsa/FileCodeBox/stargazers)
[![License](https://img.shields.io/github/license/vastsa/FileCodeBox?style=flat-square&color=111111)](./LICENSE)

<br />

<img src="./.github/images/readme/banner_en.webp" alt="FileCodeBox pickup screen" width="100%" />

</div>

## What would you like to do?

| Task | Use | How it works |
| --- | --- | --- |
| Send a folder’s worth of files | **Parcel** | Share one code. Your recipient can download individual files or get everything as a ZIP. |
| Collect assignments from a class | **Collect box** | Post the drop link in the group chat. Students can submit files without seeing anyone else’s work. Keep the owner token private to close the box and download submissions. |
| Move a file between devices | **Direct P2P** | Keep both devices online. The server never stores the file. If a connection fails, switch to the locker. |
| Share a temporary note | **Expiring share** | Paste the text and set a time or pickup limit. Choose burn after reading for a single pickup. |

> **For end-to-end encrypted files, send the full link.** Your browser encrypts the file before upload. The key follows the `#` in the link, so a pickup code alone cannot unlock the file. If you set a passphrase, send it separately.

On supported phones, install FileCodeBox as a progressive web app (PWA) to send files from the share menu in your photo gallery or file manager.

## Run with Docker

```bash
docker run -d --restart unless-stopped \
  -p 12345:12345 \
  -v ./data:/app/data \
  -e APP_ENV=production \
  -e LOG_LEVEL=warning \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  --name filecodebox \
  lanol/filecodebox:2.12.0 # x-release-please-version
```

Open [localhost:12345](http://localhost:12345) and finish setup. Guest uploads are on by default. Try sending a note, then visit the same site on another device and enter the pickup code.

- **Upgrades:** Keep the directory mounted at `/app/data`. Pin a version in production. The `latest` tag tracks the newest stable release.
- **Storage:** Store files locally by default or connect [S3, OneDrive, WebDAV, or OpenDAL](https://fcb-docs.aiuo.net/en/guide/storage). Already have files on a NAS? Mount the folder read-only at `/app/data/local` as shown in the [Compose example](./docker-compose.yml). Generate codes under Local Sharing in the admin panel without uploading again.
- **Deployment:** Run one instance with one worker (`server_workers=1`). SQLite, in-process rate limits, and scheduled cleanup rely on this setup.

<details>
<summary>Missing features after an upgrade? Check the theme</summary>

New installs use the **2026** theme, with sending and pickup on one page and support for dark mode. Upgrades keep your existing theme. Set the theme directory to `themes/2026` in the admin panel to switch. The 2023 and [2024](https://github.com/vastsa/FileCodeBoxFronted) themes receive compatibility and security fixes only.

To build from source, clone [FileCodeBoxNext](https://github.com/vastsa/FileCodeBoxNext) alongside the backend. Run `pnpm install --frozen-lockfile` and `pnpm build:theme` in the frontend directory.

</details>

## Terminal transfers

Send a note with `curl`, then read it back using the returned pickup code:

```bash
base=http://localhost:12345
code=$(printf 'Hello, FileCodeBox!\n' | curl -fsS -T - "$base/upload/note.txt?format=code")
curl -fsSL "$base/raw/$code"
```

To upload a file and get a share link that expires in two hours:

```bash
curl -fsS -T ./archive.zip \
  -H 'X-FCB-Expire-Style: hour' \
  -H 'X-FCB-Expire-Value: 2' \
  'http://localhost:12345/upload/archive.zip?format=url'
```

## Integrations

| Interface | How to use it |
| --- | --- |
| [MCP 2.0](https://fcb-docs.aiuo.net/en/guide/mcp) | Add `http://localhost:12345/mcp` as a Streamable HTTP endpoint in your AI client. Share text, files, or parcels, pick up by code, or create a drop slot. Use a one-time upload ticket for large files. |
| [Webhooks](https://fcb-docs.aiuo.net/en/guide/configuration) | Notify Feishu, DingTalk, Bark, or your own service when someone creates or picks up a share. Your service can verify HMAC-SHA256 signatures. |
| [HTTP API](https://fcb-docs.aiuo.net/en/api/) | Script uploads and pickups. On `/upload/`, set `format` to `code`, `url`, `raw`, or `json` for a pickup code, share link, direct link, or JSON response. |

MCP requires no token by default. If you disable guest uploads or enable `mcp_require_token`, configure `Authorization: Bearer <admin token>` in a trusted client. Use `mcp_allow_pickup` to disable pickup separately. MCP does not decrypt end-to-end encrypted shares.

<details>
<summary>View sending and admin screenshots</summary>

| Send | Dashboard |
| --- | --- |
| ![Send screen](./.github/images/readme/send.webp) | ![Admin dashboard](./.github/images/readme/dashboard.webp) |
| **File management** | **Site settings** |
| ![File management](./.github/images/readme/files.webp) | ![System settings](./.github/images/readme/settings.webp) |

</details>

## Administration and contributions

**New in 2.12.0:** FileCodeBox validates settings when you save them. Saved storage passwords, keys, and session tokens are no longer displayed. Leave a field blank to keep its value, enter a replacement, or explicitly select clear and save to remove it. Protect your database and backups.

[Setup and upgrades](https://fcb-docs.aiuo.net/en/guide/getting-started) · [Security settings](https://fcb-docs.aiuo.net/en/guide/security) · [Changelog](./docs/en/changelog.md) · [Open an issue](https://github.com/vastsa/FileCodeBox/issues/new/choose) · [Report a security issue](./SECURITY.md)

Pull requests are welcome. FileCodeBox is licensed under [LGPL-3.0](./LICENSE). Use it only for lawful sharing. Do not upload, store, or distribute illegal, infringing, or unauthorized content. Operators are responsible for security, data compliance, and content moderation.
