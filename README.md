# K8s 测试命名空间清退留存演练（ns-retain-drill）

值班员清退测试命名空间时，**指定 PVC 的数据要留下**，其余卷随环境回收。本服务用
FastAPI + 文件模拟集群 + SQLite 进度，完整演练这一流程：开单 → 逐卷留存并独立读回
校验 → 按 PV 回收策略删除 → 删除命名空间 → 凭单号读回数据。留存卷可**按字节区间回读**：
64 KiB 分块摘要决定哪些块可信，坏块被剔除，只返回通过校验的原字节。另支持删除丢包注入、
摘要落盘失败注入、重启核对续办、按开单 UID 清理（同名重建不受影响）。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
```

数据（模拟集群、留存副本、SQLite）持久化在命名卷 `drill-data` 中，容器重启不丢进度。

### 本地运行

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
DATA_DIR=./data .venv/bin/uvicorn app.main:app --port 8000
```

### 自测（三套，共 126 项断言）

```bash
python3 -m pip install -r requirements.txt httpx
python3 tests/unit_reader.py     # 13 项：摘要清单自校验、有界缓冲
python3 tests/selftest.py        # 44 项：清退/留存/丢包/重启核对
python3 tests/range_selftest.py  # 69 项：分块摘要、区间回读、坏块、旧留存补记、摘要篡改
```

## 演练流程（全部可在 /docs 操作）

1. `POST /sim/seed` 造一个命名空间和若干已停写绑定卷（文件保存，可指定 PV 回收策略）。
2. `POST /tickets` 开单：`{"namespace": "demo", "retain_pvcs": ["data-a"]}`（至少一个）。
   开单时快照命名空间 UID、全部 PVC 的 UID/大小/sha256，记录基线字节数。
3. 可选：`POST /sim/fault` `{"drop_delete_responses": 1}` 注入删除丢包
   （服务端生效但回包丢失）。
4. `POST /tickets/{id}/advance` 推进清理；`GET /tickets/{id}` 查看进度、阻塞原因、
   存储水位（baseline / cap / current / peak）。
5. 丢包后工单阻塞并注明“结果未明”；再次 advance 或**重启服务**即自动核对：
   目标已消失则标记确认（**不重发**），仍在才重发。
6. `DONE` 后 `GET /tickets/{id}/retained/{pvc}` 凭单号读回所选数据。

## 区间回读（留存卷部分损坏时）

值班员拿到单号、PVC 名和字节区间后，调用 `POST /tickets/{id}/range`：

```json
{"pvc_name": "data-a", "start": 131000, "end": 200000, "encoding": "base64"}
```

- 起点计入（`start`），终点不计（`end`），即 `[start, end)`。
- **同一次响应内**，元数据先于正文：`metadata.available_segments` 列出区间内可用字节段，
  `metadata.bad_blocks` 列出覆盖区间内的坏块号（64 KiB 块号，从 0 起）。
- 随后按偏移顺序返回**通过块摘要校验的原字节**；坏块整块剔除，不返回其中任何字节。
- 只读取与区间相交的块；每块最多读两遍（实测每块一遍）；正文先进有界 spool，
  内存缓冲上限 256 KiB，超出自动落临时文件后再流式输出。
- `encoding=base64`（默认）返回单个 JSON：`{"metadata":…,"encoding":"base64","data_base64":"…"}`，
  适合在 /docs 直接查看；`encoding=raw` 返回原始字节，元数据在 `X-Range-Metadata` 响应头。
- 没有任何可用字节时仍返回 200，正文为空、`available_segments: []`。
- 旧留存（没有摘要文件）首次回读时，先核对**开单时记录的整卷 SHA-256**，相符才补记摘要；
  不符则返回 409「无法确认可信区段」，不补记、不返回任何字节。
- 摘要已就绪后若文件缺失或自校验失败，同样返回 409，不做隐式整卷重算；需显式调用
  `POST /tickets/{id}/retained/{pvc}/digests/rebuild`，整卷核对通过后才重建。

演练坏块：`POST /tickets/{id}/retained/{pvc}/corrupt` `{"offsets": [131100]}`（翻转一位）。
演练旧留存：`POST /tickets/{id}/retained/{pvc}/to-legacy`（删除摘要文件并置 `digest_state=legacy`）。

## 需求映射

| 要求 | 实现 |
| --- | --- |
| /docs 填工单号、PVC 名、字节区间 | `POST /tickets/{tid}/range`，`RangeReadRequest`（`start`/`end`/`pvc_name`/`encoding`） |
| 起点计入、终点不计 | 读取循环按 `[start,end)` 裁切；首/末字节与整卷切片逐字节比对 |
| 同一响应先列可用段与坏块号、再给原字节 | `metadata.available_segments` + `metadata.bad_blocks` 位于 JSON 前部，正文随后；坏块整块剔除 |
| 只返回通过校验的原字节 | 每块与 64 KiB 摘要比对，坏块一个字节都不返回 |
| 新留存随整卷校验保存 64 KiB 分块摘要 | `_verify_retained` 一次有界读取同时算整卷与逐块摘要；`block-digests.json` 原子落盘 |
| 摘要未存妥前不得删除原 PVC | `digest_state` 必须为 `ready` 才发删除；落盘失败则阻塞并保留源卷（可故障注入验证） |
| 旧留存无摘要：首次回读先核对整卷 SHA-256 | `_ensure_digests`：先整卷核对开单快照，相符才补记 `block-digests.json` |
| 核对失败报无法确认可信区段 | `UntrustedRangeError` → 409，`digest_state=failed`，不返回未核实字节 |
| 摘要元数据损坏 | 就绪后摘要缺失/不自洽也报 409；仅显式 `.../digests/rebuild` 可在整卷核对后重建 |
| 摘要就绪后只读覆盖区间的块 | `blocks_examined = last-first+1`，不扫描区间外块 |
| 每块最多读两遍 | `read_block(max_attempts=2)`；正常一遍读满，短读至多补读一次，元数据 `blocks_read`/`max_reads_per_block` 可核 |
| 正文缓冲最多 256 KiB | `SpooledTemporaryFile(max_size=262144)`，超出落盘，单元测试断言 `_rolled` |
| /docs 指定命名空间 + ≥1 个保留 PVC | `POST /tickets`，`retain_pvcs` `min_length=1` |
| 推进清理、查看进度与阻塞原因 | `POST /tickets/{id}/advance`；`GET /tickets/{id}` 返回阶段、`blocked_reason`、逐步 ops |
| 文件保存已停写绑定卷 | `data/cluster/pvs/<pv>/data.bin` + `meta.json`（`stopped_writing: true`） |
| 按 PV 回收策略处理 PVC 删除 | Delete 删数据 / Recycle 清空转 Available / Retain 保留转 Released（`simcluster._remove_pvc_locked`） |
| 模拟删除生效后丢回包 | 故障注入计数器：删除落盘后抛 `DroppedResponseError`，操作记为 `unknown` |
| 独立读回确认后才删源 PVC | 留存副本落在集群目录之外，sha256 与**开单快照**比对通过（`verified`）且摘要就绪后才发删除 |
| 合计字节 ≤ 开单基线 + 最大选中卷 | 逐卷“拷贝→验证→删源”，拷贝前检查 `current+size ≤ cap`，`peak_bytes` 全程记录 |
| 原命名空间与未选卷移除后才完成 | `DONE` 门槛：命名空间不存在且该 UID 下无任何 PVC；Retain 残留的 Released PV 在 `leftover_pvs` 中明示 |
| 凭单号读回所选数据 | `GET /tickets/{id}/retained[/{pvc}]`，DONE 后仍可下载 |
| 进度入 SQLite，重启核对未明删除 | `tickets/pvcs/ops` 三表；启动与每次推进前 `reconcile()`：GET 核对，消失即确认、仍在才重发 |
| 已确认的删除不再发送 | ops 幂等键 `ticket:kind:uid`，`confirmed` 直接短路；审计日志可证每目标仅一条删除 |
| 按开单 UID 清理，同名重建免疫 | 所有删除/查询按开单快照 UID 寻址；重建命名空间 UID 不同，旧单触碰不到 |

## 目录结构

```
app/
  main.py        FastAPI 路由（演练面 + 区间回读 + 模拟端管理面）
  engine.py      清理状态机 + 留存/摘要生命周期 + 区间回读入口
  digests.py     64 KiB 分块摘要：生成、自校验、原子持久化、有界块读取
  reader.py      按区间读取并剔除坏块，有界 spool，base64/raw 流式输出
  simcluster.py  文件模拟集群：命名空间/PVC/PV、回收策略、丢包与坏块注入、审计日志
  db.py          SQLite（WAL），pvcs.digest_state 记录摘要状态（旧库自动补列）
  models.py      请求模型
tests/selftest.py        端到端：清退留存、丢包、重启核对（44 项）
tests/range_selftest.py  端到端：分块摘要、跨坏块区间回读、旧留存补记、摘要篡改（69 项）
tests/unit_reader.py     单元：摘要自校验与有界缓冲（13 项）
Dockerfile / docker-compose.yml
```

## 验证

三套自测共 **126 项断言全通过**（13 + 44 + 69；本地 uvicorn 直跑实测；Docker Compose
配置经语法核对，本沙箱无 Docker 未实际构建）。

`tests/selftest.py`（44 项）要点：

- 注入 1 次丢包 → 删除生效、回包丢失、工单阻塞且原因可读；
- **重启服务** → 启动核对把未明删除标记确认且**不重发**（审计日志每目标仅 1 条删除）；
- 续办推进至 DONE：原命名空间与未选卷移除，Retain 的 PV 保留为 Released；
- 存储峰值**恰好等于** 基线+最大选中卷（逐卷拷贝、验后即删的边界）；
- 凭单号读回 data-a/data-b，sha256 与开单快照一致；
- 同名重建命名空间 UID 不同，旧单重复推进不影响新空间；新空间可独立开单，
  并再次演练 PVC 删除与命名空间删除两次丢包的核对续办。

`tests/range_selftest.py`（69 项）要点：

- 3.5 块卷留存后 `digest_state=ready`、块数正确、整卷摘要与开单快照一致；
- 注入 2 次摘要落盘失败 → 工单阻塞、**源 PVC 仍在**、`delete_state` 仍为 `pending`；
  故障耗尽后自动补记摘要并删除源卷；
- 跨块区间 `[65526, 131097)` 字节与整卷切片逐字节一致（起点计入、终点不计）；
  首/末字节边界、`start==end`/越界 400、负偏移 422；
- 在块 1 翻转一位后请求横跨块 0..2：`bad_blocks=[1]`，可用段为
  `[start, 65536)` 与 `[131072, end)`，返回字节恰为两段原字节拼接，坏块内容零字节泄露；
- 请求完全落在坏块内：200 + 空正文 + 空可用段；
- 旧留存首次回读先整卷核对再补记，`digest_state` 从 `legacy` 变 `ready`，二次回读一致；
- 旧留存整卷核对失败：409「无法确认可信区段」，不生成摘要，重试仍拒绝；
- 大于 256 KiB 的区间回读完整，每块只读一遍（`blocks_read == blocks_examined`）；
- 摘要文件被篡改 → 409 并提示重建；显式 rebuild 整卷核对后恢复；就绪后摘要文件丢失
  不静默重算，同样 409。

## 未完成项 / 限制

- 单进程同步推进；并发推进同一工单靠进程内锁，多副本部署需外部锁/队列。
- 丢包/摘要失败注入计数器在内存中，重启清零（业务进度在 SQLite，不受影响）。
- 坏块判定以“整块摘要不符”为单位：块内任何一位损坏都会丢弃整块可用部分，
  不会做块内更细粒度的恢复；也不做跨副本/纠删码重建。
- 区间回读对单块做至多两遍读取，但没有真正的介质重试退避；块摘要无法区分
  “整卷当前内容”与“摘要就绪后又被改写”，改动会被判为坏块而非静默返回。
- 摘要文件与留存数据同处一个卷目录，没有独立签名；能改文件的人也能同时改摘要，
  因此摘要只防介质/拷贝损坏，不防有写权限的篡改者（真实环境应把摘要存到只读/独立介质）。
- Recycle 策略以“截零”模拟 scrub；未模拟 PV 动态供给、finalizer 卡顿等更多 K8s 细节。
- 拷贝为整文件复制（单卷 ≤64MB 限制），未做分块流式与断点续拷；区间回读需要整卷
  摘要，旧留存首次补记需通读整卷一遍。
- 无认证鉴权；`/sim/*`、`corrupt`、`to-legacy` 是演练管理面，真实环境需隔离。
- 本沙箱无 Docker，镜像未实际构建；Dockerfile/compose 已经静态核对，本地自测以
  uvicorn 直跑验证。
- 本沙箱无 Docker，镜像未实际构建；Dockerfile/compose 已经静态核对，本地自测以
  uvicorn 直跑验证。
