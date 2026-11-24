"""按字节区间回读留存卷：只读覆盖区间的块，逐块校验 64 KiB 摘要。

约束：
  * 每个源块在一次回读中最多读取两边（本实现只读取一遍，校验通过后写入
    有界 spool；spool 内存上限 256 KiB，超出后自动落到临时文件）。
  * 只读取与请求区间相交的块，绝不整卷扫描（旧留存补记摘要那一步除外）。
  * 同一响应先给出可用字节段和坏块号，再按偏移顺序输出通过校验的原字节。

坏块（摘要不符）的数据一律不返回；其两侧的可用区间各自成为独立段。
"""
from __future__ import annotations

import base64
import hashlib
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .digests import BLOCK_SIZE, BODY_BUFFER_LIMIT, read_block


class RangeError(ValueError):
    """请求区间非法。"""


class UntrustedRangeError(Exception):
    """无法确认任何可信区段（例如旧留存整卷校验失败）。"""


@dataclass
class RangeResult:
    metadata: dict
    spool: BinaryIO
    data_sha256: str

    def close(self) -> None:
        self.spool.close()


def _merge_segment(segments: list[dict], start: int, end: int) -> None:
    if start >= end:
        return
    if segments and segments[-1]["end"] == start:
        segments[-1]["end"] = end
        segments[-1]["length"] = end - segments[-1]["start"]
    else:
        segments.append({"start": start, "end": end, "length": end - start})


def read_verified_range(path: Path, manifest: dict, start: int, end: int,
                        *, block_size: int = BLOCK_SIZE,
                        buffer_limit: int = BODY_BUFFER_LIMIT) -> RangeResult:
    """校验并读出 [start, end) 中可用的原字节。

    返回的 metadata 中 available_segments / bad_blocks 位于 data 之前；
    spool 中是按偏移顺序拼接的、已通过块摘要校验的原字节。
    """
    size = int(manifest["size_bytes"])
    blocks: list[str] = manifest["blocks"]
    if start < 0 or end < 0 or start >= end or end > size:
        raise RangeError(f"字节区间非法: start={start} end={end}，要求 0 <= start < end <= {size}")

    first = start // block_size
    last = (end - 1) // block_size
    spool = tempfile.SpooledTemporaryFile(max_size=buffer_limit)
    h = hashlib.sha256()
    segments: list[dict] = []
    bad_blocks: list[int] = []
    total = 0
    reads = 0
    try:
        for index in range(first, last + 1):
            block_start = index * block_size
            block_end = min(block_start + block_size, size)
            expected_len = block_end - block_start
            chunk, attempts = read_block(path, index, block_size,
                                         expected_len=expected_len)
            reads += attempts
            if attempts > 2:  # 防御：read_block 的契约是每块最多两遍
                raise AssertionError("block read contract violated")
            # 只保留区间内的那一段；坏块整块剔除，不做部分信任。
            if len(chunk) != expected_len or hashlib.sha256(chunk).hexdigest() != blocks[index]:
                bad_blocks.append(index)
                continue
            seg_start = max(block_start, start)
            seg_end = min(block_end, end)
            payload = chunk[seg_start - block_start:seg_end - block_start]
            spool.write(payload)
            h.update(payload)
            total += len(payload)
            _merge_segment(segments, seg_start, seg_end)
        spool.seek(0)
    except BaseException:
        spool.close()
        raise

    metadata = {
        "block_size": block_size,
        "volume_size_bytes": size,
        "block_count": len(blocks),
        "requested": {"start": start, "end": end, "length": end - start},
        "blocks_examined": last - first + 1,
        "blocks_read": reads,
        "max_reads_per_block": 2,
        "available_segments": segments,
        "bad_blocks": bad_blocks,
        "bytes_returned": total,
        "data_sha256": h.hexdigest(),
    }
    return RangeResult(metadata=metadata, spool=spool, data_sha256=h.hexdigest())


def iter_b64(spool: BinaryIO, *, chunk_size: int = 48 * 1024):
    """把 spool 流式编码为 base64 片段（48 KiB 的整数倍不会产生中间 padding）。"""
    while True:
        chunk = spool.read(chunk_size)
        if not chunk:
            break
        yield base64.b64encode(chunk).decode("ascii")


def iter_raw(spool: BinaryIO, *, chunk_size: int = 64 * 1024):
    while True:
        chunk = spool.read(chunk_size)
        if not chunk:
            break
        yield chunk
