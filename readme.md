<div align="center">

<img src="./docs/public/logo_small.png" alt="" width="80" />

# FileCodeBox

**像取快递一样取文件。**

一个自托管的文件中转站。寄出文件或文字，把取件码告诉对方；要向多人收资料，就发一个投递链接。

[在线体验](https://share.lanol.cn)　·　[Docker 部署](#docker-部署)　·　[终端快传](#终端快传)　·　[使用文档](https://fcb-docs.aiuo.net/)　·　[English](./readme_en.md)

[![Release](https://img.shields.io/github/v/release/vastsa/FileCodeBox?style=flat-square&color=111111)](https://github.com/vastsa/FileCodeBox/releases/latest)
[![Docker Pulls](https://img.shields.io/docker/pulls/lanol/filecodebox?style=flat-square&logo=docker&color=111111)](https://hub.docker.com/r/lanol/filecodebox)
[![Stars](https://img.shields.io/github/stars/vastsa/FileCodeBox?style=flat-square&logo=github&color=111111)](https://github.com/vastsa/FileCodeBox/stargazers)
[![License](https://img.shields.io/github/license/vastsa/FileCodeBox?style=flat-square&color=111111)](./LICENSE)

<br />

<img src="./.github/images/readme/banner_zh.webp" alt="FileCodeBox 取件界面" width="100%" />

</div>

## 这次想怎么传？

| 场景 | 选择 | 怎么用 |
| --- | --- | --- |
| 给同事发一组文件 | **包裹** | 多个文件共用一个取件码，对方可以按需下载，也可以打包成 ZIP。 |
| 向全班收作业 | **收件箱** | 把投递链接发到群里，每个人只能提交，看不到别人的文件。自己保管管理凭证，收齐后封箱下载。 |
| 在两台设备间传文件 | **P2P 直传** | 双方同时在线，文件不写入服务器存储。连不上时可改用存柜。 |
| 临时分享一段文字 | **限时分享** | 粘贴文字，设置有效期或取件次数。只想让对方取一次，可选阅后即焚。 |

> **分享私密文件时，请发送完整链接。** 开启端到端加密后，浏览器会在上传前加密文件。密钥在链接的 `#` 后面，仅凭取件码无法解密。如果还设置了暗语，建议通过另一种渠道告知对方。

手机上，在支持系统分享的浏览器中安装 FileCodeBox（PWA），就能从相册或文件管理器的分享菜单直接寄件。

## Docker 部署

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

打开 [localhost:12345](http://localhost:12345) 完成初始化。在默认设置下，访客无需注册即可寄件。试着粘贴一段文字寄出，再用另一台设备访问同一站点，输入取件码。

- **升级**：保留挂载到 `/app/data` 的目录。生产环境建议固定镜像版本，`latest` 跟随最新正式版。
- **存储**：默认保存在本地，也可接入 [S3、OneDrive、WebDAV 或 OpenDAL](https://fcb-docs.aiuo.net/guide/storage)。已有 NAS 文件？参考 [Compose 示例](./docker-compose.yml)，把目录只读挂载到 `/app/data/local`，在后台「本地分享」直接生成取件码。
- **运行方式**：请使用单实例、单 worker（`server_workers=1`）。SQLite、进程内限流和定时清理任务依赖这一部署方式。

<details>
<summary>升级后找不到新功能？检查主题设置</summary>

新安装默认使用 **2026** 主题，寄件和取件在同一页，支持深色模式。升级会保留原主题，在后台将主题目录改为 `themes/2026` 即可切换。2023 和 [2024](https://github.com/vastsa/FileCodeBoxFronted) 主题仅接收兼容性与安全修复。

从源码构建时，将 [FileCodeBoxNext](https://github.com/vastsa/FileCodeBoxNext) 与后端放在同级目录，在前端目录执行 `pnpm install --frozen-lockfile` 和 `pnpm build:theme`。

</details>

## 终端快传

用 `curl` 寄出一段文字，再用返回的取件码读回来：

```bash
base=http://localhost:12345
code=$(printf 'Hello, FileCodeBox!\n' | curl -fsS -T - "$base/upload/note.txt?format=code")
curl -fsSL "$base/raw/$code"
```

上传文件时，也可以直接返回分享链接。下面的链接两小时后过期：

```bash
curl -fsS -T ./archive.zip \
  -H 'X-FCB-Expire-Style: hour' \
  -H 'X-FCB-Expire-Value: 2' \
  'http://localhost:12345/upload/archive.zip?format=url'
```

## 接入工作流

| 入口 | 用法 |
| --- | --- |
| [MCP 2.0](https://fcb-docs.aiuo.net/guide/mcp) | 在 AI 客户端添加 Streamable HTTP 地址 `http://localhost:12345/mcp`，即可分享文字、文件和包裹，凭码取件或创建收件箱。大文件可用一次性上传票据。 |
| [Webhook](https://fcb-docs.aiuo.net/guide/configuration) | 在分享创建或被领取时通知飞书、钉钉、Bark 或自建服务。自建服务可校验 HMAC-SHA256 签名。 |
| [HTTP API](https://fcb-docs.aiuo.net/api/) | 将上传和取件接入脚本。`/upload/` 支持用 `format` 选择取件码（`code`）、分享链接（`url`）、直链（`raw`）或 `json`。 |

MCP 默认无需令牌。关闭游客上传或启用 `mcp_require_token` 后，需在可信客户端配置 `Authorization: Bearer <管理员 Token>`。可用 `mcp_allow_pickup` 单独关闭取件；MCP 不会解密端到端加密的内容。

<details>
<summary>查看寄件与管理后台截图</summary>

| 寄件 | 管理概览 |
| --- | --- |
| ![寄件页面](./.github/images/readme/send.webp) | ![管理仪表盘](./.github/images/readme/dashboard.webp) |
| **文件管理** | **站点设置** |
| ![文件管理](./.github/images/readme/files.webp) | ![系统设置](./.github/images/readme/settings.webp) |

</details>

## 管理与贡献

**2.12.0 更新**：后台保存设置时会校验配置。已保存的存储密码、密钥和会话令牌不再回显。留空保留原值，输入新值替换；要删除凭证，请明确选择清除后保存。仍需妥善保护数据库和备份。

[部署与升级](https://fcb-docs.aiuo.net/guide/getting-started) · [安全设置](https://fcb-docs.aiuo.net/guide/security) · [更新日志](./docs/changelog.md) · [提交 Issue](https://github.com/vastsa/FileCodeBox/issues/new/choose) · [报告安全问题](./SECURITY.md)

欢迎提交 Pull Request。项目基于 [LGPL-3.0](./LICENSE) 发布。请仅用于合法分享，勿上传、存储或传播违法、侵权或未经授权的内容。部署者负责站点安全、数据合规与内容管理。
