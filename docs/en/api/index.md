# FileCodeBox API Documentation

## API Version: 2.10.2

## Table of Contents
- [Authentication](#authentication)
- [Share API](#share-api)
- [CLI Upload & Raw Fetch](#cli-upload-raw-fetch)
- [Multi-File Parcels](#multi-file-parcels)
- [Reverse Collect Boxes](#reverse-collect-boxes)
- [P2P Signaling](#p2p-signaling)
- [Admin API](#admin-api)

## Authentication

Some APIs require `Authorization` header for authentication:

```
Authorization: Bearer <token>
```

### Get Token

When guest upload is disabled in admin panel (`openUpload=0`), you need to login first:

```bash
curl -X POST "http://localhost:12345/admin/login" \
  -H "Content-Type: application/json" \
  -d '{"password": "<admin-password-set-during-setup>"}'
```

**Response Example:**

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

## Share API

### Share Text

**POST** `/share/text/`

Share text content and get a share code.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| text | string | Yes | - | Text content to share |
| expire_value | integer | No | 1 | Expiration time value |
| expire_style | string | No | "day" | Expiration time unit(day/hour/minute/count/forever) |

**cURL Example:**

```bash
# Guest upload (when openUpload=1)
curl -X POST "http://localhost:12345/share/text/" \
  -F "text=This is the text content to share" \
  -F "expire_value=1" \
  -F "expire_style=day"

# When authentication required (openUpload=0)
curl -X POST "http://localhost:12345/share/text/" \
  -H "Authorization: Bearer xxx.xxx.xxx" \
  -F "text=This is the text content to share"
```

**Response Example:**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "code": "abc123"
  }
}
```

### Share File

**POST** `/share/file/`

Upload and share a file, get a share code.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| file | file | Yes | - | File to upload |
| expire_value | integer | No | 1 | Expiration time value |
| expire_style | string | No | "day" | Expiration time unit(day/hour/minute/count/forever) |

**cURL Example:**

```bash
# Upload file (default 1 day expiration)
curl -X POST "http://localhost:12345/share/file/" \
  -F "file=@/path/to/file.txt"

# Upload file (7 days expiration)
curl -X POST "http://localhost:12345/share/file/" \
  -F "file=@/path/to/file.txt" \
  -F "expire_value=7" \
  -F "expire_style=day"

# Upload file (10 downloads limit)
curl -X POST "http://localhost:12345/share/file/" \
  -F "file=@/path/to/file.txt" \
  -F "expire_value=10" \
  -F "expire_style=count"

# When authentication required
curl -X POST "http://localhost:12345/share/file/" \
  -H "Authorization: Bearer xxx.xxx.xxx" \
  -F "file=@/path/to/file.txt"
```

**Response Example:**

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

### Get File Info

**GET** `/share/select/`

Get file information by share code (direct file download).

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| code | string | Yes | File share code |

**cURL Example:**

```bash
# Download file by extraction code
curl -L "http://localhost:12345/share/select/?code=abc123" -o downloaded_file
```

**Response Example:**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "code": "abc123",
    "name": "example.txt",
    "size": 1024,
    "text": "File content or download link"
  }
}
```

### Select File

**POST** `/share/select/`

Select file by share code.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| code | string | Yes | File share code |

**Response Example:**

```json
{
  "code": 200,
  "message": "success",
  "detail": {
    "code": "abc123",
    "name": "example.txt",
    "size": 1024,
    "text": "File content or download link"
  }
}
```

### Download File

**GET** `/share/download`

Download shared file.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| key | string | Yes | Download key |
| code | string | Yes | File share code |

**Optional E2EE & Burn Fields**

Both `POST /share/text/` and `POST /share/file/` also accept:

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `is_encrypted` | bool / int | `false` | Mark payload as client-side E2EE encrypted |
| `enc_meta` | string (JSON) | `""` | Encryption metadata (algorithm, salt, frame size, original MIME/name) |
| `burn_after_view` | bool / int | `false` | Delete record and stored file immediately upon retrieval |

## CLI Upload & Raw Fetch

- **PUT** `/upload` / `/upload/{filename}`: stream raw body upload (`curl -T`)
- **POST** `/upload`: multipart or raw body upload
- **GET** `/raw/{code}`: fetch raw file stream or plain text

Optional headers: `X-FCB-Expire-Style` (`day`/`hour`/`minute`/`count`/`forever`), `X-FCB-Expire-Value`, `X-FCB-Filename`.  
Optional query parameter: `?format=code|url|raw|json`.

## Multi-File Parcels

| Method | Path | Description |
|--------|------|-------------|
| POST | `/parcel/init` | Initialize a parcel draft; returns `parcel_id` and `token` |
| POST | `/parcel/{parcel_id}/item` | Upload an item (`X-Parcel-Token` header) |
| POST | `/parcel/{parcel_id}/complete` | Seal parcel and issue pickup code (`X-Parcel-Token` header) |
| DELETE | `/parcel/{parcel_id}` | Cancel and clean up an unsealed draft (`X-Parcel-Token` header) |
| GET | `/parcel/{code}/item/{item_id}` | Download a single item inside the parcel |
| GET | `/parcel/{code}/zip` | Stream all parcel items as a `.zip` archive |

## Reverse Collect Boxes

| Method | Path | Description |
|--------|------|-------------|
| POST | `/collect/create` | Create a collect box; returns `drop_code` and private `manage_token` |
| GET | `/collect/{drop_code}` | Fetch public metadata (slots left, allowed types) |
| POST | `/collect/{drop_code}/submit` | Submit a file or text (write-isolated) |
| GET | `/collect/manage/info` | List submissions (`X-Collect-Token` header) |
| GET | `/collect/manage/item/{submission_id}` | Download a submission (`X-Collect-Token` header) |
| GET | `/collect/manage/zip` | Stream all submissions as `.zip` (`X-Collect-Token` header) |
| POST | `/collect/manage/toggle` | Close or reopen box (`X-Collect-Token` header) |
| DELETE | `/collect/manage` | Destroy box and all submissions (`X-Collect-Token` header) |

## P2P Signaling

| Method | Path | Description |
|--------|------|-------------|
| POST | `/p2p/room` | Create a P2P room; returns pickup code and `X-P2P-Token` |
| POST | `/p2p/room/{code}/join` | Join room as receiver and obtain signaling token |
| GET | `/p2p/room/{code}/events` | SSE signaling event stream (`X-P2P-Token` header) |
| POST | `/p2p/room/{code}/signal` | Relay SDP offer/answer or ICE candidate (`X-P2P-Token` header) |
| POST | `/p2p/room/{code}/fallback` | Notify receiver of fallback to locker pickup (`X-P2P-Token` header) |
| DELETE | `/p2p/room/{code}` | Close and remove room (`X-P2P-Token` header) |

## Admin API

### Admin Login

**POST** `/admin/login`

Admin login to get token.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| password | string | Yes | Admin password |

### Dashboard Data

**GET** `/admin/dashboard`

Get system dashboard data.

**Response Example:**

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

### File List

**GET** `/admin/file/list`

Get system file list.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| page | integer | No | 1 | Current page |
| size | integer | No | 10 | Page size |
| keyword | string | No | "" | Search keyword |
| sort_by | string | No | "created_at" | Sort field(created_at/expired_at/name/size/used_count/code) |
| sort_order | string | No | "desc" | Sort direction(asc/desc) |

**Response Example:**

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

### Delete File

**DELETE** `/admin/file/delete`

Delete file from system.

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| id | integer | Yes | File ID |

### Get Config

**GET** `/admin/config/get`

Get system configuration.

### Update Config

**PATCH** `/admin/config/update`

Send only changed fields. On success, `detail` contains the same redacted settings as GET. `server_host`, `server_port` and `server_workers` are read-only startup settings.

`s3_secret_access_key`, `aws_session_token`, `webdav_password` and `onedrive_password` return empty strings. Check `has_<field>` for the saved state. Omit a field or send an empty string to keep it, or send a non-empty replacement. To clear it, send only the corresponding boolean flag, e.g. `{"clear_webdav_password": true}`, without a replacement.

### Webhooks, Parcels & Collect Moderation

| Method | Path | Description |
|--------|------|-------------|
| POST | `/admin/webhook/test` | Send a test webhook using current or saved settings |
| GET | `/admin/parcel/list` | Paginated list of multi-file parcels |
| DELETE | `/admin/parcel/delete` | Delete a parcel and its stored files |
| GET | `/admin/collect/list` | Paginated list of reverse collect boxes |
| POST | `/admin/collect/toggle` | Close or reopen a collect box |
| DELETE | `/admin/collect/delete` | Delete a collect box and all submissions |

## Error Response

When an error occurs, the API will return corresponding error message:

```json
{
  "code": 422,
  "detail": [
    {
      "loc": ["body", "password"],
      "msg": "Password cannot be empty",
      "type": "value_error"
    }
  ]
}
```

## Status Codes

- 200: Success
- 401: Unauthorized
- 403: Forbidden
- 404: Not Found
- 422: Validation Error
- 500: Internal Server Error
