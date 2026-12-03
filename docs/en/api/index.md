# FileCodeBox API Documentation

## API Version: 2.5.6

## Table of Contents
- [Authentication](#authentication)
- [Share API](#share-api)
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

### Temporary Upload Grant

When guest upload is disabled (`open_upload=0`), upload endpoints also accept a temporary upload grant code:

```
X-Upload-Grant: <grant_code>
```

If both `X-Upload-Grant` and `Authorization` are sent, only `X-Upload-Grant` is checked (no fallback to `Authorization`).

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

Update system configuration.

### Create Temporary Upload Grant

**POST** `/admin/upload-grants`

Create a temporary upload grant. The plaintext `code` is only returned in this response.

**Parameters (JSON):**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| expires_in | integer | No | 86400 | Lifetime in seconds, 60 to 2592000 (30 days) |
| max_uses | integer | No | 1 | Maximum uploads, at least 1 |
| note | string | No | "" | Optional note, up to 100 characters |

**Response Example:**

```json
{
  "code": 200,
  "message": "ok",
  "detail": {
    "id": 1,
    "code": "aB3dE5fG7hI9jK1lM3nO5p",
    "code_hint": "aB3d...nO5p",
    "note": "Temporary upload for guest",
    "expires_at": "2026-01-02T12:00:00+08:00",
    "max_uses": 1,
    "used_count": 0,
    "created_at": "2026-01-01T12:00:00+08:00",
    "is_active": true
  }
}
```

### List Temporary Upload Grants

**GET** `/admin/upload-grants`

Return all temporary upload grants ordered by `created_at` descending. Plaintext `code` is not returned; use `code_hint` and `note` to tell grants apart.

### Revoke Temporary Upload Grant

**DELETE** `/admin/upload-grants/{grant_id}`

Delete a grant by ID. Returns 404 if not found.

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
