# FileCodeBox API 文档

## API 版本: 2.10.2

## 目录
- [认证](#认证)
- [分享接口](#分享接口)
- [CLI 终端快传](#cli-终端快传)
- [多文件包裹](#多文件包裹)
- [反向收件箱](#反向收件箱)
- [P2P 信令](#p2p-信令)
- [管理接口](#管理接口)

## 认证

部分接口需要在请求头中携带 `Authorization` 进行认证：

```
Authorization: Bearer <token>
```

### 获取 Token

当管理面板关闭了游客上传（`openUpload=0`）时，需要先登录获取 token：

```bash
curl -X POST "http://localhost:12345/admin/login" \
  -H "Content-Type: application/json" \
  -d '{"password": "<初始化时设置的管理员密码>"}'
```

**响应示例：**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "token": "xxx.xxx.xxx",
    "token_type": "Bearer"
  }
}
```

## 分享接口

### 分享文本

**POST** `/share/text/`

分享文本内容，获取分享码。

**请求参数：**

| 参数名 | 类型 | 必填 | 默认值 | 描述 |
|-------|------|------|--------|------|
| text | string | 是 | - | 要分享的文本内容 |
| expire_value | integer | 否 | 1 | 过期时间值 |
| expire_style | string | 否 | "day" | 过期时间单位(day/hour/minute/count/forever) |

**cURL 示例：**

```bash
# 游客上传（openUpload=1 时）
curl -X POST "http://localhost:12345/share/text/" \
  -F "text=这是要分享的文本内容" \
  -F "expire_value=1" \
  -F "expire_style=day"

# 需要认证时（openUpload=0 时）
curl -X POST "http://localhost:12345/share/text/" \
  -H "Authorization: Bearer xxx.xxx.xxx" \
  -F "text=这是要分享的文本内容"
```

**响应示例：**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "code": "abc123"
  }
}
```

### 分享文件

**POST** `/share/file/`

上传并分享文件，获取分享码。

**请求参数：**

| 参数名 | 类型 | 必填 | 默认值 | 描述 |
|-------|------|------|--------|------|
| file | file | 是 | - | 要上传的文件 |
| expire_value | integer | 否 | 1 | 过期时间值 |
| expire_style | string | 否 | "day" | 过期时间单位(day/hour/minute/count/forever) |

**cURL 示例：**

```bash
# 上传文件（默认1天有效期）
curl -X POST "http://localhost:12345/share/file/" \
  -F "file=@/path/to/file.txt"

# 上传文件（7天有效期）
curl -X POST "http://localhost:12345/share/file/" \
  -F "file=@/path/to/file.txt" \
  -F "expire_value=7" \
  -F "expire_style=day"

# 上传文件（可下载10次）
curl -X POST "http://localhost:12345/share/file/" \
  -F "file=@/path/to/file.txt" \
  -F "expire_value=10" \
  -F "expire_style=count"

# 需要认证时
curl -X POST "http://localhost:12345/share/file/" \
  -H "Authorization: Bearer xxx.xxx.xxx" \
  -F "file=@/path/to/file.txt"
```

**响应示例：**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "code": "abc123",
    "name": "example.txt"
  }
}
```

### 获取文件信息

**GET** `/share/select/`

通过分享码获取文件信息（直接下载文件）。

**请求参数：**

| 参数名 | 类型 | 必填 | 描述 |
|-------|------|------|------|
| code | string | 是 | 文件分享码 |

**cURL 示例：**

```bash
# 通过取件码下载文件
curl -L "http://localhost:12345/share/select/?code=abc123" -o downloaded_file
```

**响应示例：**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "code": "abc123",
    "name": "example.txt",
    "size": 1024,
    "text": "文件内容或下载链接"
  }
}
```

### 选择文件

**POST** `/share/select/`

通过分享码选择文件。

**请求参数：**

| 参数名 | 类型 | 必填 | 描述 |
|-------|------|------|------|
| code | string | 是 | 文件分享码 |

**响应示例：**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "code": "abc123",
    "name": "example.txt",
    "size": 1024,
    "text": "文件内容或下载链接"
  }
}
```

### 下载文件

**GET** `/share/download`

下载分享的文件。

**请求参数：**

| 参数名 | 类型 | 必填 | 描述 |
|-------|------|------|------|
| key | string | 是 | 下载密钥 |
| code | string | 是 | 文件分享码 |

**参数补充（E2EE 与阅后即焚）**

`POST /share/text/` 与 `POST /share/file/` 均额外支持可选表单字段：

| 参数名 | 类型 | 默认值 | 描述 |
|--------|------|--------|------|
| `is_encrypted` | bool / int | `false` | 标记内容已由客户端完成 E2EE 加密 |
| `enc_meta` | string (JSON) | `""` | 客户端加密元信息（算法、盐、分帧尺寸、原始 MIME/文件名等） |
| `burn_after_view` | bool / int | `false` | 取件后立即从数据库与存储后端销毁 |

## CLI 终端快传

- **PUT** `/upload` / `/upload/{filename}`：直接流式上传请求体（支持 `curl -T`）
- **POST** `/upload`：表单上传（兼容 `file` 字段或原始请求体）
- **GET** `/raw/{code}`：直接返回文件流或纯文本正文

可选请求头：`X-FCB-Expire-Style`（`day`/`hour`/`minute`/`count`/`forever`）、`X-FCB-Expire-Value`、`X-FCB-Filename`。  
可选查询参数：`?format=code|url|raw|json`（控制上传返回格式）。

## 多文件包裹

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/parcel/init` | 初始化包裹，返回 `parcel_id` 与管理凭据 `token` |
| POST | `/parcel/{parcel_id}/item` | 上传单件（请求头 `X-Parcel-Token`） |
| POST | `/parcel/{parcel_id}/complete` | 封箱并生成统一取件码（请求头 `X-Parcel-Token`） |
| DELETE | `/parcel/{parcel_id}` | 取消并清理未封箱草稿（请求头 `X-Parcel-Token`） |
| GET | `/parcel/{code}/item/{item_id}` | 下载包裹内单个文件 |
| GET | `/parcel/{code}/zip` | 流式打包下载全部文件（`.zip`） |

## 反向收件箱

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/collect/create` | 创建收件箱，返回公开 `drop_code` 与箱主 `manage_token` |
| GET | `/collect/{drop_code}` | 查询收件箱公开信息（剩余份数、允许类型等） |
| POST | `/collect/{drop_code}/submit` | 匿名投递文件或文本（写隔离） |
| GET | `/collect/manage/info` | 箱主查询全部投递（请求头 `X-Collect-Token`） |
| GET | `/collect/manage/item/{submission_id}` | 箱主下载单条投递（请求头 `X-Collect-Token`） |
| GET | `/collect/manage/zip` | 箱主打包下载全部投递（`.zip`，请求头 `X-Collect-Token`） |
| POST | `/collect/manage/toggle` | 箱主封箱 / 重开（请求头 `X-Collect-Token`） |
| DELETE | `/collect/manage` | 箱主销毁收件箱及全部文件（请求头 `X-Collect-Token`） |

## P2P 信令

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/p2p/room` | 发送端创建 P2P 房间，返回取件码与 `X-P2P-Token` |
| POST | `/p2p/room/{code}/join` | 接收端加入房间并获取信令令牌 |
| GET | `/p2p/room/{code}/events` | SSE 事件流接收信令与状态（请求头 `X-P2P-Token`） |
| POST | `/p2p/room/{code}/signal` | 发送 SDP offer/answer 或 ICE candidate（请求头 `X-P2P-Token`） |
| POST | `/p2p/room/{code}/fallback` | 发送端通知已回退为快递柜取件（请求头 `X-P2P-Token`） |
| DELETE | `/p2p/room/{code}` | 关闭并销毁房间（请求头 `X-P2P-Token`） |

## 管理接口

### 管理员登录

**POST** `/admin/login`

管理员登录获取token。

**请求参数：**

| 参数名 | 类型 | 必填 | 描述 |
|-------|------|------|------|
| password | string | 是 | 管理员密码 |

### 仪表盘数据

**GET** `/admin/dashboard`

获取系统仪表盘数据。

**响应示例：**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "total_files": 100,
    "storage_used": "1610612736",
    "sys_uptime": 1725489600.0,
    "yesterday_count": 50,
    "yesterday_size": "524288000",
    "today_count": 30,
    "today_size": "314572800",
  }
}
```

### 文件列表

**GET** `/admin/file/list`

获取系统中的文件列表。

**请求参数：**

| 参数名 | 类型 | 必填 | 默认值 | 描述 |
|-------|------|------|--------|------|
| page | integer | 否 | 1 | 当前页码 |
| size | integer | 否 | 10 | 每页数量 |
| keyword | string | 否 | "" | 搜索关键词 |
| sort_by | string | 否 | "created_at" | 排序字段(created_at/expired_at/name/size/used_count/code) |
| sort_order | string | 否 | "desc" | 排序方向(asc/desc) |

**响应示例：**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "page": 1,
    "size": 10,
    "total": 100,
    "data": [
      {
        "id": 1,
        "name": "example.txt",
        "size": 1024,
        "created_at": "2024-01-01 12:00:00"
      }
    ]
  }
}
```

### 删除文件

**DELETE** `/admin/file/delete`

删除系统中的文件。

**请求参数：**

| 参数名 | 类型 | 必填 | 描述 |
|-------|------|------|------|
| id | integer | 是 | 文件ID |

### 获取配置

**GET** `/admin/config/get`

获取系统配置信息。

### 更新配置

**PATCH** `/admin/config/update`

只提交变更字段。成功时 `detail` 返回与读取接口一致的脱敏配置。`server_host`、`server_port` 和 `server_workers` 为只读启动参数。

`s3_secret_access_key`、`aws_session_token`、`webdav_password`、`onedrive_password` 读取时为空串，`has_<字段名>` 表示是否已设置。省略或传空串保留原值，非空串替换。清除时只传对应的布尔标记，例如 `{"clear_webdav_password": true}`，不要同时传入新密码。

### Webhook 测试与包裹 / 收件箱管理

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/admin/webhook/test` | 使用当前表单或已保存配置发送测试 Webhook |
| GET | `/admin/parcel/list` | 分页列出多文件包裹 |
| DELETE | `/admin/parcel/delete` | 删除指定包裹及其文件 |
| GET | `/admin/collect/list` | 分页列出反向收件箱 |
| POST | `/admin/collect/toggle` | 封箱 / 重开指定收件箱 |
| DELETE | `/admin/collect/delete` | 删除指定收件箱及其全部投递 |

## 错误响应

当发生错误时，API会返回对应的错误信息：

```json
{
  "code": 422,
  "detail": [
    {
      "loc": ["body", "password"],
      "msg": "密码不能为空",
      "type": "value_error"
    }
  ]
}
```

## 状态码说明

- 200: 请求成功
- 401: 未授权
- 403: 禁止访问
- 404: 资源不存在
- 422: 请求参数验证错误
- 500: 服务器内部错误
