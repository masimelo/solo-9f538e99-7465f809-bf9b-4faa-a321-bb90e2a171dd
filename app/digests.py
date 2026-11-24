"""留存卷的 64 KiB 分块摘要。

摘要是区间回读“哪些块可信”的唯一依据，因此必须自描述、可校验，并以
“临时文件 fsync -> rename -> 目录 fsync”的方式原子落盘。调用方只有在
`write_digests_durable()` 返回且 `load_digests()` 能重新读出一致内容后，
才允许删除源 PVC。

文件格式（block-digests.json，单卷一份）：
  version          1
  algorithm        "sha256"
  block_size       65536
  size_bytes       卷字节数
  block_count      ceil(size_bytes / block_size)
  whole_sha256     整卷 SHA-256（开单快照同一值）
  blocks_sha256    “全部块摘要按 32 字节原始二进制拼接”后的 SHA-256
  blocks           [hex digest, ...]
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from .util import fsync_dir, now_iso

BLOCK_SIZE = 64 * 1024
BODY_BUFFER_LIMIT = 256 * 1024
DIGEST_FILENAME = "block-digests.json"
DIGEST_VERSION = 1


class DigestError(Exception):
    """摘要生成、落盘或校验失败。"""


def hash_file_with_blocks(path: Path, block_size: int = BLOCK_SIZE
                          ) -> tuple[str, list[str], int]:
    """一次有界读取同时算出整卷摘要和每块摘要。

    读取缓冲不超过 block_size（默认 64 KiB）；返回 (整卷sha, 块sha列表, 字节数)。
    """
    whole = hashlib.sha256()
    blocks: list[str] = []
    total = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(block_size)
            if not chunk:
                break
            whole.update(chunk)
            blocks.append(hashlib.sha256(chunk).hexdigest())
            total += len(chunk)
    return whole.hexdigest(), blocks, total


def block_count(size_bytes: int, block_size: int = BLOCK_SIZE) -> int:
    return (size_bytes + block_size - 1) // block_size


def build_manifest(*, ticket_id: str, pvc_name: str, pvc_uid: str,
                   size_bytes: int, whole_sha256: str, blocks: list[str],
                   block_size: int = BLOCK_SIZE) -> dict:
    digest_bytes = b"".join(bytes.fromhex(h) for h in blocks)
    return {
        "version": DIGEST_VERSION,
        "algorithm": "sha256",
        "ticket_id": ticket_id,
        "pvc_name": pvc_name,
        "pvc_uid": pvc_uid,
        "block_size": block_size,
        "size_bytes": size_bytes,
        "block_count": len(blocks),
        "whole_sha256": whole_sha256,
        "blocks_sha256": hashlib.sha256(digest_bytes).hexdigest(),
        "blocks": blocks,
        "created_at": now_iso(),
    }


def validate_manifest(m: dict | None, *, size_bytes: int | None = None,
                      whole_sha256: str | None = None,
                      ticket_id: str | None = None,
                      pvc_name: str | None = None,
                      pvc_uid: str | None = None,
                      block_size: int = BLOCK_SIZE) -> bool:
    """完整校验摘要清单；任何缺字段/不自洽都视为不可用。"""
    if not isinstance(m, dict) or m.get("version") != DIGEST_VERSION:
        return False
    if m.get("algorithm") != "sha256" or m.get("block_size") != block_size:
        return False
    if ticket_id is not None and m.get("ticket_id") != ticket_id:
        return False
    if pvc_name is not None and m.get("pvc_name") != pvc_name:
        return False
    if pvc_uid is not None and m.get("pvc_uid") != pvc_uid:
        return False
    size = m.get("size_bytes")
    blocks = m.get("blocks")
    if not isinstance(size, int) or size < 0 or not isinstance(blocks, list):
        return False
    if size_bytes is not None and size != size_bytes:
        return False
    if whole_sha256 is not None and m.get("whole_sha256") != whole_sha256:
        return False
    if m.get("block_count") != len(blocks) or len(blocks) != block_count(size, block_size):
        return False
    for h in blocks:
        if not isinstance(h, str) or len(h) != 64:
            return False
        try:
            bytes.fromhex(h)
        except ValueError:
            return False
    try:
        digest_bytes = b"".join(bytes.fromhex(h) for h in blocks)
    except ValueError:
        return False
    return hashlib.sha256(digest_bytes).hexdigest() == m.get("blocks_sha256")


def load_digests(retained_dir: Path, *, size_bytes: int | None = None,
                 whole_sha256: str | None = None, ticket_id: str | None = None,
                 pvc_name: str | None = None, pvc_uid: str | None = None) -> dict | None:
    """读取并校验摘要文件；缺失或不自洽返回 None（调用方回退整卷校验）。"""
    path = retained_dir / DIGEST_FILENAME
    if not path.exists():
        return None
    try:
        m = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return m if validate_manifest(m, size_bytes=size_bytes,
                                  whole_sha256=whole_sha256, ticket_id=ticket_id,
                                  pvc_name=pvc_name, pvc_uid=pvc_uid) else None


def write_digests_durable(retained_dir: Path, manifest: dict) -> None:
    """原子且持久化写摘要；失败抛 DigestError，调用方不得删除源卷。"""
    retained_dir.mkdir(parents=True, exist_ok=True)
    path = retained_dir / DIGEST_FILENAME
    tmp = retained_dir / (DIGEST_FILENAME + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
        fsync_dir(retained_dir)
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise DigestError(f"分块摘要落盘失败: {e}") from e


def read_block(path: Path, index: int, block_size: int = BLOCK_SIZE,
               expected_len: int | None = None,
               max_attempts: int = 2) -> tuple[bytes, int]:
    """按块号读取一块（至多 block_size 字节），返回 (数据, 实际读取次数)。

    expected_len 为调用方按卷大小算出的该块应有长度；达到即停。若发生
    短读（非 EOF），至多补读一次（同一块总计最多两遍），绝无第三遍。
    """
    want = block_size if expected_len is None else expected_len
    attempts = 0
    data = b""
    with open(path, "rb") as f:
        f.seek(index * block_size)
        while attempts < max_attempts and len(data) < want:
            attempts += 1
            chunk = f.read(want - len(data))
            data += chunk
            if not chunk:  # EOF
                break
    return data, attempts
