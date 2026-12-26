# MCP 2.0 接入

FileCodeBox 提供 **Model Context Protocol (MCP) 2.0** 接口，通过 Streamable HTTP 让兼容的 AI 客户端与快递柜进行双向文件/文本交换、打包包裹、发起反向收件箱并签发一次性上传票据。

## 连接配置

在 MCP 客户端添加远程 HTTP 服务：

- **传输方式**：Streamable HTTP
- **服务地址**：`http://<FileCodeBox 地址>:12345/mcp`
- **认证**：默认无需 Token

例如本机部署时，地址为 `http://localhost:12345/mcp`。若管理员关闭了游客上传，或在后台启用了 `mcp_require_token`，请在客户端设置 `Authorization: Bearer <管理员 Token>`。不要把 Token 提交到公开配置或代码仓库。

## 可用工具（7 个）

| 工具 | 作用 | 主要参数 |
|------|------|----------|
| `share_text` | 创建文本分享 | 必填 `text`；可选 `expire_value`、`expire_style` |
| `share_file` | 上传 Base64 文件并创建分享 | 必填 `filename`、`content_base64`；可选 `content_type`、`expire_value`、`expire_style` |
| `share_parcel` | 将多个文本或文件打包为单码包裹 | 必填 `items[]`（每项含 `filename` 及 `text` 或 `content_base64`）；可选 `title`、`note`、`expire_value`、`expire_style` |
| `pickup_code` | 根据取件码读取文本、文件元信息/预览或包裹清单（受 `mcp_allow_pickup` 控制，不解密 E2EE 分享） | 必填 `code`；可选 `max_text_chars`（256–100000）、`include_binary_base64` |
| `create_drop_slot` | 创建反向收件箱（投递槽），让用户把文件或日志投递给 Agent | 必填 `title`；可选 `description`、`max_files`（1–50）、`expire_minutes`（1–10080）、`allowed_exts` |
| `check_drop_slot` | 查看投递槽已收内容，支持最长 30 秒长等待 | 必填 `manage_token`；可选 `wait_seconds`（0–30）、`max_text_chars` |
| `create_upload_ticket` | 签发一次性流式上传票据与 `curl -T` 命令（免 Base64、不暴露管理员令牌） | 必填 `filename`；可选 `expire_value`、`expire_style` |

过期方式 `expire_style` 支持 `day`、`hour`、`minute`、`forever` 和 `count`，`expire_value` 必须大于 0。

### 大文件两步上传票据

当 AI Agent 需要从本机或容器上传大文件时，可先调用 `create_upload_ticket` 获取一次性票据，再用返回的 `curl -T` 命令直接流式上传：

```bash
curl -T ./large-archive.tar.gz "http://localhost:12345/mcp/upload/<ticket>"
```

票据在单次上传完成或过期后立即失效，无需将管理员令牌交给终端环境。

## 安全与限制

- `mcp_require_token`（默认 `0`）：强制所有 MCP 请求携带管理员 Bearer Token。
- `mcp_allow_pickup`（默认 `1`）：是否允许 AI 客户端调用 `pickup_code` 读取分享内容；如仅需单向投递可关闭。
- 所有 MCP 上传均遵循游客上传开关、上传大小限制、文件类型校验及频率限制。
- 端到端加密（E2EE）分享的明文密钥不会离开客户端，`pickup_code` 仅返回密文元信息，无法在服务端解密。

公网部署时请务必配置 HTTPS 并妥善保管管理员 Token。
