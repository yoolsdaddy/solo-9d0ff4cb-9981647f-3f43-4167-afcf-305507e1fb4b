# GPT 灾备数据盘副本服务

灾备值班员从**同一块本地只读 RAW 母盘**生成多份数据盘副本的 FastAPI 服务。
每份副本使用独立的新磁盘 GUID 与分区 PARTUUID，挂载后可用 PARTUUID 区分各份副本；
服务按题目约束固定 **512 字节扇区、128 个分区项、每项 128 字节**，
对主备两份 GPT 表做裁决、重建与 CRC32 校验，并提供**按副本号分段读取**与**整盘下载**，
两种读取的重叠字节保证一致。

- 技术栈：Python 3.11 + FastAPI + Uvicorn + 纯标准库 GPT/CRC 实现（`app/gpt.py`）
- 启动方式：Docker Compose（推荐）或本地 `uvicorn`
- 自带 32 MiB 确定性演示样盘 `data/sample-master.raw`（3 个分区，含中文名与可读内容标记）
- 交互式文档：`http://localhost:8080/docs`（Swagger 资源已本地化，离线可开）
- 值班控制台：`http://localhost:8080/demo`（浏览器内完成生成、GUID 核对、重叠比对）

---

## 1. Docker Compose 启动（交付标准方式）

```bash
cd /workspace
docker compose up --build
```

启动后：

| 入口 | 地址 | 说明 |
| --- | --- | --- |
| Swagger /docs | http://localhost:8080/docs | 可直接 Try it out 演示样盘 |
| 值班控制台 | http://localhost:8080/demo | 图形化核对 GUID 与重叠字节 |
| ReDoc | http://localhost:8080/redoc | 只读 API 文档 |
| 健康检查 | http://localhost:8080/healthz | 含母盘双表状态 |

Compose 将仓库内 `./data` 绑定到容器 `/app/data`：

- `./data/sample-master.raw` 即随服务提供的演示母盘（Docker 构建时也会在镜像内生成一份）；
- 生成的副本落在宿主机 `./data/copies/copy-0001.raw`、`copy-0002.raw ...`，
  元数据与 SHA256 记录在 `./data/copies/registry.json`，重启容器不丢；
- 容器内置 healthcheck 访问 `/healthz`。

### 处理值班员自己的母盘

把母盘放到宿主机（例如 `/srv/dr/master.raw`），在 `docker-compose.yml` 中增加只读挂载
并改环境变量：

```yaml
environment:
  MASTER_RAW_PATH: /masters/master.raw
volumes:
  - ./data:/app/data
  - /srv/dr/master.raw:/masters/master.raw:ro   # 母盘以只读方式挂入
```

服务代码始终以 `rb`（`O_RDONLY` 语义）打开母盘，任何生成流程都只写副本文件，绝不写母盘。

---

## 2. 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 scripts/make_sample_master.py          # 已随仓库提供 data/sample-master.raw，可跳过
bash run_local.sh                              # 监听 0.0.0.0:8000
# 或： python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

可用环境变量覆盖配置（见 `app/config.py`）：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `MASTER_RAW_PATH` | `<仓库>/data/sample-master.raw` | 本地 RAW 母盘路径 |
| `COPY_STORE_DIR` | `<仓库>/data/copies` | 副本与 registry 目录 |
| `MAX_RANGE_BYTES` | `67108864` | 单次分段读取最大字节数 |
| `MAX_BATCH` | `16` | 单次 POST 最多生成份数 |
| `MAX_TOTAL_COPIES` | `100` | 副本总数上限 |
| `REBUILD_SCAN_DELAY` | `0` | registry 丢失/损坏后，后台逐盘重建时每盘扫描前的等待秒数（仅用于演示重建窗口，生产保持 0） |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | 监听地址 |

---

## 3. registry.json 丢失/损坏的灾备语义（核心）

服务启动时先尝试把 `registry.json` 作为**完整注册表**加载；文件缺失或 JSON/结构无法解析时，
不阻塞启动，而是进入后台逐盘重建（与原扫盘相同的规则：按 `copy-NNNN.raw` 文件名取副本号、
重新解析 GPT 主备表、以有效表为源恢复元数据）。注册表有三种状态，可在
`GET /healthz` 的 `registry` 字段查看：

| 状态 | 含义 |
| --- | --- |
| `ready` | 完整注册表可用（空库且目录下没有任何镜像时直接 ready，**无需扫盘即可生成首份副本**） |
| `rebuilding` | 后台守护线程正在逐盘扫描；重建期间绝不写注册表，扫到一半的清单只存在于内存 |
| `failed` | 扫描线程异常中断；单盘按需取数仍可用，整库操作继续 503，重启后重新扫描 |

重建期间的访问规则：

| 请求 | 重建期间行为 |
| --- | --- |
| `GET /api/v1/copies/{n}`（详情） | **按需只扫描请求的那一块盘**，另一块盘还在检查也能立即取到；结果缓存，后台扫到同盘时复用 |
| `GET /api/v1/copies/{n}/partitions`、`/verify`、`/range`、`/download` | 同上，均按单盘按需扫描提供服务 |
| `GET /api/v1/copies`（整库列表） | 返回 **503 `REGISTRY_REBUILDING`**（带扫描进度与 `Retry-After: 1`） |
| `POST /api/v1/copies`（批量生成） | 返回 **503**：剩余名额与下一个副本号只能按完整清单计算，不能按半份清单放行 |

全部盘扫描完成后，完整清单经 `registry.json.tmp` **原子替换**为 `registry.json`，
状态翻转为 `ready`；此后剩余名额 = `MAX_TOTAL_COPIES - 完整清单数量`，
下一个副本号 = 完整清单最大号 + 1（重建中生成的恢复记录不会让编号从 1 重来）。

中断与重启保证：

- 重建成功前不写任何注册表文件（含半成品 `.tmp`，启动时发现的残留 `.tmp` 会被删除），
  因此重建中断（进程被杀/断电）后，扫到一半的内存清单随之消失，**不会被误当成完整注册表**；
- 再次启动仍从损坏/缺失状态重新全量扫描，期间依旧可以先按需取单盘；
- 假定重建期间没有外部进程改动副本目录，启动时对 `copy-*.raw` 做一次快照作为扫描全集。

`/demo` 值班控制台顶部新增“注册表状态”面板：重建中自动轮询进度、解释 503，
并提供“直接按副本号取盘”输入框，可在整库列表不可用时直接查详情、读区间、下载。

### 重建演练（真实 HTTP 实测脚本）

```bash
# 自动：造 3 份副本 -> 损坏注册表并制造扫描卡住窗口 -> 验证取盘/503
#       -> 扫描途中 SIGKILL 模拟中断 -> 重启验证单盘可取、完整清单恢复后编号接续
bash scripts/run_rebuild_demo.sh
```

---

## 4. 主备 GPT 裁决规则（核心）

服务对母盘的主表（LBA1 头 + LBA2..33 数组）与备份表（尾部 32 扇区数组 + 末扇区头）
分别做：签名/版本/结构约束检查 → 头 CRC32（CRC 字段清零、覆盖 92 字节）→
分区项数组 CRC32（128×128 字节）→ 分区 LBA 边界检查。

| 母盘状态 | 裁决 | 生成行为 | HTTP |
| --- | --- | --- | --- |
| 主备都有效且逐字节一致 | `both-consistent`，以主表为源 | 正常生成 | 201 |
| 仅主表有效（备份坏） | `primary-only`，以主表重建 | 生成并重建备份表 | 201 |
| 仅备份表有效（主表坏） | `backup-only`，以备份重建主表 | 生成并重建主表 | 201 |
| 两份都坏 | `BOTH_TABLES_BAD` | **拒绝生成**，返回双方具体原因 | 409 |
| 两份都有效但内容不一致 | `TABLES_INCONSISTENT` | **拒绝生成**，定位首个差异字段/偏移 | 409 |

每份副本：

1. 整盘流式逐字节拷贝母盘（分区数据、间隙字节全部保留）；
2. 分配全新 `uuid4` 磁盘 GUID；每个已用分区分配全新 `uuid4` 唯一 GUID（PARTUUID）；
   分区**类型 GUID、起止 LBA、属性、UTF-16LE 名称、槽位**保持不变；
3. 重写保护 MBR（LBA0，`0xEE`）、主/备 GPT 头与两份分区项数组，CRC32 全部重算；
   主备数组逐字节相同、头字段除 MyLBA/AlternateLBA/头 CRC 外一致；
4. 落盘后立即重新解析副本自检（`/verify` 等价逻辑），不过则整批失败；
5. 记录 SHA256 与元数据到 `registry.json`。

GPT GUID 在磁盘上是混合端序（Data1/2/3 小端），本项目用 `uuid.UUID(bytes_le=...)`
正确转换；分段读出的 16 字节可按同一规则解码核对。

关键绝对偏移（512B 扇区）：

- 磁盘 GUID：主头内偏移 56 → 整盘 **568**（备份头在 `(N-1)*512+56`）；
- 分区 `k` 的 PARTUUID：`1024 + k*128 + 16`（如 slot0 = **1040**）；
- 分区 `k` 类型 GUID：`1024 + k*128`；
- 分区数据起始：`start_lba * 512`（元数据接口直接给出 `payload_offset`）。

---

## 5. API 一览

| 方法与路径 | 作用 |
| --- | --- |
| `GET /healthz` | 健康检查 + 母盘双表状态 + 副本数 + 注册表重建状态（`registry.state`/进度） |
| `GET /api/v1/master` | 母盘体检、主备摘要、裁决结论、分区与偏移 |
| `POST /api/v1/copies` |  Body `{"count": 2}` 生成一批副本（201 返回全部元数据）；注册表重建中返回 503 |
| `GET /api/v1/copies` | 副本清单；注册表重建中返回 503 `REGISTRY_REBUILDING` |
| `GET /api/v1/copies/{n}` | 副本 #n 完整元数据（新 GUID、SHA256、来源表）；重建中按需单盘扫描，立即可用 |
| `GET /api/v1/copies/{n}/partitions` | 副本分区表（含各 GUID 字段字节偏移）；重建中同样按需可取 |
| `GET /api/v1/copies/{n}/verify` | 重新解析副本，核验主备 CRC32 与一致性；重建中同样按需可取 |
| `GET /api/v1/copies/{n}/range?offset=0&length=512` | 分段读取原始字节（`application/octet-stream`），带 `Content-Range`、`X-SHA256`；重建中同样按需可取 |
| `GET /api/v1/copies/{n}/download` | 整盘 RAW 下载（`attachment`，原生支持 `Range` → 206）；重建中同样按需可取 |

错误响应统一为 `{"detail": {"code": "...", "message": "...", ...}}`。
注册表重建中的 503 额外携带 `state`、`rebuild_scanned`、`rebuild_total` 进度与 `Retry-After: 1` 响应头；
文件存在但 GPT 无法解析的副本号返回 404 `COPY_UNREADABLE` 并说明原因。

### /docs 演示手顺（curl 版）

```bash
# 1) 看样盘裁决（应为 both-consistent，3 个分区）
curl -s http://localhost:8080/api/v1/master | python3 -m json.tool

# 2) 生成两份副本
curl -s -X POST http://localhost:8080/api/v1/copies \
  -H 'Content-Type: application/json' -d '{"count":2}' | python3 -m json.tool

# 3) 按副本号读磁盘 GUID（偏移 568，16 字节），按 GPT 混合端序解码应等于元数据 disk_guid
curl -s "http://localhost:8080/api/v1/copies/1/range?offset=568&length=16" | xxd

# 4) 读副本 1 的 slot0 PARTUUID（偏移 1040）
curl -s "http://localhost:8080/api/v1/copies/1/range?offset=1040&length=16" | xxd

# 5) 下载整盘并与分段读取做重叠比对
curl -s -o copy1.raw http://localhost:8080/api/v1/copies/1/download
curl -s "http://localhost:8080/api/v1/copies/1/range?offset=2048&length=2048" -o seg.bin
cmp -n 2048 <(dd if=copy1.raw bs=1 skip=2048 count=2048 2>/dev/null) seg.bin && echo OVERLAP-OK

# 6) 副本自检
curl -s http://localhost:8080/api/v1/copies/1/verify | python3 -m json.tool
```

也可以直接打开 http://localhost:8080/demo ，页面会把上述步骤做成按钮，
并在浏览器内自动解码 GUID、比对 `/range` 与 `/download` 同区间字节。

### 故障母盘演练

```bash
python3 scripts/make_fixtures.py --outdir /tmp/gpt-fixtures
# 生成：sample-master.raw / bad-primary-header.raw / bad-primary-entries.raw
#       both-bad.raw / inconsistent.raw / manifest.json
MASTER_RAW_PATH=/tmp/gpt-fixtures/bad-primary-header.raw \
COPY_STORE_DIR=/tmp/gpt-fixtures/store-bad \
  python3 -m uvicorn app.main:app --port 8000
# 随后 POST /api/v1/copies 仍可成功（以备份表重建）；
# 换成 both-bad.raw 或 inconsistent.raw 时 POST 返回 409 与原因。
```

---

## 6. 目录结构

```
/workspace
├── app/
│   ├── gpt.py            # GPT 常量/CRC32/GUID 端序/解析校验/裁决/MBR+头+数组构建/定点写入
│   ├── sample.py         # 确定性 32MiB 演示样盘生成（3 分区 + 内容标记）
│   ├── copies.py         # 新 GUID 方案、流式整盘拷贝、GPT 重建、副本自检/SHA256
│   ├── store.py          # 副本落盘 + registry.json 状态机（ready/rebuilding/failed）、后台逐盘重建、按需单盘扫描
│   ├── config.py          # 环境变量配置（含 REBUILD_SCAN_DELAY）
│   ├── main.py           # FastAPI 路由、本地 /docs、/demo、异常与状态码（重建期 503/404 门禁）
│   └── static/
│       ├── demo.html     # 值班控制台（无依赖原生 JS，含注册表状态面板与按号取盘）
│       └── swagger/      # 本地化 Swagger UI 资源（离线 /docs）
├── scripts/
│   ├── make_sample_master.py  # 生成样盘 CLI（Docker 构建也调用）
│   ├── make_fixtures.py       # 构造坏主表/双坏/不一致夹具
│   ├── run_live_check.sh      # 一键起 4 个真实 uvicorn 并跑 HTTP 实测（91 项）
│   └── run_rebuild_demo.sh    # 注册表重建演练：扫描卡住取盘 + 中断重启名额/编号实测
├── tests/
│   ├── test_gpt_core.py  # 核心/裁决/重建单测（15 项）
│   ├── test_api.py       # TestClient API 测试（11 项）
│   ├── test_rebuild.py   # 注册表重建/按需取盘/中断重启/名额编号测试（12 项）
│   ├── e2e_http.py       # 对运行中服务的 91 项真实 HTTP 检查
│   └── e2e_rebuild.py    # 重建窗口与恢复的 16 项真实 HTTP 检查
├── data/
│   └── sample-master.raw      # 随服务交付的演示母盘（32 MiB，sha256 见交付报告）
├── docs/
│   ├── pytest-output.txt       # 38 项测试通过的原始记录
│   ├── live-check-output.txt   # 91 项真实 HTTP 实测原始记录
│   ├── rebuild-demo-output.txt # 重建演练（16 项 HTTP + 中断重启）原始记录
│   └── DELIVERY_REPORT.md      # 实现说明 / 实测结果 / 余项
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── run_local.sh
├── .dockerignore / .gitignore
```

---

## 7. 测试与自检

```bash
# 单元 + API 测试（测试依赖见 requirements-dev.txt：pytest、httpx、PyYAML）
python3 -m pip install -r requirements-dev.txt
python3 -m pytest tests/ -q

# 真实 uvicorn 多实例端到端（自动生成夹具、起停 4 个服务、91 项断言）
bash scripts/run_live_check.sh

# 注册表重建端到端（扫描卡住取盘、503 门禁、SIGKILL 中断重启、名额与编号接续）
bash scripts/run_rebuild_demo.sh
```

最近一次交付环境的实测结果与关键数值见 [`docs/DELIVERY_REPORT.md`](docs/DELIVERY_REPORT.md)。
