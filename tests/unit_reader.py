"""单元自测：分块摘要清单与有界正文缓冲（不起服务）。

运行：python3 tests/unit_reader.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.digests import (BLOCK_SIZE, build_manifest, hash_file_with_blocks,  # noqa: E402
                         load_digests, validate_manifest, write_digests_durable)
from app.reader import RangeError, read_verified_range  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  PASS  {name}")
    else:
        FAILURES.append(f"{name}: {detail}")
        print(f"  FAIL  {name}  {detail}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="range-unit-"))
    size = BLOCK_SIZE * 5 + 777
    data = os.urandom(size)
    src = tmp / "data.bin"
    src.write_bytes(data)
    whole, blocks, n = hash_file_with_blocks(src)
    check("整卷摘要/块数/大小一致",
          whole == __import__("hashlib").sha256(data).hexdigest()
          and n == size and len(blocks) == 6, f"{n} {len(blocks)}")

    manifest = build_manifest(ticket_id="t", pvc_name="p", pvc_uid="u",
                              size_bytes=size, whole_sha256=whole, blocks=blocks)
    check("清单自校验通过", validate_manifest(manifest, size_bytes=size,
                                              whole_sha256=whole))

    tampered = dict(manifest, blocks=list(blocks))
    tampered["blocks"][2] = "0" * 64
    check("篡改块摘要被拒绝", not validate_manifest(tampered))
    missing = {k: v for k, v in manifest.items() if k != "blocks_sha256"}
    check("缺 blocks_sha256 被拒绝", not validate_manifest(missing))
    check("大小不符被拒绝", not validate_manifest(manifest, size_bytes=size + 1))
    check("整卷摘要不符被拒绝", not validate_manifest(manifest, whole_sha256="0" * 64))

    d = tmp / "retained"
    d.mkdir()
    (d / "data.bin").write_bytes(data)
    write_digests_durable(d, manifest)
    check("落盘后可回读并校验", load_digests(d, size_bytes=size, whole_sha256=whole)
          is not None)
    (d / "block-digests.json").write_text("{not json", encoding="utf-8")
    check("损坏的摘要文件回读为 None", load_digests(d) is None)

    print("\n== 区间读取与正文缓冲 ==")
    res = read_verified_range(src, manifest, 0, size)
    check("整卷区间全部可用", res.metadata["bad_blocks"] == []
          and res.metadata["bytes_returned"] == size)
    check("正文 spool 超过 256 KiB 后落盘（内存缓冲有界）",
          getattr(res.spool, "_rolled", False) is True,
          f"rolled={getattr(res.spool, '_rolled', None)}")
    res.close()

    small = read_verified_range(src, manifest, 10, 100)
    check("小区间不落盘（完全在 256 KiB 内存缓冲内）",
          getattr(small.spool, "_rolled", False) is False)
    check("小区间字节正确", small.spool.read() == data[10:100])
    small.close()

    try:
        read_verified_range(src, manifest, 5, 5)
    except RangeError:
        check("空区间抛 RangeError", True)
    else:
        check("空区间抛 RangeError", False)

    print(f"\n{'=' * 50}")
    if FAILURES:
        print(f"FAILED {len(FAILURES)}/{CHECKS}:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print(f"ALL CHECKS PASSED ({CHECKS})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
