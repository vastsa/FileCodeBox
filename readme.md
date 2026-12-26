<div align="center">

<img src="./docs/public/logo_small.png" alt="FileCodeBox" width="96" />

# FileCodeBox

### 像取快递一样取文件

一个轻量、现代的自托管文件分享工具。无需注册，上传后获得口令，对方输入即可取件。

[在线演示](https://share.lanol.cn)　·　[使用文档](https://fcb-docs.aiuo.net/)　·　[English](./readme_en.md)

[![Release](https://img.shields.io/github/v/release/vastsa/FileCodeBox?style=flat-square&color=111111)](https://github.com/vastsa/FileCodeBox/releases/latest)
[![Docker Pulls](https://img.shields.io/docker/pulls/lanol/filecodebox?style=flat-square&logo=docker&color=111111)](https://hub.docker.com/r/lanol/filecodebox)
[![Stars](https://img.shields.io/github/stars/vastsa/FileCodeBox?style=flat-square&logo=github&color=111111)](https://github.com/vastsa/FileCodeBox/stargazers)
[![License](https://img.shields.io/github/license/vastsa/FileCodeBox?style=flat-square&color=111111)](./LICENSE)

<br />

<img src="./.github/images/readme/banner_zh.webp" alt="FileCodeBox" width="100%" />

</div>

## 2026 默认主题（主分支）

新安装默认使用 **2026**，取件和寄件在同一页面，支持深色模式。升级保留已保存的主题；如需切换，在后台将主题目录设为 `themes/2026`。镜像仍内置 **2023、2024** 主题，但两者已冻结为维护模式（仅修兼容与安全问题），新功能统一在 **2026**（`FileCodeBoxNext`）迭代。

在 **后台 → 设置 → 站点 → 页脚** 编辑文字或链接，留空恢复 [FileCodeBox 仓库](https://github.com/vastsa/FileCodeBox)链接。主题静态资源支持按目录隔离（`/themes/<name>/assets/*`，同时保留 `/assets/*` 兼容旧主题）。从源码部署时，将 [FileCodeBoxNext](https://github.com/vastsa/FileCodeBoxNext) 与后端放在同级目录，在前端目录执行 `pnpm install --frozen-lockfile` 和 `pnpm build:theme`。

> **部署说明**：当前架构明确为**单 worker 异步模式**（基于 SQLite WAL、进程内限流与内置清理任务，`server_workers` 固定为 `1`）。如需多副本高可用部署，需先引入外部数据库与共享限流存储。

## 一条命令开始

```bash
docker run -d --restart unless-stopped \
  -p 12345:12345 \
  -v ./data:/app/data \
  -e APP_ENV=production \
  -e LOG_LEVEL=warning \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  --name filecodebox \
  lanol/filecodebox:2.11.0 # x-release-please-version
```

访问 `http://localhost:12345`，完成首次初始化。生产环境建议固定版本号；`latest` 指向最新正式版。
## 终端快传 (CLI)

无需浏览器，直接用 `curl` 上传与取件：

```bash
# 上传文件（默认返回取件码，支持 ?format=code|url|raw|json）
curl -T ./archive.zip http://localhost:12345/upload/archive.zip

# 管道寄出文本（可选有效期请求头）
echo "hello locker" | curl -T - \
  -H "X-FCB-Expire-Style: hour" \
  -H "X-FCB-Expire-Value: 2" \
  http://localhost:12345/upload/note.txt

# 命令行直取文件或文本
curl -fsSL http://localhost:12345/raw/<取件码>
```

## AI 客户端与 MCP 2.0

FileCodeBox 支持 **MCP 2.0 (Streamable HTTP)**，服务端点为 `http://<你的服务器地址>:12345/mcp`（本机为 `http://localhost:12345/mcp`），默认无需 Token。提供 7 个双向工具：

- **写入**：`share_text`、`share_file`、`share_parcel`（多文件/文本包裹）、`create_upload_ticket`（签发一次性 `PUT /mcp/upload/{ticket}` 流式上传票据，免 Base64、不暴露管理员令牌）
- **读取与收件**：`pickup_code`（受 `mcp_allow_pickup` 开关控制，不解密端到端加密分享）、`create_drop_slot`（创建反向收件箱）、`check_drop_slot`（可选最长 30 秒长等待获取投递内容）

若关闭游客上传或启用 `mcp_require_token`，客户端需配置 `Authorization: Bearer <管理员 Token>`。详见 [MCP 接入指南](https://fcb-docs.aiuo.net/guide/mcp)。

## 简单，但足够强大

<table>
<tr>
<td width="33%" valign="top"><b>即传即取 & 多文件包裹</b><br /><sub>文件与文本统一分享，支持拖拽、粘贴、分片续传，多文件原生打包为单码包裹并支持服务端流式 ZIP 下载。</sub></td>
<td width="33%" valign="top"><b>零知识 E2EE & 阅后即焚</b><br /><sub>浏览器本地 AES-256-GCM 分帧加密（可选 PBKDF2 二次暗语），密钥仅存于 URL <code>#</code> 片段；阅后即焚在取件后立即销毁。</sub></td>
<td width="33%" valign="top"><b>反向收件箱</b><br /><sub>生成写隔离投递码与链接，他人仅可投递、互不可见；箱主通过独立管理凭证查看、封箱或打包下载。</sub></td>
</tr>
<tr>
<td width="33%" valign="top"><b>P2P 直传 & PWA 分享</b><br /><sub>支持 WebRTC 点对点直传（不占服务器存储，可一键回退存柜），并内置 PWA Web Share Target 支持系统菜单快传。</sub></td>
<td width="33%" valign="top"><b>终端快传 & Webhook</b><br /><sub>原生 <code>curl -T</code> 与 <code>/raw/</code> 接口；支持飞书、钉钉、Bark 与 HMAC-SHA256 签名 Webhook（默认拦截内网防 SSRF）。</sub></td>
<td width="33%" valign="top"><b>数据自主</b><br /><sub>本地、S3、OneDrive、WebDAV 与 OpenDAL，数据完全留在自己的基础设施。</sub></td>
</tr>
</table>

## 从分享，到管理

<table>
<tr>
<td width="50%"><img src="./.github/images/readme/send.webp" alt="文件发送页面" /></td>
<td width="50%"><img src="./.github/images/readme/dashboard.webp" alt="管理仪表盘" /></td>
</tr>
</table>

<table>
<tr>
<td width="33%"><img src="./.github/images/readme/login.webp" alt="管理登录" /></td>
<td width="33%"><img src="./.github/images/readme/files.webp" alt="文件管理" /></td>
<td width="33%"><img src="./.github/images/readme/settings.webp" alt="系统设置" /></td>
</tr>
</table>

<div align="center">

`FastAPI`　`Vue 3`　`SQLite`　`Docker`　`Web Crypto`　`WebRTC`　`MCP 2.0`　`S3`　`WebDAV`　`Dark Mode`

</div>

## 继续了解

- [快速开始](https://fcb-docs.aiuo.net/guide/getting-started) · 部署、初始化与升级
- [存储配置](https://fcb-docs.aiuo.net/guide/storage) · 本地与对象存储
- [安全设置](https://fcb-docs.aiuo.net/guide/security) · 限流、会话与访问保护
- [API 文档](https://fcb-docs.aiuo.net/api/) · 上传、取件与管理接口
- [2026 默认主题源码](https://github.com/vastsa/FileCodeBoxNext) · [2024 主题源码](https://github.com/vastsa/FileCodeBoxFronted)

## 参与项目

欢迎 [提交 Issue](https://github.com/vastsa/FileCodeBox/issues/new/choose) 或 Pull Request。项目基于 [LGPL-3.0](./LICENSE) 发布。

## 免责声明

本项目仅供合法的文件与文本分享场景使用。请勿上传、存储或传播违法、侵权或未经授权的内容；使用者应自行承担部署、数据合规与内容管理责任。

<div align="center">

**如果 FileCodeBox 对你有帮助，欢迎点亮一个 Star。**

</div>
