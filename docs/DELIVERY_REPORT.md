# 交付报告：GPT 灾备数据盘副本服务

- 交付日期：2026-12-06（本次迭代：registry.json 灾备重建语义）
- 工作目录：`/workspace`（git 仓库，基线提交 `c1dc802 initial: platform archive`；按约定未提交 commit——任务未要求）
- 一句话结论：**在原 GPT 副本服务全部能力保持不变（26 项老测试 + 91 项 HTTP 实测仍全过）的前提下，新增“registry.json 丢失/无法解析时后台逐盘重建、重建期间按需取单盘、整库操作 503、完整保存后按完整清单算名额与编号”的灾备语义；新增 12 项 pytest（共 38 项全过）与 16 项真实 HTTP 重建实测（全过），并实测了“扫描卡住时取盘”与“重建中断（SIGKILL）后重启的名额和编号”。Docker Compose 交付物齐备；本沙箱无 Docker 守护进程，`docker compose up` 未在本机实际执行（见第 6 节余项）。**

---

## 0. 本次迭代需求对照（registry 灾备）

| 题目要求 | 实现 | 位置 |
| --- | --- | --- |
| registry 丢失/无法解析时，不必扫完所有镜像才能启动 | 启动只尝试加载完整注册表；失败即起后台守护线程重建，主线程立即返回、服务立即可用 | `app/store.py:_try_load_registry/_start_rebuild` |
| 重建期间值班员按副本号查详情、读区间或下载 | 上述 5 个按号接口走 `get_or_scan()`：按需只解析请求的那一块盘（与全量扫描同一 GPT 规则），每盘一把锁、结果内存缓存 | `app/store.py:get_or_scan/_scan_one_file`、`app/main.py:require_copy` |
| 按原扫盘规则检查所请求的镜像，另一块盘还在检查也能取到这块盘 | 按需路径与后台线程共用 `_scan_one_file()`；钩子在单盘锁之外，卡住后台不阻塞按需取盘（实测 E6–E12） | `app/store.py` |
| 假定重建期间无外部进程改动副本目录 | 启动时对 `copy-*.raw` 做一次 glob 快照作为扫描全集，运行期不再重新枚举 | `app/store.py:_snapshot_candidates` |
| 整库列表和批量生成在完整注册表保存成功前返回 503 | `require_registry_ready()` 门禁；503 带 `REGISTRY_REBUILDING`、扫描进度、`Retry-After: 1` | `app/main.py`、`app/store.py:require_ready` |
| 保存后按完整清单计算剩余名额和下一个副本号 | 全量扫描结束→原子 `os.replace` 写注册表→翻转 `ready`；`create_batch` 仅在 ready 后按完整 `_records` 算 max 号与上限差额 | `app/store.py:_rebuild_worker/create_batch` |
| 空库首次启动可直接生成 | 无注册表且目录无镜像时不启动扫描，直接 ready（无注册表文件也能 POST） | `app/store.py:_start_rebuild` |
| 重建中断后再启动仍可先取单盘；扫到一半的清单不能当完整注册表 | 重建成功前不写任何注册表（启动时清掉残留 `.tmp`）；中断后内存清单消失，重启重新全量扫描，期间按需取盘照常、整库操作继续 503 | `app/store.py`、`scripts/run_rebuild_demo.sh` 阶段 2/3 |
| Docker Compose 启动，在 /docs 演示 | compose 增加 `REBUILD_SCAN_DELAY` 演示开关；`/docs`（Swagger）描述新语义，`/demo` 增加注册表状态面板与“按号取盘” | `docker-compose.yml`、`app/main.py`、`app/static/demo.html` |
| 自测扫描卡住时取盘、中断重启后的名额和编号 | `tests/test_rebuild.py` 12 项 + `tests/e2e_rebuild.py` 16 项真实 HTTP + 一键脚本 | `tests/`、`scripts/run_rebuild_demo.sh` |

---

## 1. 需求对照与实现位置

| 题目要求 | 实现 | 位置 |
| --- | --- | --- |
| FastAPI 服务 | FastAPI 0.165 应用，9 个业务路由 + 本地 `/docs` + `/demo` | `app/main.py` |
| 从本地只读 RAW 母盘生成 GPT 副本 | 母盘仅 `open(..., "rb")`；流式整盘拷贝到副本后定点重建 GPT | `app/copies.py:134`、`app/gpt.py` |
| 限定 512B 扇区 / 128 分区项 / 每项 128B | 常量硬约束并在解析时强校验，不符即判该表无效/拒绝 | `app/gpt.py:30-46`、`parse_header_sector` |
| 用 PARTUUID 分辨各份副本 | 每份副本磁盘 GUID 与每个分区 UniqueGUID 全部 `uuid4` 换新；元数据给出字段绝对偏移；`/range` 可按偏移读出并解码核对 | `app/copies.py:46-80`、`app/main.py` |
| 仅一份主备表有效时用它重建 | 四态裁决 `both-consistent / primary-only / backup-only`，以有效表为源重建缺失/损坏的对端 | `app/gpt.py:adjudicate` |
| 两份都坏 → 说明原因并拒绝 | `BOTH_TABLES_BAD`，HTTP 409，返回主/备各自 code 与原因 | `app/gpt.py`、`app/main.py:create_copies` |
| 都有效却不一致 → 说明原因并拒绝 | `TABLES_INCONSISTENT`，逐字节比较数组并定位首个差异（slot/字段/偏移/差异字节数） | `app/gpt.py:compare_consistency` |
| 每副本独立新磁盘+分区 GUID | 每批每副本独立 `uuid4`；跨副本、跨母盘均不同（实测验证） | `app/copies.py:plan_copy` |
| 重建各自通过 CRC32 且相互一致的主备 GPT | 头 CRC（置零覆盖 92B）与数组 CRC（16384B）重算；主备写同一数组；落盘后 `verify_copy_file` 复检 | `app/gpt.py:build_header_sector/build_entry_array`、`app/store.py` |
| 保留分区类型、位置、内容 | 类型 GUID/起止 LBA/属性/名称/槽位原样；整盘字节拷贝，仅覆盖 LBA0/1/2-33 与尾部 GPT 区；测试逐分区比对 payload | `app/copies.py`、`tests/test_gpt_core.py` |
| 按副本号读指定字节范围核对编号 | `GET /api/v1/copies/{n}/range?offset&length`，原始字节 + `Content-Range` + `X-SHA256` | `app/main.py:read_range` |
| 下载整盘 | `GET /api/v1/copies/{n}/download`（FileResponse，附件名，原生 Range/206） | `app/main.py:download_copy` |
| 两种读取重叠字节一致 | 同一落盘文件的两种读路径；91 项实测中对每份副本 5 个区间 + 206 Range 逐一比对 | `tests/e2e_http.py` 场景 A/B |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim，构建期生成样盘，healthcheck）+ `docker-compose.yml`（8080:8000，`./data` 绑定） | 仓库根 |
| /docs 可演示样盘 | 随仓 32MiB 确定性样盘 `data/sample-master.raw`；Swagger 资源 vendor 到 `app/static/swagger/`，容器内 `/docs` 不依赖 CDN | `app/sample.py`、`app/static/` |
| 交付前核对改动 + 实测坏主表与两份副本分段读取 + 写清实现/结果/余项 | 本报告 + `docs/` 两份原始测试记录 + 可复跑脚本 | 本文档 |

---

## 2. 实现说明

### 2.0 注册表状态机与按需取盘（本次新增，`app/store.py`）

- 三态：`ready`（完整注册表可用；空库无镜像直接 ready）/ `rebuilding`（后台守护线程逐盘扫描）/
  `failed`（扫描线程异常；单盘可取、整库操作持续 503，重启恢复）。状态与进度
  （`rebuild_scanned/rebuild_total/rebuild_error`）通过 `/healthz` 的 `registry` 字段对外可见。
- **启动不被扫盘阻塞**：`CopyStore.__init__` 先尝试解析 `registry.json`，任何 JSON/结构/字段错误
  都收敛为“无法解析”→ 快照目录内 `copy-NNNN.raw` → 起 daemon 线程后立即返回。
- **重建期不落盘**：扫描结果只写内存 `_records`；只有全部盘处理完，才在锁内组装完整清单、
  锁外写 `registry.json.tmp` 并 `os.replace` 原子替换，再翻转 `ready`。启动时发现的残留
  `registry.json.tmp`（上次写入中断的半成品）直接删除，杜绝“扫到一半的清单被当完整注册表”。
- **按需单盘扫描**：`get_or_scan(n)` 在 rebuilding 下按 `copy-NNNN.raw` 规则定位并只解析第 n 块盘
  （与后台全量扫描共用 `_scan_one_file`，坏盘抛 `CopyUnreadableError` → HTTP 404 `COPY_UNREADABLE`）；
  每盘一把 `threading.Lock` 去重并发请求，结果进缓存，后台线程扫到同盘时复用、不重复解析。
  钩子 `scan_hook` 与 `REBUILD_SCAN_DELAY` 都在单盘锁之外，后台卡住不影响按需取盘。
- **整库门禁**：`list_records()`/`create_batch()` 调 `require_ready()`，未 ready 即抛
  `RegistryRebuildingError` → 路由层映射 503（含进度与 `Retry-After: 1`）。因此剩余名额与
  下一个副本号永远基于完整清单：恢复后 next 号 = 完整清单 max 号 + 1，不会从 1 重来。
- 并发模型：进程内 `RLock` 保护状态、每盘锁保护按需解析，适配单容器（与原实现的并发边界一致）。

### 2.1 GPT 二进制与 CRC（`app/gpt.py`，约 950 行）

- 布局严格按 512B 扇区推导：LBA0 保护 MBR；LBA1 主头；LBA2–33 主项数组（128×128=16384B=32 扇区）；
  可用区 LBA34..N-35；备份项数组 LBA N-33..N-2；备份头 LBA N-1。
- 头结构 `<8sIIIIQQQQ16sQIII>`（恰好 92B），项结构 `<16s16sQQQ72s>`（恰好 128B），
  模块加载时 `assert` 尺寸，杜绝结构漂移。
- CRC 用标准 IEEE CRC32（`zlib.crc32 & 0xffffffff`），并以检验向量 `crc32("123456789")=0xCBF43926` 锁定。
- GPT GUID 的混合端序用 `uuid.UUID(bytes_le=...)` / `UUID.bytes_le` 处理，
  已用 `010203...10 → 04030201-0605-0807-090a-0b0c0d0e0f10` 验证。
- 体检不抛异常：任何签名/版本/尺寸/LBA/CRC/边界问题都收敛为 `TableStatus(valid=False, code, reason)`，
  使“双坏”也能把两份表的原因都带回给值班员。
- 一致性比较是**严格语义**：两份头的 DiskGUID、可用 LBA、项数/项长必须相同，
  且 16384B 分区项数组逐字节相同；若不同，定位首个差异字节并映射到
  slot / 项内偏移 / 字段名（类型 GUID、PARTUUID、起止 LBA、属性、名称）。

### 2.2 裁决与生成流水线

1. `GET /api/v1/master` 或 `POST /copies` 调用 `gpt.inspect_path()`：只 `seek/read`
   四个必要扇区组（主/备头 + 主/备数组），不把大盘读进内存。
2. `gpt.adjudicate()` 输出 `Decision(source_kind, mode, message)` 或抛 `MasterRejected(code, message)`。
3. `CopyStore.create_batch()` 在锁内连续分配副本号（1,2,3…，持久化 `registry.json`；
   注册表丢失/损坏时不再同步阻塞启动，而是后台逐盘重建，重建期整库操作 503、单盘按需可取，见 2.0）。
4. `copies.generate_copy_file()`：1 MiB 块流式 `shutil.copyfileobj` 整盘拷贝 →
   `r+b` 定点写 MBR/主头/主数组/备数组/备头 → `flush`。
5. `copies.verify_copy_file()` 重新解析落盘副本，要求主备均有效且数组一致；
   再算整盘 SHA256 入注册表。任一副本自检失败则该批返回 400（不会留下“宣称成功”的坏副本）。
6. 副本文件命名 `copy-{号:04d}.raw`；下载文件名 `gpt-dr-copy-{号:03d}.raw`。

### 2.3 两种读取路径的一致性设计

- `/range` 直接 `seek(offset).read(length)` 返回字节，并回显 `Content-Range`、`X-Copy-No`、
  `X-SHA256`（本段字节哈希）；offset/length 做边界与上限校验。
- `/download` 用 Starlette `FileResponse`，同一文件提供整盘下载与原生 `Range`（206）支持。
- 两条路径读的是同一个落盘文件、同一套扇区布局，因此重叠字节天然一致；
  测试仍在 HTTP 层逐区间断言（不是只在代码层假设）。

### 2.4 样盘与演示

- `app/sample.py` 确定性生成 32 MiB 样盘（固定 seed、`uuid5` 派生母盘与分区 GUID）：
  slot0 `灾备主数据`（基本数据，1MiB 起 8MiB）、slot1 `DR-LOG-01`（Linux FS，12MiB 起 4MiB）、
  slot2 `归档副本`（基本数据，20MiB 起 4MiB）。
- 每个分区写起始标记扇区、每 4KiB 带块标记的确定性填充、末尾标记，便于内容核对。
- 样盘文件已生成在 `data/sample-master.raw`（33,554,432 字节，
  SHA256 `1689ea21f6d7689e26b6d6c277b21c3995f8e9cce2c4f6e57aedfd6a2835b204`），
  主备均有效且一致，母盘 DiskGUID `EC1F5926-84D2-5E91-BBB0-42CB1098B776`。
- `/docs` 使用随包 vendor 的 `swagger-ui-dist@5` 资源（`app/static/swagger/`，
  已验证 `GET /docs` 200 且三个静态资源 200），容器内无需访问 CDN；
  `/demo` 是零依赖原生 JS 控制台，可一键生成副本、点选 GUID 偏移读取、浏览器内解码 UUID、
  并自动抓取整盘比对重叠区间。

### 2.5 容器化

- `Dockerfile`：`python:3.11-slim`，先装 `requirements.txt`（fastapi==0.165.2、
  uvicorn[standard]==0.55.0、pydantic==2.14.4，与本机实测版本一致），
  拷贝 `app/`、`scripts/`，构建期执行 `make_sample_master.py` 烤入样盘，
  暴露 8000，带 `urllib` healthcheck，CMD 即实测过的 `uvicorn app.main:app`。
- `docker-compose.yml`：`8080:8000`，环境变量指向 `/app/data/sample-master.raw`
  与 `/app/data/copies`，绑定 `./data:/app/data`（样盘随仓、副本落宿主机），
  `restart: unless-stopped`；注释给出只读挂载外部母盘的写法。
- `.dockerignore` 排除 `.git`、`tests/`、`docs/`、`*.md`、`data/copies/` 等。

---

## 3. 实测结果（均为本环境真实执行）

测试环境：Ubuntu（内核 6.8），Python 3.11.2；系统无 pip/venv，通过 get-pip 装 pip 26.3
到 `/tmp/pyhome` 并安装上述依赖；**本机没有 docker/podman 等容器运行时、无 root**。
原始记录：`docs/pytest-output.txt`、`docs/live-check-output.txt`、`docs/rebuild-demo-output.txt`。

### 3.1 自动化测试：38 passed（原 26 + 新增 12）

命令：`python3 -m pytest tests/ -v` → **38 passed**（15 个核心测试 + 11 个 API 测试 +
12 个注册表重建测试），连跑 3 轮结果稳定。

原 26 项覆盖内容不变（见下）；新增 `tests/test_rebuild.py` 12 项：

1. 空库首次启动直接 ready、无注册表文件也能生成首份副本（#1）；
2. 完整注册表加载不触发扫描；损坏/缺失注册表触发后台重建并原子恢复，恢复记录沿用
   `recovered-from-disk/recovered` 字段且 disk_guid 与原盘一致；
3. 残留 `registry.json.tmp` 半成品启动时被删除、绝不被当作注册表；
4. **扫描卡住时**（钩子阻塞第一块盘）：列表/批量生成 503 且带进度与 Retry-After；
   另一块盘的详情/`/range`（GUID@568、PARTUUID）/整盘下载/`/verify`/`/partitions` 全部 200；
   不存在编号 404；重建期无任何注册表落盘；放行后完整清单恢复、新副本编号接续 #4；
5. 按需先取的盘被后台扫描复用，不重复解析；
6. **重建中断后重启**：第一次实例扫描途中退出（无注册表落盘）→ 第二次实例仍 503 整库、
   仍可按需取单盘 → 完整重建后 `next_copy_no=4`，再生成编号为 4、5 而非从 1 重来；
7. 扫描线程异常（failed 态）：单盘可取、整库持续 503、不伪造注册表，重启后恢复；
8. 名额：重建中即使已知数量为 0 也不放行批量（503）；ready 后按完整清单算剩余名额，
   超额 400 且消息含“剩余名额 N”；
9. 命名合法但内容非 GPT 的盘：按需返回 404 `COPY_UNREADABLE`，且不影响其他盘与最终清单；
10. `/healthz` 暴露 registry 状态与进度。

### 3.2 原自动化测试覆盖（26 项，保持全过）

覆盖：CRC 标准向量；固定结构尺寸；GUID 端序；保护 MBR；坏尺寸拒绝；样盘双表有效/一致/
分区规格；头 CRC 独立重算；两份副本 GUID 全独立且异于母盘、类型/位置/名称/属性保留、
三分区 payload 逐字节一致；固定种子可复现；流式落盘 + `verify_copy_file`；
坏主头（`HEADER_CRC_MISMATCH`）与坏主数组（`ENTRIES_CRC_MISMATCH`）均能以备份重建；
双坏抛 `BOTH_TABLES_BAD`；不一致抛 `TABLES_INCONSISTENT` 且定位 PARTUUID 字段；
TestClient 下全路由、GUID 偏移读取、Content-Range、206 Range、下载重叠、404/400/422、
三种故障母盘 HTTP 409、母盘缺失 503、批次上限 400。

开发中测试真实抓到两个问题并已修复（体现测试有效性）：
1. 头结构 `unpack` 返回 14 个值（含签名），初版解包漏了签名导致所有头解析 PARSE_ERROR——已修正；
2. 磁盘 GUID 的整盘绝对偏移应为 `512+56=568`（初版测试/页面误用头内偏移 56，读到全零）——
   已在 `app/gpt.py` 增加 `PRIMARY_DISK_GUID_BYTE_OFFSET=568` 并同步测试与控制台。

### 3.2 重建真实 HTTP 实测：16 项检查 + 中断重启全过（本次新增）

`bash scripts/run_rebuild_demo.sh` 对**真实 uvicorn 进程**编排三阶段（原始记录
`docs/rebuild-demo-output.txt`）：

1. 空库首次启动直接生成 3 份副本（编号 1–3）；
2. 停服 → 写入损坏 `registry.json` 并留一个伪造的 `registry.json.tmp` 半成品 →
   带 `REBUILD_SCAN_DELAY=2` 重启制造“扫描卡住”窗口 → 跑 `tests/e2e_rebuild.py` 16 项：
   - E1–E5：healthz 显示 `rebuilding(0/3)`；`GET /copies` 与 `POST /copies` 均 503
     `REGISTRY_REBUILDING`，503 带进度且响应头 `Retry-After: 1`；伪造 `.tmp` 启动即被清理；
   - E6–E12：后台尚未扫到的副本 #3，按需详情 200（`recovered-from-disk`）、
     `/range` 读磁盘 GUID@568 与 PARTUUID 解码后与元数据一致、整盘下载 33,554,432 B、
     `/verify` 通过、不存在编号 404；
   - F1–F4：全部扫完后 `ready`、完整清单恢复为 3 份；新副本编号接续 **#4**；
     `MAX_TOTAL_COPIES=5` 下超额申请被 400 拒绝且消息明示“剩余名额 1”。
3. 再次损坏注册表 → 重启 → 确认进入 rebuilding 后 **SIGKILL 模拟断电/崩溃**：
   校验 `registry.json` 仍是损坏文本、无 `.tmp` 残留（半份清单只在被杀死进程的内存里）；
   再启动：整库列表/批量仍 503、按需取 #1 与 #3 均 200、坏号 404；完整重建后
   `next_copy_no=5`、再生成得到 **#5**（共 5 份），证明编号按完整清单接续而非重来。

结果：`检查项 16 个：通过 16，失败 0`，中断重启阶段全部断言通过，脚本退出码 0、无残留进程。

### 3.3 原真实 HTTP 端到端：91 项检查全部通过（回归保持）

`bash scripts/run_live_check.sh` 自动：生成 5 个夹具 → 在 18080/18081/18082/18083
启动 4 个**真实 uvicorn 进程**（不同母盘/不同副本目录）→ 运行 `tests/e2e_http.py`
（httpx 走真实 TCP）→ 清理进程。结果：

```
================ 实测汇总 ================
检查项 91 个：通过 91，失败 0
全部通过 ✅
```

四个场景：

**场景 A（完好样盘，端口 18080，两份副本分段读取）— 61 项**
- 裁决 `both-consistent`，3 分区（含中文名）；`POST /copies {"count":2}` → 201，副本号 1、2。
- 最终一轮随机 GUID（每轮重新生成，以下为 transcript 与落盘 registry 一致的数值）：
  - 副本 #1 DiskGUID `D04FD8E8-BC1F-49DC-8CEC-706A3EA08D08`
  - 副本 #2 DiskGUID `8E3A26C6-44C6-4DDB-9B1B-03479AA72493`
  - 均不同于母盘 `EC1F5926-84D2-5E91-BBB0-42CB1098B776`，且两份互不相同。
- 按偏移分段读取核对编号（HTTP 原始字节 → GPT 混合端序解码 → 与元数据全等）：
  - `GET /range?offset=568&length=16`（磁盘 GUID）两份副本均通过，
    响应 `Content-Range: bytes 568-583/33554432`，`X-SHA256` 与本段哈希一致；
  - 每个分区的 PARTUUID 偏移（slot0=1040、slot1=1168、slot2=1296）逐一读取核对通过，
    类型 GUID 偏移读取与原类型一致（如 slot0 `EBD0A0A2-...`）。
- 内容保留：三份分区的首 512B（`GPT-DR-SAMPLE/v1 ...` 标记）与中部 1024B 区间，
  分段字节与本地母盘同区间**逐字节相等**；两份副本同分区内容互等、同槽位 PARTUUID 互异。
- 整盘下载：两份均 200、长度 33,554,432；整盘 SHA256 与 registry 一致
  （#1 `c601c2c5b296c497…`、#2 `78f0d85216e786d4…`），下载字节与落盘文件一致。
- **重叠一致性**：每份副本比对 5 个区间（`[0,512)`、`[568,584)`、`[1040,1056)`、
  `[1049353,1051401)`、`[20983865,20984198)`）的 `/range` 字节与 `/download` 全量切片，全部相等；
  `GET /download -H 'Range: bytes=2048-4095'` 返回 206 且 `Content-Range: bytes 2048-4095/33554432`，
  body 与 `/range?offset=2048&length=2048` 相同。

**场景 B（坏主表，端口 18081）— 22 项，题目点名的“实测坏主表”**
- 夹具 `bad-primary-header.raw`：主头 MyLBA 字段处 1 字节翻转。服务体检：
  主表 `valid=false, code=HEADER_CRC_MISMATCH`，原因原文
  “primary GPT 头 CRC32 校验失败：存储 `0x95420148`，实算 `0x7BB928A1`”；
  备份表 `valid=true`；裁决 `backup-only`，消息明确“仅备份 GPT 表有效……以备份表重建主表”。
- `POST /copies count=2` → 201，两份副本 `source_table=backup`；
  `/verify` 两份均 `overall_valid=true`、主备有效、数组一致。
- 对两份副本重复磁盘 GUID@568、三个分区 PARTUUID 偏移的分段读取核对，全部与新元数据一致；
  三个分区首扇区内容与**损坏后的夹具母盘**同区间仍逐字节一致（损坏只在主头扇区，不涉分区）；
  range/download 重叠比对通过。
- 最终一轮坏主表重建副本的新 PTUUID：#1 `60D4AE2A-F390-4F38-B074-A25246094E3D`、
  #2 `7F2A1C40-3B9A-48BB-967A-FA91BC1A488E`。

**场景 C（两份都坏，端口 18082）— 5 项**
- 夹具 `both-bad.raw`（主头、备头各翻转 1 字节）：主头 CRC 存储 `0x95420148`/实算 `0xD3F0658D`；
  备头存储 `0xF732D9E0`/实算 `0x19C9F009`，双无效且双方原因都返回；
  裁决 `refuse/BOTH_TABLES_BAD`；`POST` → **HTTP 409**；副本列表保持 0。

**场景 D（都有效却不一致，端口 18083）— 5 项**
- 夹具 `inconsistent.raw`：仅把备份数组 slot0 的 UniquePartitionGUID 改成固定值，
  并重算备份数组 CRC 与备份头 CRC，因此两份表各自 CRC 都合法；
  服务检出“首个差异位于数组字节偏移 16（slot 0 项内偏移 16，字段 UniquePartitionGUID），
  共 16 个字节不同”；裁决 `refuse/TABLES_INCONSISTENT`；`POST` → **HTTP 409**；列表为空。

### 3.4 命令行与第三方交叉验证

- 按 Docker CMD 同款入口 `python3 -m uvicorn app.main:app`（默认配置，端口 18090）冒烟：
  `/healthz` 显示母盘存在、主备 `true`；`/docs` 200 且引用本地
  `/static/swagger/swagger-ui-bundle.js|.css|favicon`，三资源均 200；`/demo` 200；`/` 307→`/docs`。
- curl 实操（默认样盘）：`POST /copies {"count":2}` → 201；副本 #1 元数据 DiskGUID
  `D2CE021D-19AF-4C9A-9B32-A39B3EAB5CB3`；`GET /range?offset=568&length=16`
  返回原始字节 `1d02ced2af199a4c9b32a39b3eab5cb3`，按 GPT 混合端序解码正是
  `d2ce021d-19af-4c9a-9b32-a39b3eab5cb3`（与元数据一致，直观证明“按偏移读字节核对编号”）；
  副本 #2 整盘下载 33,554,432B，与分段区间 `[2048,4096)` 比对 `overlap identical: True`；
  `/verify` → `overall_valid=True`。
- 用 util-linux `blkid -p -o export`（独立于本项目的 GPT 解析器）检查落盘副本：
  最终一轮主服务副本 `copy-0001.raw` 报 `PTTYPE=gpt`、`PTUUID=d04fd8e8-bc1f-49dc-8cec-706a3ea08d08`，
  `copy-0002.raw` 报 `PTUUID=8e3a26c6-…`；坏主表重建副本报 `PTUUID=60d4ae2a-…/7f2a1c40-…`，
  与服务 registry 中的新磁盘 GUID 大小写无关地完全一致——说明重建的 GPT 头被系统工具认可。
- 静态校验：`python3 -m compileall app scripts tests` 通过；PyYAML 解析
  `docker-compose.yml` 通过并断言端口/环境/卷结构。

### 3.5 可复现实验命令

```bash
# 1) 单元 + API + 重建测试（依赖见 requirements-dev.txt：pytest、httpx、PyYAML）
python3 -m pytest tests/ -v

# 2) 一键真实 HTTP 实测（脚本会建夹具、起 4 个 uvicorn、跑 91 项、自动清理）
bash scripts/run_live_check.sh

# 3) 注册表重建实测（扫描卡住取盘 16 项 HTTP + SIGKILL 中断重启名额/编号）
bash scripts/run_rebuild_demo.sh

# 4) 容器方式（在有 Docker 的机器上）
docker compose up --build
# 浏览器打开 http://localhost:8080/docs 与 http://localhost:8080/demo
# 演示重建窗口：把 docker-compose.yml 的 REBUILD_SCAN_DELAY 改为 "2"，
# 删除 data/copies/registry.json 后重启，即可在 /demo 顶部看到 rebuilding 状态并按号取盘
```

---

## 4. 交付前改动核对

- 本次迭代改动文件：
  - 重写 `app/store.py`（状态机 + 后台重建 + 按需单盘扫描 + 门禁异常）；
  - `app/main.py`（`require_copy` 走按需扫描、新增 `require_registry_ready` 503 门禁、
    `/healthz` 暴露 registry 状态、`create_app` 支持注入预置 store 便于测试）；
  - `app/config.py` 与 `docker-compose.yml` 新增 `REBUILD_SCAN_DELAY`；
  - `app/static/demo.html` 新增注册表状态面板、自动轮询与“按号取盘”；
  - 新增 `tests/test_rebuild.py`（12 项）、`tests/e2e_rebuild.py`（16 项 HTTP）、
    `scripts/run_rebuild_demo.sh`；`tests/test_api.py` 测试构造器跟进新配置字段；
  - 文档：`README.md` 新增第 3 节灾备语义并整体顺延章节号；本报告与 `docs/` 三份 transcript。
- 只读性审计不变：应用代码对副本目录的写打开仍是 `copies.py` 的 `open(dst, "wb")` 与
  注册表的原子替换（`registry.json.tmp` → `os.replace`）；母盘路径只以 `"rb"` 打开。
  重建扫描线程只做 `gpt.inspect_path`（只读）。
- 运行时残留已清理：实测副本全部落在 `/tmp/gpt-dr-live/`、`/tmp/gpt-dr-rebuild/`、`/tmp/smoke/`；
  仓库内 `data/copies/` 在 `.gitignore` 中，未纳入交付。
- 后台进程已全部停止：每次实测后 `pgrep -af 'uvicorn app.main'` 均无残留。
- 校验：`python3 -m compileall app scripts tests` 通过；`docker-compose.yml` PyYAML 解析通过；
  demo 页面脚本经 `node --check` 语法校验通过；pytest 连跑 3 轮各 38 passed。
- 未执行 git commit/push（遵循“仅在用户要求时提交”）；如需可按仓库约定补一个
  带 `Co-Authored-By: Claude Code <noreply@anthropic.com>` 的提交。

---

## 5. 设计取舍说明

- **严格一致性**：主备都有效时要求分区项数组逐字节相同。真实环境中若两份表因某次写入
  短暂分叉（且两边 CRC 都自洽），本服务按题目要求拒绝并给出差异定位，把选择权留给值班员，
  而不是静默选一份——这正是题目“都有效却不一致时说明原因并拒绝生成”的语义。
- **GUID 轮换范围**：只换磁盘 GUID 与分区 UniqueGUID（PARTUUID），
  分区类型 GUID 与所有几何/内容不动，保证“用 PARTUUID 分辨副本”的同时不改变磁盘用途。
- **整盘而非仅分区镜像**：采用整盘流式拷贝 + GPT 区定点覆盖，天然保留未分区间隙、
  分区内全部字节与样盘标记；代价是 IO 量等于母盘大小（样盘 32MiB，实测秒级）。
- **同步生成 + 落盘即检**：`POST /copies` 在请求内完成并返回完整元数据，便于 /docs 与脚本演示；
  每个副本落盘后立即独立复检，避免坏副本入库。
- **重建期一致性优先于可用性（整库操作）**：宁可在重建窗口对列表/批量返回 503，也不基于
  扫到一半的清单计算名额或编号，避免超额生成或副本号冲突；而值班员最迫切的单盘取数
  （详情/区间/下载）通过按需扫描保持可用，把“不可用面”压到最小。
- **重建不落盘 + 原子替换**：半成品清单只存在于内存，进程中断即丢弃；注册表唯一落盘时机
  是全量扫描成功后的 `os.replace`，因此“扫到一半的清单”在任何崩溃序列下都不可能被下次启动
  当成完整注册表。

---

## 6. 余项与局限（如实说明）

1. **Docker 未在本沙箱实跑**：环境内无 `docker`/`podman`/`nerdctl` 等运行时、
   无 `/var/run/docker.sock`，当前用户 uid 1001 无 root，无法 `apt install`；
   因此 `docker compose build/up` 没有在本机执行。已做的等价验证：
   compose YAML 结构校验、Dockerfile 所声明的同一启动命令 `uvicorn app.main:app`
   在本机真实运行并通过全部 HTTP 实测、依赖版本即本机实测安装版本、
   Swagger 资源已本地化。**建议在有 Docker 的交付机执行 `docker compose up --build` 做一次冒烟**
   （构建期需访问 PyPI 安装 `requirements.txt`；运行期 `/docs` 不依赖外网 CDN）。
2. **超大母盘的任务化**：当前生成是同步请求，耗时与母盘容量线性相关；
   对 TB 级母盘或大批量副本，建议后续改为异步任务（后台 worker + 任务 ID + 进度查询）、
   断点/增量拷贝与限速。分段读取单次上限默认 64MiB（可用 `MAX_RANGE_BYTES` 调整）。
3. **安全与运维**：服务本身不含鉴权/TLS/审计日志，默认监听容器 8000、Compose 映射 8080；
   生产部署应置于内网反向代理之后并加认证与访问审计。母盘路径目前由单一环境变量配置，
   一次服务对应一块母盘（多母盘可起多实例或后续加母盘注册表）。
4. **注册表与并发**：`CopyStore` 用进程内锁（状态锁 + 每盘锁）+ 原子替换 `registry.json`，
   适合单容器；多副本实例共享同一卷时需要换用数据库/对象存储锁。重建依赖题目假定
   “重建期间无外部进程改动副本目录”，扫描全集为启动时的一次 glob 快照，运行期新放入的
   `copy-*.raw` 不会被本轮重建纳入（重启后纳入）。
5. **GPT 兼容面**：解析器按题目约束只接受 512B 扇区、128 项、128B 项、HeaderSize=92、
   修订版本 1.x；对 4Kn 扇区、更大项数/项长、GPT 修订其他值会给出明确拒绝原因（符合本题范围）。
   未实现 GPT 分区属性的特殊语义处理（原样保留）、未写 UEFI 引导代码（保护 MBR 仅为标准占位）。
6. **测试依赖**：`pytest`/`httpx`/`PyYAML` 仅用于测试与校验，已单列在 `requirements-dev.txt`，
   运行时镜像只装 `requirements.txt`（fastapi、uvicorn、pydantic）；
   `docs/` 下三份 transcript 是本环境输出的原始记录（其中随机 GUID 为当次运行值，
   复跑会变化，但所有断言逻辑与结论稳定）。
7. vendored Swagger 资源取自交付时的 `swagger-ui-dist@5`（js/css/png），
   未附带 `swagger-ui-bundle.js.LICENSE.txt` 与 source map（bundle 头部保留了 license 注释）。
8. **重建扫描成本**：重建与按需扫描都走完整 GPT 体检（只读四个必要扇区组，不载入整盘），
   单盘开销与容量基本无关；但全量重建的盘数等于目录内镜像数，超大规模目录下 ready 翻转时间
   随之线性增长，期间整库操作保持 503（单盘取数不受影响）。`REBUILD_SCAN_DELAY` 仅为演示开关，
   生产默认 0。

---

## 7. 交付物快速验收清单（建议在交付机执行）

```bash
cd /workspace
python3 -m pytest tests/ -q          # 期望 38 passed
bash scripts/run_live_check.sh       # 期望 91/91 PASS，退出码 0，无残留进程
bash scripts/run_rebuild_demo.sh     # 期望 16/16 PASS + 中断重启全断言通过
docker compose up --build            # 期望 8080 健康；浏览器开 /docs、/demo
curl -s http://localhost:8080/api/v1/master | python3 -m json.tool
```

任何一项与预期不符，优先查看 `/tmp/gpt-dr-live/server-*.log`（live 脚本）或
`docker compose logs gpt-dr-copy`。
