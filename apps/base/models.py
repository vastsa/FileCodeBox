# @Time    : 2023/8/13 20:43
# @Author  : Lan
# @File    : models.py
# @Software: PyCharm

from typing import Any

from tortoise.models import Model
from tortoise.contrib.pydantic import pydantic_model_creator

from tortoise import fields, models
from core.utils import get_now


class FileCodes(models.Model):
    id = fields.IntField(pk=True)
    code = fields.CharField(max_length=255, unique=True, index=True)
    prefix = fields.CharField(max_length=255, default="")
    suffix = fields.CharField(max_length=255, default="")
    uuid_file_name = fields.CharField(max_length=255, null=True)
    file_path = fields.CharField(max_length=255, null=True)
    size = fields.BigIntField(default=0)
    text = fields.TextField(null=True)
    # 过期扫描与后台过期统计的高频过滤列
    expired_at = fields.DatetimeField(null=True, index=True)
    # -1 = 时间式（看 expired_at），<=0 的 0 = 次数耗尽。默认 -1 而非 0：
    # 0 语义是"次数已用完即过期"，忘传该字段的创建路径会得到立即过期的记录。
    expired_count = fields.IntField(default=-1)
    used_count = fields.IntField(default=0)
    # 后台默认按创建时间倒序、今日/昨日统计均落在该列
    created_at = fields.DatetimeField(auto_now_add=True, index=True)
    file_hash = fields.CharField(max_length=64, null=True)
    is_chunked = fields.BooleanField(default=False)
    upload_id = fields.CharField(max_length=36, null=True)
    is_encrypted = fields.BooleanField(default=False)
    enc_meta: Any = fields.TextField(null=True)
    burn_after_view = fields.BooleanField(default=False)

    async def is_expired(self):
        if self.expired_at is None:
            return False
        if self.expired_at and self.expired_count < 0:
            return self.expired_at < await get_now()
        return self.expired_count <= 0

    async def get_file_path(self):
        return f"{self.file_path}/{self.uuid_file_name}"


class UploadChunk(models.Model):
    id = fields.IntField(pk=True)
    # 上传会话/分片查询始终同时带 upload_id；复合索引前缀已覆盖仅按 upload_id
    # 的删除与清理查询，单列索引会造成重复。
    upload_id = fields.CharField(max_length=36)
    chunk_index = fields.IntField()
    chunk_hash = fields.CharField(max_length=64)
    total_chunks = fields.IntField()
    file_size = fields.BigIntField()
    chunk_size = fields.IntField()
    file_name = fields.CharField(max_length=255)
    save_path = fields.CharField(max_length=512, null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    completed = fields.BooleanField(default=False)

    class Meta:
        indexes = [("upload_id", "chunk_index")]


class KeyValue(Model):
    # 与 FileCodes 保持同一风格：类属性不写值注解（等号右侧的 Field 描述符
    # 才是类级真身；实例级由 tortoise 运行时给出对应 Python 值）
    id = fields.IntField(pk=True)
    key = fields.CharField(max_length=255, description="键", index=True, unique=True)
    # JSONField 实际承载 dict/list（如 settings 配置）
    value: Any = fields.JSONField(description="值", null=True)
    created_at = fields.DatetimeField(auto_now_add=True, description="创建时间")


class PresignUploadSession(models.Model):
    """预签名上传会话模型"""

    id = fields.IntField(pk=True)
    upload_id = fields.CharField(max_length=36, unique=True, index=True)
    file_name = fields.CharField(max_length=255)
    file_size = fields.BigIntField()
    save_path = fields.CharField(max_length=512)
    mode = fields.CharField(max_length=10)  # "direct" 或 "proxy"
    expire_value = fields.IntField(default=1)
    expire_style = fields.CharField(max_length=20, default="day")
    created_at = fields.DatetimeField(auto_now_add=True)
    expires_at = fields.DatetimeField()  # 会话过期时间

    async def is_expired(self):
        """检查会话是否已过期"""
        return self.expires_at < await get_now()


class StorageReservation(models.Model):
    """尚未写入 FileCodes 的上传容量预留。"""

    id = fields.IntField(pk=True)
    token = fields.CharField(max_length=64, unique=True, index=True)
    size = fields.BigIntField()
    expires_at = fields.DatetimeField(index=True)


class Parcels(models.Model):
    """多文件包裹：单个取件码关联多个文件与可选附言。"""

    id = fields.IntField(pk=True)
    code = fields.CharField(max_length=255, unique=True, index=True)
    title = fields.CharField(max_length=255, default="")
    note: Any = fields.TextField(null=True)
    total_size = fields.BigIntField(default=0)
    file_count = fields.IntField(default=0)
    expired_at: Any = fields.DatetimeField(null=True, index=True)
    expired_count = fields.IntField(default=-1)
    used_count = fields.IntField(default=0)
    status = fields.CharField(max_length=20, default="draft", index=True)
    draft_token_hash: Any = fields.CharField(max_length=64, null=True)
    is_encrypted = fields.BooleanField(default=False)
    enc_meta: Any = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True, index=True)

    async def is_expired(self) -> bool:
        if self.expired_at is None:
            return self.expired_count == 0
        if self.expired_count < 0:
            return self.expired_at < await get_now()
        return self.expired_count <= 0


class ParcelItems(models.Model):
    """包裹中的单个文件项。"""

    id = fields.IntField(pk=True)
    parcel_id = fields.IntField(index=True)
    file_name = fields.CharField(max_length=255)
    prefix = fields.CharField(max_length=255, default="")
    suffix = fields.CharField(max_length=255, default="")
    uuid_file_name = fields.CharField(max_length=255)
    file_path = fields.CharField(max_length=255)
    size = fields.BigIntField(default=0)
    content_type = fields.CharField(max_length=128, default="application/octet-stream")
    sort_order = fields.IntField(default=0)
    created_at = fields.DatetimeField(auto_now_add=True)


class CollectBoxes(models.Model):
    """反向收件箱：投递者写隔离，箱主凭 manage_token 管理。"""

    id = fields.IntField(pk=True)
    drop_code = fields.CharField(max_length=64, unique=True, index=True)
    manage_token_hash = fields.CharField(max_length=64, unique=True, index=True)
    title = fields.CharField(max_length=120)
    description = fields.TextField(default="")
    max_files = fields.IntField(default=20)
    max_file_size = fields.BigIntField(default=0)
    allowed_exts: Any = fields.JSONField(default=list)
    submitted_count = fields.IntField(default=0)
    total_size = fields.BigIntField(default=0)
    expires_at = fields.DatetimeField(null=True, index=True)
    is_closed = fields.BooleanField(default=False, index=True)
    created_at = fields.DatetimeField(auto_now_add=True, index=True)

    async def is_expired(self) -> bool:
        if self.expires_at is None:
            return False
        return self.expires_at < await get_now()


class CollectSubmissions(models.Model):
    """收件箱中的单条投递记录。"""

    id = fields.IntField(pk=True)
    box_id = fields.IntField(index=True)
    file_name = fields.CharField(max_length=255, default="")
    prefix = fields.CharField(max_length=255, default="")
    suffix = fields.CharField(max_length=255, default="")
    uuid_file_name = fields.CharField(max_length=255, null=True)
    file_path = fields.CharField(max_length=255, null=True)
    text = fields.TextField(null=True)
    size = fields.BigIntField(default=0)
    content_type = fields.CharField(max_length=128, default="application/octet-stream")
    sender_note = fields.CharField(max_length=200, default="")
    created_at = fields.DatetimeField(auto_now_add=True, index=True)


file_codes_pydantic = pydantic_model_creator(FileCodes, name="FileCodes")
upload_chunk_pydantic = pydantic_model_creator(UploadChunk, name="UploadChunk")
key_value_pydantic = pydantic_model_creator(KeyValue, name="KeyValue")
presign_upload_session_pydantic = pydantic_model_creator(
    PresignUploadSession, name="PresignUploadSession"
)
