from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class SeedPvc(BaseModel):
    name: str = Field(min_length=1, description="PVC 名称")
    size_bytes: int = Field(gt=0, le=64 * 1024 * 1024, description="卷大小（字节）")
    reclaim_policy: Literal["Delete", "Retain", "Recycle"] = "Delete"


class SeedRequest(BaseModel):
    namespace: str = Field(min_length=1, description="要创建的命名空间名称")
    pvcs: list[SeedPvc] = Field(min_length=1, description="命名空间内的 PVC 列表")


class TicketRequest(BaseModel):
    namespace: str = Field(min_length=1, description="待删除的命名空间")
    retain_pvcs: list[str] = Field(min_length=1, description="至少一个需保留数据的 PVC 名称")
    note: str | None = Field(default=None, description="备注")


class FaultRequest(BaseModel):
    drop_delete_responses: int = Field(
        ge=0, le=100,
        description="接下来 N 次删除：服务端生效但回包丢失（模拟丢包）")


class RangeReadRequest(BaseModel):
    pvc_name: str = Field(min_length=1, description="本单中选中的 PVC 名称")
    start: int = Field(ge=0, description="起始偏移（含）")
    end: int = Field(gt=0, description="结束偏移（不含），必须大于 start")
    encoding: Literal["base64", "raw"] = Field(
        default="base64",
        description="base64：响应体为 base64 文本，便于在 /docs 或日志中查看；"
                    "raw：响应体为原始字节（元数据在响应头中）")


class CorruptRetainedRequest(BaseModel):
    offsets: list[int] = Field(min_length=1, description="要翻转一位的字节偏移列表")


class DigestFaultRequest(BaseModel):
    fail_digest_writes: int = Field(
        ge=0, le=100,
        description="接下来 N 次分块摘要落盘失败（模拟写摘要失败，源 PVC 必须保留）")
