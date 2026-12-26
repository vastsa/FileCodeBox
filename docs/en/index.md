---
layout: home

hero:
  name: "FileCodeBox"
  text: "Share files like picking up a package"
  tagline: A lightweight, modern, self-hosted service for files and text
  image:
    src: /logo_small.png
    alt: FileCodeBox
  actions:
    - theme: brand
      text: Get Started
      link: /en/guide/getting-started
    - theme: alt
      text: Live Demo
      link: https://share.lanol.cn
    - theme: alt
      text: Deployment Guide
      link: /en/guide/getting-started#docker-deployment-recommended

features:
  - icon: 01
    title: Instant share & parcels
    details: Unified file and text sharing with chunked resume, multi-file parcels, and streaming ZIP
  - icon: 02
    title: Zero-knowledge E2EE & burn
    details: Browser-side AES-256-GCM encryption with keys kept in URL # fragment and instant burn
  - icon: 03
    title: Reverse collect boxes
    details: Write-isolated drop codes so submitters cannot see each other’s files
  - icon: 04
    title: Hybrid P2P & PWA share
    details: WebRTC direct transfer with one-click locker fallback and PWA Web Share Target
  - icon: 05
    title: CLI & MCP 2.0
    details: Native curl -T / /raw/ endpoints, SSRF-hardened webhooks, and 7-tool bidirectional MCP 2.0
  - icon: 06
    title: Own your data
    details: Local, S3, OneDrive, WebDAV, and OpenDAL storage under your control
---

## Start in 30 seconds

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

Open `http://localhost:12345` and complete the first-run setup.

<div class="doc-paths">
  <a class="doc-path" href="/en/guide/getting-started">
    <span>Get started</span>
    <strong>Deploy, initialize, and upgrade</strong>
    <small>Run FileCodeBox from a clean server →</small>
  </a>
  <a class="doc-path" href="/en/guide/storage">
    <span>Operate</span>
    <strong>Storage, configuration, and security</strong>
    <small>Choose production-ready storage and protection →</small>
  </a>
  <a class="doc-path" href="/en/api/">
    <span>Integrate</span>
    <strong>API and upload workflows</strong>
    <small>Build on sharing, chunked uploads, and administration →</small>
  </a>
</div>

## Interface preview

<p align="center">
  <img src="/screenshots/retrieve.webp" alt="Retrieve files" width="860" />
</p>

<p align="center">
  <img src="/screenshots/send.webp" alt="Send files" width="48%" />
  &nbsp;
  <img src="/screenshots/dashboard.webp" alt="Admin dashboard" width="48%" />
</p>

<table>
<tr>
<td width="33%"><img src="/screenshots/login.webp" alt="Admin login" /></td>
<td width="33%"><img src="/screenshots/files.webp" alt="File management" /></td>
<td width="33%"><img src="/screenshots/settings.webp" alt="System settings" /></td>
</tr>
</table>

::: warning Responsible use
Use FileCodeBox only for lawful file and text sharing. Operators are responsible for deployment security, data compliance, and content moderation.
:::
