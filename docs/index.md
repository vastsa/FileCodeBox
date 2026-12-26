---
layout: home

hero:
  name: "FileCodeBox"
  text: "像取快递一样取文件"
  tagline: 轻量、现代的自托管文件与文本分享服务
  image:
    src: /logo_small.png
    alt: FileCodeBox
  actions:
    - theme: brand
      text: 快速开始
      link: /guide/getting-started
    - theme: alt
      text: 在线体验
      link: https://share.lanol.cn
    - theme: alt
      text: 部署指南
      link: /guide/getting-started#docker-部署推荐

features:
  - icon: 01
    title: 即传即取 & 多文件包裹
    details: 文件与文本统一分享，支持分片续传、原生多文件包裹与流式 ZIP 下载
  - icon: 02
    title: 零知识 E2EE & 阅后即焚
    details: 浏览器端 AES-256-GCM 加密，密钥仅留 URL # 片段；阅后即焚取件即毁
  - icon: 03
    title: 反向收件箱
    details: 写隔离投递码与链接，他人互不可见；箱主凭独立管理凭证查看或封箱
  - icon: 04
    title: P2P 直传 & PWA 分享
    details: WebRTC 点对点直传并支持一键回退存柜，集成系统分享菜单 Web Share Target
  - icon: 05
    title: CLI & MCP 2.0
    details: 原生 curl -T / /raw/ 终端快传、防 SSRF Webhook 与 7 工具双向 MCP 2.0
  - icon: 06
    title: 数据自主
    details: 支持本地、S3、OneDrive、WebDAV 与 OpenDAL，部署在自己的基础设施
---

## 30 秒启动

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

打开 `http://localhost:12345`，按引导完成首次初始化。

<div class="doc-paths">
  <a class="doc-path" href="/guide/getting-started">
    <span>开始使用</span>
    <strong>部署、初始化与升级</strong>
    <small>从一台空服务器开始运行 FileCodeBox →</small>
  </a>
  <a class="doc-path" href="/guide/storage">
    <span>管理服务</span>
    <strong>存储、配置与安全</strong>
    <small>为生产环境选择合适的存储和保护策略 →</small>
  </a>
  <a class="doc-path" href="/api/">
    <span>集成开发</span>
    <strong>API 与上传流程</strong>
    <small>接入分享、分片上传和管理能力 →</small>
  </a>
</div>

## 界面预览

<p align="center">
  <img src="/screenshots/retrieve.webp" alt="提取文件" width="860" />
</p>

<p align="center">
  <img src="/screenshots/send.webp" alt="文件发送" width="48%" />
  &nbsp;
  <img src="/screenshots/dashboard.webp" alt="管理仪表盘" width="48%" />
</p>

<table>
<tr>
<td width="33%"><img src="/screenshots/login.webp" alt="管理登录" /></td>
<td width="33%"><img src="/screenshots/files.webp" alt="文件管理" /></td>
<td width="33%"><img src="/screenshots/settings.webp" alt="系统设置" /></td>
</tr>
</table>

::: warning 使用须知
请仅将 FileCodeBox 用于合法的文件与文本分享。服务运营者应自行负责部署安全、数据合规和内容管理。
:::
