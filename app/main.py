"""K8s 测试命名空间清退留存演练服务。

演练面（/docs 可操作）：
  POST /tickets                       开单：指定待删除命名空间 + 至少一个需保留的 PVC
  GET  /tickets                       工单列表
  GET  /tickets/{tid}                 进度、阻塞原因、存储水位
  POST /tickets/{tid}/advance         推进清理（自动核对未明删除后继续）
  GET  /tickets/{tid}/retained        留存副本清单
  GET  /tickets/{tid}/retained/{pvc}  凭单号读回所选数据
  POST /tickets/{tid}/range           按字节区间回读（分块摘要校验，坏块剔除）
  GET  /tickets/{tid}/retained/{pvc}/digests  查看 64 KiB 分块摘要
模拟端管理面：
  POST /sim/seed    造一个命名空间和若干已停写绑定卷
  GET  /sim/cluster 查看模拟集群现状
  POST /sim/fault   设置接下来 N 次删除“生效但丢回包”
  POST /sim/fault/digest  设置接下来 N 次分块摘要落盘失败
  GET  /sim/fault   查看故障注入配置
  GET  /sim/audit   模拟端审计日志（每次删除一行）
  POST /tickets/{tid}/retained/{pvc}/corrupt  在留存副本上制造坏块
  POST /tickets/{tid}/retained/{pvc}/to-legacy  把留存降级为旧留存（无摘要）
  POST /sim/reset   清空全部演练数据
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse

from .digests import DigestError
from .engine import Engine
from .models import (CorruptRetainedRequest, DigestFaultRequest, FaultRequest,
                     RangeReadRequest, SeedRequest, TicketRequest)
from .reader import (RangeError, UntrustedRangeError, iter_b64, iter_raw)
from .simcluster import ConflictError, NotFoundError

engine: Engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    global engine
    engine = Engine(os.environ.get("DATA_DIR", "./data"))
    resolved = engine.reconcile()  # 重启后核对结果未明的删除
    if resolved:
        print(f"[startup] reconciled {resolved} unknown delete op(s)")
    yield


app = FastAPI(
    title="K8s 命名空间清退留存演练",
    version="1.1.0",
    description="清退测试命名空间时保留指定 PVC 数据：先独立读回校验留存副本并保存 "
                "64 KiB 分块摘要，再按 PV 回收策略删除源卷；支持按偏移区间回读、"
                "坏块剔除、旧留存整卷核对补记、删除丢包注入、SQLite 进度持久化与"
                "重启核对续办。",
    lifespan=lifespan,
)


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ConflictError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RangeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except UntrustedRangeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except DigestError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


# ---------------- 演练面 ----------------
@app.post("/tickets", status_code=201, tags=["tickets"],
          summary="开单：指定待删除命名空间和至少一个需保留的 PVC")
def create_ticket(req: TicketRequest):
    return _guard(engine.create_ticket, req.namespace, req.retain_pvcs, req.note)


@app.get("/tickets", tags=["tickets"], summary="工单列表")
def list_tickets():
    return {"tickets": engine.list_tickets()}


@app.get("/tickets/{tid}", tags=["tickets"], summary="查看进度、阻塞原因与存储水位")
def get_ticket(tid: str):
    return _guard(engine.status, tid)


@app.post("/tickets/{tid}/advance", tags=["tickets"],
          summary="推进清理（先核对未明删除，再续办后续步骤）")
def advance_ticket(tid: str):
    return _guard(engine.advance, tid)


@app.get("/tickets/{tid}/retained", tags=["tickets"], summary="留存副本清单")
def list_retained(tid: str):
    return _guard(lambda: {"ticket_id": tid, "items": engine.retained_items(tid)})


@app.get("/tickets/{tid}/retained/{pvc_name}", tags=["tickets"],
         summary="凭单号读回所选 PVC 的完整数据")
def download_retained(tid: str, pvc_name: str):
    path = _guard(engine.retained_file, tid, pvc_name)
    return FileResponse(path, filename=f"{tid}-{pvc_name}.bin", media_type="application/octet-stream")


@app.get("/tickets/{tid}/retained/{pvc_name}/digests", tags=["range"],
         summary="查看留存卷的 64 KiB 分块摘要（旧留存先整卷核对再补记）")
def get_digests(tid: str, pvc_name: str):
    m = _guard(engine.retained_digest_manifest, tid, pvc_name)
    return {k: v for k, v in m.items() if k != "blocks"} | {
        "blocks_head": m["blocks"][:4],
        "blocks_tail": m["blocks"][-4:],
    }


@app.post("/tickets/{tid}/retained/{pvc_name}/digests/rebuild", tags=["range"],
          summary="显式重建分块摘要：先整卷核对开单快照，相符才写摘要")
def rebuild_digests(tid: str, pvc_name: str):
    return _guard(engine.rebuild_digests, tid, pvc_name)


@app.post("/tickets/{tid}/retained/{pvc_name}/corrupt", tags=["sim"],
          summary="演练：在留存副本的指定偏移翻转一位，制造坏块")
def corrupt_retained(tid: str, pvc_name: str, req: CorruptRetainedRequest):
    return _guard(engine.corrupt_retained, tid, pvc_name, req.offsets)


@app.post("/tickets/{tid}/retained/{pvc_name}/to-legacy", tags=["sim"],
          summary="演练：移除摘要，将该留存降级为“旧留存”（下次回读先整卷核对再补记）")
def to_legacy(tid: str, pvc_name: str):
    return _guard(engine.strip_digests, tid, pvc_name)


@app.post("/tickets/{tid}/range", tags=["range"],
          summary="按字节区间回读：[start,end)，先报可用段与坏块号，再给校验过的原字节")
def read_range(tid: str, req: RangeReadRequest):
    result = _guard(engine.read_range, tid, req.pvc_name, req.start, req.end)
    meta = result.metadata
    if req.encoding == "raw":
        headers = {
            "X-Range-Metadata": json.dumps(meta, ensure_ascii=True),
            "X-Data-Sha256": result.data_sha256,
        }

        def gen_raw():
            try:
                yield from iter_raw(result.spool)
            finally:
                result.close()

        return StreamingResponse(gen_raw(), media_type="application/octet-stream",
                                 headers=headers)
    # base64 模式：元数据在前、正文在后的单个 JSON 响应，便于 /docs 直接查看。
    meta_json = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    prefix = ('{"metadata":' + meta_json + ',"encoding":"base64","data_base64":"').encode()

    def gen():
        try:
            yield prefix
            for piece in iter_b64(result.spool):
                yield piece.encode("ascii")
            yield b'"}'
        finally:
            result.close()

    return StreamingResponse(gen(), media_type="application/json")


# ---------------- 模拟端管理面 ----------------
@app.post("/sim/seed", status_code=201, tags=["sim"], summary="造一个命名空间和若干已停写绑定卷")
def sim_seed(req: SeedRequest):
    return _guard(engine.sim.seed_namespace, req.namespace,
                  [p.model_dump() for p in req.pvcs])


@app.get("/sim/cluster", tags=["sim"], summary="查看模拟集群现状")
def sim_cluster():
    return engine.sim.cluster_dump()


@app.post("/sim/fault", tags=["sim"], summary="设置接下来 N 次删除生效但丢回包")
def sim_set_fault(req: FaultRequest):
    n = engine.sim.set_drop_delete_responses(req.drop_delete_responses)
    return {"drop_delete_responses": n}


@app.get("/sim/fault", tags=["sim"], summary="查看故障注入配置")
def sim_get_fault():
    return engine.sim.get_fault() | engine.get_fail_digest_writes()


@app.post("/sim/fault/digest", tags=["sim"],
          summary="设置接下来 N 次分块摘要落盘失败（源 PVC 必须保留不删）")
def sim_set_digest_fault(req: DigestFaultRequest):
    return {"fail_digest_writes": engine.set_fail_digest_writes(req.fail_digest_writes)}


@app.get("/sim/audit", tags=["sim"], summary="模拟端审计日志")
def sim_audit():
    return {"entries": engine.sim.audit_log()}


@app.post("/sim/reset", tags=["sim"], summary="清空全部演练数据（集群、留存、工单）")
def sim_reset():
    engine.reset()
    return {"reset": True}
