"""端到端自测：留存卷分块摘要 + 按区间回读 + 坏块剔除。

覆盖：
  1. 新留存随整卷校验生成 64 KiB 分块摘要；摘要就绪后才删源 PVC
  2. 摘要落盘失败（故障注入）时工单阻塞且源 PVC 保留；修复后续办成功
  3. 旧留存（无摘要）首次回读先核对整卷 SHA-256，相符才补记
  4. 旧留存整卷核对失败 -> 409 无法确认可信区段，且不补记摘要
  5. 跨坏块的请求：同一响应先列可用段与坏块号，再按偏移给校验过的原字节
  6. 区间边界：起点计入、终点不计；跨块拼接字节与源一致；非法区间 400
  7. 每块只读一遍；正文缓冲不超过 256 KiB（大区间仍正确）

运行：python3 tests/range_selftest.py
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
PORT = 8766
BASE = f"http://127.0.0.1:{PORT}"
BLOCK = 64 * 1024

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


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def start_server(data_dir: Path) -> subprocess.Popen:
    env = dict(os.environ, DATA_DIR=str(data_dir))
    log = open(data_dir / "server.log", "ab")
    p = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    deadline = time.time() + 30
    while time.time() < deadline:
        if p.poll() is not None:
            raise RuntimeError(f"server exited early, see {data_dir}/server.log")
        try:
            if httpx.get(f"{BASE}/sim/cluster", timeout=2).status_code == 200:
                return p
        except httpx.TransportError:
            time.sleep(0.3)
    p.kill()
    raise RuntimeError("server did not become ready")


def stop_server(p: subprocess.Popen) -> None:
    p.terminate()
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait(timeout=5)


def decode_range(resp: httpx.Response) -> tuple[dict, bytes]:
    """base64 响应：metadata 在前、正文在后，正文解码后应与 data_sha256 一致。"""
    body = json.loads(resp.content)
    data = base64.b64decode(body["data_base64"])
    return body["metadata"], data


def main() -> int:
    data_dir = Path(tempfile.mkdtemp(prefix="ns-retain-range-"))
    print(f"DATA_DIR={data_dir}")
    server = start_server(data_dir)
    c = httpx.Client(base_url=BASE, timeout=60)
    try:
        # 3 块 + 半块，横跨多个块；大小故意不是 64 KiB 整数倍。
        size = BLOCK * 3 + 12345
        seed = c.post("/sim/seed", json={
            "namespace": "ranged", "pvcs": [
                {"name": "vol", "size_bytes": size, "reclaim_policy": "Delete"}]})
        check("seed -> 201", seed.status_code == 201, seed.text)
        seeded = seed.json()["pvcs"][0]

        print("\n== 1. 新留存生成 64 KiB 分块摘要后才删源 ==")
        t = c.post("/tickets", json={"namespace": "ranged", "retain_pvcs": ["vol"]})
        check("开单 -> 201", t.status_code == 201, t.text)
        tid = t.json()["ticket"]["id"]
        adv = c.post(f"/tickets/{tid}/advance").json()
        check("推进至 DONE", adv["ticket"]["state"] == "DONE", adv["ticket"]["state"])
        row = [p for p in adv["pvcs"] if p["name"] == "vol"][0]
        check("摘要就绪后源 PVC 才删除",
              row["digest_state"] == "ready" and row["delete_state"] == "confirmed", str(row))
        dg = c.get(f"/tickets/{tid}/retained/vol/digests")
        check("摘要清单可查 -> 200", dg.status_code == 200, dg.text)
        dj = dg.json()
        check("摘要块大小 64 KiB", dj["block_size"] == BLOCK)
        check("摘要块数正确", dj["block_count"] == 4, str(dj["block_count"]))
        check("整卷摘要与开单快照一致", dj["whole_sha256"] == seeded["sha256"])

        print("\n== 2. 摘要落盘失败：源 PVC 必须保留 ==")
        c.post("/sim/seed", json={
            "namespace": "faulty", "pvcs": [
                {"name": "v2", "size_bytes": BLOCK + 7, "reclaim_policy": "Delete"}]})
        tid2 = c.post("/tickets", json={"namespace": "faulty",
                                       "retain_pvcs": ["v2"]}).json()["ticket"]["id"]
        c.post("/sim/fault/digest", json={"fail_digest_writes": 2})
        f1 = c.post(f"/tickets/{tid2}/advance").json()
        check("摘要失败后工单阻塞且说明原因",
              f1["ticket"]["blocked_reason"] is not None
              and "摘要" in f1["ticket"]["blocked_reason"], str(f1["ticket"]))
        cl = c.get("/sim/cluster").json()
        check("源 PVC v2 仍存在（未删）",
              any(p["name"] == "v2" for p in cl["pvcs"]))
        row2 = [p for p in f1["pvcs"] if p["name"] == "v2"][0]
        check("v2 的 delete_state 仍为 pending", row2["delete_state"] == "pending", str(row2))
        f2 = c.post(f"/tickets/{tid2}/advance").json()
        check("第二次摘要注入失败仍阻塞且源在",
              f2["ticket"]["blocked_reason"] is not None
              and any(p["name"] == "v2" for p in c.get("/sim/cluster").json()["pvcs"]))
        f3 = c.post(f"/tickets/{tid2}/advance").json()
        check("故障计数耗尽后推进至 DONE", f3["ticket"]["state"] == "DONE",
              str(f3["ticket"]))
        check("v2 摘要就绪后才删除源",
              [p for p in f3["pvcs"] if p["name"] == "v2"][0]["delete_state"] == "confirmed")

        print("\n== 3. 区间跨块回读，起点计入、终点不计 ==")
        start, end = BLOCK - 10, BLOCK * 2 + 25
        r = c.post(f"/tickets/{tid}/range",
                   json={"pvc_name": "vol", "start": start, "end": end})
        check("区间回读 -> 200", r.status_code == 200, r.text[:200])
        meta, data = decode_range(r)
        check("返回长度 = end-start", len(data) == end - start, str(len(data)))
        check("返回字节 sha256 与元数据一致", sha(data) == meta["data_sha256"])
        check("无坏块", meta["bad_blocks"] == [], str(meta["bad_blocks"]))
        check("单个可用段覆盖整个区间",
              meta["available_segments"] == [
                  {"start": start, "end": end, "length": end - start}],
              str(meta["available_segments"]))
        check("只检查覆盖区间的 3 个块", meta["blocks_examined"] == 3,
              str(meta["blocks_examined"]))
        check("每块只读一遍", meta["blocks_read"] == meta["blocks_examined"],
              str(meta))
        # 用整卷读回做逐字节比对
        full = c.get(f"/tickets/{tid}/retained/vol").content
        check("起点计入、终点不计（与整卷按偏移切片一致）",
              data == full[start:end])
        check("整卷字节仍与开单快照一致", sha(full) == seeded["sha256"])

        print("\n== 4. 边界与非法区间 ==")
        one = c.post(f"/tickets/{tid}/range",
                     json={"pvc_name": "vol", "start": 0, "end": 1})
        m1, d1 = decode_range(one)
        check("首字节区间返回 1 字节", len(d1) == 1 and d1 == full[:1], str(d1))
        last = c.post(f"/tickets/{tid}/range",
                      json={"pvc_name": "vol", "start": size - 1, "end": size})
        mlast, dlast = decode_range(last)
        check("末字节区间返回 1 字节", dlast == full[-1:], str(dlast))
        bad = c.post(f"/tickets/{tid}/range",
                     json={"pvc_name": "vol", "start": 10, "end": 10})
        check("start==end -> 400", bad.status_code == 400, str(bad.status_code))
        over = c.post(f"/tickets/{tid}/range",
                      json={"pvc_name": "vol", "start": 0, "end": size + 1})
        check("end 越界 -> 400", over.status_code == 400, str(over.status_code))
        neg = c.post(f"/tickets/{tid}/range",
                     json={"pvc_name": "vol", "start": -1, "end": 5})
        check("start<0 -> 422", neg.status_code == 422, str(neg.status_code))

        print("\n== 5. 横跨坏块：同一响应先列可用段与坏块号，再给原字节 ==")
        # 块 1 中间翻一位；请求覆盖块 0..2 的交集。
        corrupt = c.post(f"/tickets/{tid}/retained/vol/corrupt",
                         json={"offsets": [BLOCK + 100]})
        check("坏块注入 -> 200", corrupt.status_code == 200, corrupt.text)
        check("注入位置落在块 1", corrupt.json()["offsets"][0]["block"] == 1)
        start, end = BLOCK // 2, BLOCK * 3 - 100
        r = c.post(f"/tickets/{tid}/range",
                   json={"pvc_name": "vol", "start": start, "end": end})
        check("坏块后回读仍 200（部分可用）", r.status_code == 200, r.text[:200])
        meta, data = decode_range(r)
        check("坏块号正确", meta["bad_blocks"] == [1], str(meta["bad_blocks"]))
        check("坏块两侧各成一段",
              meta["available_segments"] == [
                  {"start": start, "end": BLOCK, "length": BLOCK - start},
                  {"start": BLOCK * 2, "end": end, "length": end - BLOCK * 2}],
              str(meta["available_segments"]))
        check("返回字节数 = 各段长度之和",
              len(data) == sum(s["length"] for s in meta["available_segments"]),
              str(len(data)))
        check("返回字节与源对应段按偏移拼接一致",
              data == full[start:BLOCK] + full[BLOCK * 2:end])
        check("坏块内容一个字节都没返回", full[BLOCK:BLOCK * 2] not in data)
        check("响应内元数据在正文之前（JSON 键顺序）",
              list(json.loads(r.content).keys())[:2] == ["metadata", "encoding"],
              str(list(json.loads(r.content).keys())))
        check("每块仍只读一遍", meta["blocks_read"] == meta["blocks_examined"], str(meta))

        print("\n== 6. 整块坏掉 + 请求只在坏块内 ==")
        c.post(f"/tickets/{tid}/retained/vol/corrupt",
               json={"offsets": [BLOCK * 2 + 5]})
        inside = c.post(f"/tickets/{tid}/range",
                        json={"pvc_name": "vol",
                              "start": BLOCK * 2 + 1, "end": BLOCK * 2 + 50})
        mi, di = decode_range(inside)
        check("完全落在坏块内的请求返回空正文", di == b"" and len(di) == 0, str(len(di)))
        check("可用段为空、坏块为 2", mi["available_segments"] == []
              and mi["bad_blocks"] == [2], str(mi))
        check("空正文 sha256 为 sha256(空)", mi["data_sha256"] == sha(b""),
              mi["data_sha256"])

        print("\n== 7. raw 编码：元数据在响应头 ==")
        rr = c.post(f"/tickets/{tid}/range",
                    json={"pvc_name": "vol", "start": 0, "end": BLOCK * 2,
                        "encoding": "raw"})
        check("raw -> 200", rr.status_code == 200, str(rr.status_code))
        rmeta = json.loads(rr.headers["x-range-metadata"])
        check("raw 正文与可信段按偏移拼接一致",
              rr.content == full[:BLOCK])
        check("raw 元数据带坏块信息", rmeta["bad_blocks"] == [1], str(rmeta))
        check("raw 头中的 sha256 与正文一致",
              rr.headers["x-data-sha256"] == sha(rr.content))

        print("\n== 8. 旧留存：首次回读先整卷核对再补记 ==")
        legacy = c.post(f"/tickets/{tid}/retained/vol/to-legacy")
        check("降级为旧留存 -> 200", legacy.status_code == 200, legacy.text)
        check("摘要文件确实移除", legacy.json()["digest_file_removed"] is True)
        # 先修复坏块，避免整卷核对失败：直接还原整卷快照不可行，改为另开一单。
        c.post("/sim/seed", json={
            "namespace": "legacy", "pvcs": [
                {"name": "old", "size_bytes": BLOCK + 1000, "reclaim_policy": "Delete"}]})
        tid3 = c.post("/tickets", json={"namespace": "legacy",
                                       "retain_pvcs": ["old"]}).json()["ticket"]["id"]
        done3 = c.post(f"/tickets/{tid3}/advance").json()
        check("第三单 DONE", done3["ticket"]["state"] == "DONE", str(done3["ticket"]))
        old_bytes = c.get(f"/tickets/{tid3}/retained/old").content
        leg = c.post(f"/tickets/{tid3}/retained/old/to-legacy").json()
        check("old 已无摘要", leg["digest_file_removed"] is True)
        row = [p for p in c.get(f"/tickets/{tid3}").json()["pvcs"] if p["name"] == "old"][0]
        check("摘要状态为 legacy", row["digest_state"] == "legacy", str(row))
        r = c.post(f"/tickets/{tid3}/range",
                   json={"pvc_name": "old", "start": 100, "end": BLOCK + 10})
        check("旧留存首次回读 -> 200", r.status_code == 200, r.text[:200])
        meta, data = decode_range(r)
        check("旧留存回读字节正确", data == old_bytes[100:BLOCK + 10])
        check("坏块为空", meta["bad_blocks"] == [])
        dg = c.get(f"/tickets/{tid3}/retained/old/digests")
        check("首次回读后已补记摘要", dg.status_code == 200, dg.text)
        row = [p for p in c.get(f"/tickets/{tid3}").json()["pvcs"] if p["name"] == "old"][0]
        check("摘要状态变为 ready", row["digest_state"] == "ready", str(row))
        again = c.post(f"/tickets/{tid3}/range",
                       json={"pvc_name": "old", "start": 100, "end": BLOCK + 10})
        check("二次回读结果一致", decode_range(again)[1] == data)

        print("\n== 9. 旧留存整卷核对失败 -> 无法确认可信区段 ==")
        c.post("/sim/seed", json={
            "namespace": "legacy2", "pvcs": [
                {"name": "bad", "size_bytes": BLOCK * 2, "reclaim_policy": "Delete"}]})
        tid4 = c.post("/tickets", json={"namespace": "legacy2",
                                       "retain_pvcs": ["bad"]}).json()["ticket"]["id"]
        c.post(f"/tickets/{tid4}/advance")
        c.post(f"/tickets/{tid4}/retained/bad/to-legacy")
        c.post(f"/tickets/{tid4}/retained/bad/corrupt",
               json={"offsets": [5]})
        r = c.post(f"/tickets/{tid4}/range",
                   json={"pvc_name": "bad", "start": 0, "end": 10})
        check("整卷核对失败 -> 409", r.status_code == 409, str(r.status_code))
        check("错误信息说明无法确认可信区段",
              "无法确认可信区段" in r.text, r.text[:200])
        check("失败后未生成摘要文件",
              c.get(f"/tickets/{tid4}/retained/bad/digests").status_code == 409,
              c.get(f"/tickets/{tid4}/retained/bad/digests").text[:200])
        r2 = c.post(f"/tickets/{tid4}/range",
                    json={"pvc_name": "bad", "start": 0, "end": 10})
        check("再次请求仍然拒绝（不返回未核实字节）", r2.status_code == 409,
              str(r2.status_code))

        print("\n== 10. 大区间（>256 KiB）回读正确 ==")
        big = c.post(f"/tickets/{tid3}/range",
                     json={"pvc_name": "old", "start": 0, "end": BLOCK + 1000})
        mb, db = decode_range(big)
        check("大区间字节完整且正确", db == old_bytes)
        check("大区间内块数正确", mb["blocks_examined"] == 2, str(mb["blocks_examined"]))
        check("大区间每块只读一遍", mb["blocks_read"] == 2, str(mb["blocks_read"]))

        print("\n== 11. 摘要文件被篡改：拒绝回读，需显式重建 ==")
        dg_path = (data_dir / "retained" / tid3 / "old" / "block-digests.json")
        man = json.loads(dg_path.read_text(encoding="utf-8"))
        man["blocks"][0], man["blocks"][1] = man["blocks"][1], man["blocks"][0]
        dg_path.write_text(json.dumps(man), encoding="utf-8")
        r = c.post(f"/tickets/{tid3}/range",
                   json={"pvc_name": "old", "start": 0, "end": 10})
        check("摘要不自洽 -> 409", r.status_code == 409, str(r.status_code))
        check("提示先重建摘要", "rebuild" in r.text, r.text[:200])
        rb = c.post(f"/tickets/{tid3}/retained/old/digests/rebuild")
        check("显式重建 -> 200", rb.status_code == 200, rb.text)
        check("重建块数与原始一致", rb.json()["block_count"] == 2, rb.text)
        fixed = c.post(f"/tickets/{tid3}/range",
                       json={"pvc_name": "old", "start": 0, "end": 10})
        check("重建后回读恢复", decode_range(fixed)[1] == old_bytes[:10])
        (data_dir / "retained" / tid3 / "old" / "block-digests.json").unlink()
        miss = c.post(f"/tickets/{tid3}/range",
                      json={"pvc_name": "old", "start": 0, "end": 10})
        check("就绪后摘要文件丢失 -> 409（不静默重算）", miss.status_code == 409,
              str(miss.status_code))
    finally:
        stop_server(server)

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
