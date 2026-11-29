# ID 校验系统亿级数据与万级并发核心优化方案（AI 架构审阅版）

> 文档用途：独立交给其他 AI 或架构师审核。本文不依赖聊天上下文，描述当前问题、
> 目标架构、40GB 任务的数据闭环、节点批量更新、实施顺序、风险与待审核问题。
>
> 日期：2026-11-29（Asia/Shanghai）  
> 当前基线：`main` / `v2026.11.29.6`  
> 当前生产：Python 多进程 + 每进程同步线程，节点原生 HTML 页面。

---

## 1. 一句话目标

把当前“单机可上传 40GB、但执行时会整文件进内存”的程序，渐进升级为：

- 单节点稳定处理 10GB、数千万行；
- 总控稳定管理几十 GB 文件和亿级记录；
- 集群支持万级并发，节点默认容量为 2000 并发；
- 总控保存 40GB 原始文件并切成小分片；
- 多节点按容量动态领取分片并执行；
- 节点只回传全局行索引和结果，不回传账号密码；
- 总控完成幂等汇总、查询和导出；
- 总控升级后可以灰度批量更新节点，失败自动回滚；
- 本地模式与受控节点模式复用同一个执行核心。

---

## 2. 已确认的约束

1. 保留 Python 多进程 + 同步线程，不改协程。
2. 保留“线程负责到底”模型、设备池、IP 池、公共头、重试、Web 复核和分类逻辑。
3. 设备、线程和任务队列不跨进程共享；总控只在分片层面调度节点。
4. 节点保留原生 HTML；总控使用 Vue 3 + TypeScript。
5. 节点同时支持：
   - `local`：本地页面直接运行；
   - `managed`：连接总控、领取分片、上报结果。
6. 运行中禁止切换模式。
7. 总控保存原始任务文件和最终结果。
8. 节点默认只返回 `row_id + result`，不返回账号密码。
9. 所有改造必须可分阶段测试和回滚，不能一次性推倒重写。
10. 节点默认总并发为 2000，由多进程平均拆分为同步线程；并发是容量上限，不是
    无条件创建 2000 个工作线程。
11. 集群万级并发通过多节点横向扩展，例如 5 节点 × 2000；总控不执行协议计算。

### 2.1 容量目标与定义

| 指标 | 第一目标 | 说明 |
|---|---:|---|
| 单任务源文件 | 40GB | 后续可扩到多文件任务 |
| 单任务记录数 | 1 亿级 | 实际行数由平均行长决定，40GB 不固定等于 1 亿行 |
| 节点默认总并发 | 2000 | `total_threads`，按有效进程数拆分 |
| 集群目标并发 | 10,000+ | 例如 5×2000，节点可继续横向扩容 |
| 节点执行模型 | 多进程 × 同步线程 | 不使用协程，不跨进程共享线程任务 |
| 结果上报 | 100～1000 条/批 | 以字节和时间双阈值刷批 |
| 分片大小 | 256MB～1GB | 同时受行数阈值约束 |

这里的“并发”指正在执行或等待网络 I/O 的工作线程上限，不等于每秒请求数。实际
吞吐由上游延迟、代理质量、CPU 密码学开销、网络带宽和目标服务限流共同决定。

### 2.2 当前代码与 Python 环境基线

以下为 2026-11-29 在仓库中实际检查得到的事实。评审时应以这些事实为现状，不能
把本文后续提出的 PostgreSQL、Vue、NodeAgent 或 updater 误认为已经实现。

#### Git 与生产版本

| 项目 | 当前值 |
|---|---|
| 仓库分支 | `main` |
| 当前已部署业务代码基线 | `8a65f2d6b6319a3db5801bd1b0711d10817afdea` |
| 页面版本 | `v2026.11.29.6` |
| 当前入口 | `web.py` |
| 当前端口 | `8600` |
| 服务方式 | systemd 直接运行 `.venv/bin/python web.py` |
| Web 框架 | 无 Flask/Gunicorn；使用标准库 `ThreadingHTTPServer` |
| 节点控制模式 | 只有当前本地 Web 模式；managed/NodeAgent 尚未实现 |

#### 当前代码结构

```text
web.py（3931 行）
  ├─ 原生 HTML/CSS/JS 页面
  ├─ 配置持久化、上传、任务启停、状态、分页结果、历史任务
  └─ ThreadingHTTPServer

run_mp.py（555 行）
  ├─ 多进程 job 构建
  ├─ 子进程启动/停止
  └─ 进程状态与结果汇总

simple.py（2148 行）
  ├─ 当前生产同步线程 worker
  ├─ 账号读取和延迟重试
  ├─ 设备/IP/公共头生命周期
  └─ GSA、Web 复核和结果分类

fastcheck/
  └─ GSA/IDMSA/SRP/TLS、状态映射和协议实现

gsafast/
  └─ 设备、代理、进程内 IP 池和 worker 辅助

upload_store.py（419 行）
  └─ 40GB 分片上传、会话恢复、校验和 ZIP 流式解压

simple_async.py（636 行）
  └─ 异步实验实现，不是当前 Web 生产入口
```

当前业务主链为：

```text
web.py → run_mp.py → simple.py → fastcheck/ + gsafast/ippool.py
```

#### 当前持久化

当前没有 PostgreSQL、ClickHouse、Redis 或 SQLite 任务库，主要依赖本地文件：

```text
data/uploads/                 上传文件
data/current-accounts.json    当前文件选择
data/devices-simple/          设备池
data/live.json                实时状态
data/mp-p*.jsonl              分进程结果
data/task-history/            历史任务
secrets.json                  代理接口等本机密钥
```

`data/`、`secrets.json`、`.env` 已被 Git 忽略。当前 40GB 上传链已经实现 64MB 分片、
断点续传、fsync、服务重启恢复、单 TXT ZIP 流式解压、120GB 解压上限和 100 倍
压缩比限制；但执行链仍会把账号加载为完整 Python 列表。

#### 依赖声明

`requirements.txt` 当前声明：

```text
requests>=2.31
PySocks>=1.7.1
gmpy2==2.3.2
portalocker>=2.7
websockets>=15,<18
python-socks>=2.7,<3
aiohttp>=3.10,<4
aiohttp-socks>=0.10,<1
```

同步线程是生产模型；`aiohttp`/`aiohttp-socks` 仅服务异步实验模块和相关回归测试。
SRP 大数运算使用 `gmpy2==2.3.2`。

#### 本地开发环境实测

```text
OS: macOS 15.5 arm64
CPU 架构: arm64，10 个逻辑 CPU
Python: CPython 3.15.1
OpenSSL: 4.1.0
SQLite: 3.54.1
gmpy2: 2.3.2
requests: 2.34.2
PySocks: 1.7.1
portalocker: 4.4.2
websockets: 17.4
python-socks: 3.2.2
aiohttp: 3.14.5
aiohttp-socks: 0.12.0
```

本地 `.venv` 存在一个依赖漂移：已安装 `python-socks==3.2.2`，但
`requirements.txt` 要求 `<3`；按 requirements dry-run 会降到 `2.8.2`。`pip check`
仍显示正常，因为它只检查已安装包之间的依赖，不验证仓库 requirements 是否完全
一致。进入 Task 1 前必须重建干净环境并生成可复现锁文件，不能拿当前漂移环境作为
生产制品依据。

#### 生产目标环境

当前 `DEPLOY.md` 定义：

```text
Linux x86_64（Ubuntu 22.04/24.04、Debian 12 或同类）
Python 3.11+，推荐 3.12/3.13
libgmp-dev + libmpfr-dev + libmpc-dev
足够的 RLIMIT_NOFILE、出口带宽、临时端口和数据盘
```

本地开发机是 Python 3.15/arm64，生产目标是 Linux x86_64/Python 3.12～3.13，
因此制品必须在目标平台构建，并在 Linux 上重新执行性能和兼容验收，不能用本地
macOS 吞吐代表服务器吞吐。

#### 当前测试基线

```text
unittest: 166 tests passed（1.080s）
py_compile: web.py/run_mp.py/simple.py/upload_store.py passed
```

测试过程中出现少量 `ResourceWarning: unclosed file .../run.log`，虽然没有导致失败，
但属于已确认技术债，Task 1 应增加日志句柄生命周期修复和回归检查。当前环境未安装
pytest、Flask、Gunicorn 或 psutil；测试框架是标准库 `unittest`。

#### 当前尚未实现

- `TaskSpec`、`TaskRunner`、流式 `AccountSource`、`ResultSink`；
- `.fidx` 稀疏行索引和有界账号队列；
- 亿级结果存储；
- Controller API、Vue 总控、PostgreSQL；
- NodeAgent、managed 模式、节点心跳；
- 分片租约、批量幂等结果、outbox；
- 单仓库双制品构建、签名发布清单、node-updater 和灰度回滚。

---

## 3. 当前实现与核心问题

当前调用链：

```text
web.py → run_mp.py → simple.py → fastcheck/ + gsafast/ippool.py
```

当前已经支持 40GB TXT/ZIP 分片上传、断点续传和恢复，但执行链仍存在四个根本问题。

### 3.1 每个进程完整加载文件

`simple.py:load_accounts()` 把完整文件展开为 Python 字符串/元组列表，再由各子进程
执行切片。8 个进程会重复读取并展开同一个文件，内存和磁盘 I/O 被放大。

### 3.2 普通任务队列无上限

`DelayedRetryQueue(rows)` 初始接收全部账号。文件越大，队列内存越大，无法稳定处理
10GB/40GB 文件。

### 3.3 启动阶段重复扫描

页面分析、账号计数和各子进程加载会重复扫描文件。大文件启动慢，且页面容易长时间
看似无响应。

### 3.4 节点与总控尚无可靠交付协议

尚缺少稳定 `row_id`、分片租约、幂等批次、节点 outbox、更新灰度和自动回滚。

---

## 4. 目标架构

```text
浏览器
  │ 40GB 分片上传
  ▼
总控 Controller
  ├─ Vue Web
  ├─ Controller API
  ├─ PostgreSQL（任务/节点/分片/租约/幂等/权限）
  ├─ LocalStorageBackend（第一版）/ S3StorageBackend（后续）
  ├─ source.txt + source.fidx + manifest
  ├─ results.bin + result-details.jsonl + summary.json
  └─ Release Manager（节点灰度升级）
          │
          │ WebSocket/HTTPS 控制
          │ HTTPS Range/分片下载
          │ HTTPS 批量结果上报
          ▼
  ┌─────────────┬─────────────┬─────────────┐
  │ Node 1      │ Node 2      │ Node N      │
  │ NodeAgent   │ NodeAgent   │ NodeAgent   │
  │ TaskRunner  │ TaskRunner  │ TaskRunner  │
  │ SQLite WAL  │ SQLite WAL  │ SQLite WAL  │
  │ file outbox │ file outbox │ file outbox │
  └─────────────┴─────────────┴─────────────┘
```

控制通道不传大文件，也不逐条传结果。大文件走 HTTPS Range/对象存储，结果按批次
上报。

---

## 5. 单节点优化

### 5.1 统一接口

先引入以下接口，保持现有行为不变：

```python
class TaskSpec: ...
class TaskRunner: ...
class AccountSource:
    def iter_range(self, start: int, count: int): ...
class ResultSink: ...
```

本地页面和 NodeAgent 都只生成 `TaskSpec`，然后调用同一个 `TaskRunner`。

### 5.2 稀疏行索引 `.fidx`

流式扫描源文件，每 10,000 个有效行记录一次字节偏移。索引包含源文件大小、
`mtime_ns`、头部哈希、有效行数和检查点。

任何进程定位范围时：

1. 找最近检查点；
2. `seek()` 到字节偏移；
3. 最多顺序扫描 9,999 行；
4. 只迭代自己的 `[row_start, row_end)`。

禁止任何子进程从头扫描完整文件。

### 5.3 有界流式队列

```text
AccountSource producer
        ↓ 背压
bounded ready queue = max(4096, threads × 4)
        ↓
同步 worker threads

retry heap：只保存实际等待重试的少量账号
```

完成条件必须同时满足：source 已结束、ready 为空、delayed 为空、inflight 为 0。

### 5.4 多进程不相交范围

父进程只计算行范围：

```json
{"process": 0, "row_start": 0, "row_count": 3500000, "threads": 125}
```

所有范围首尾相接、无交集、无空洞；账号少于进程或线程时自动缩容。

### 5.5 节点默认 2000 并发的进程/线程模型

节点配置只暴露总并发和进程上限：

```text
NODE_CONCURRENCY=2000
NODE_PROCESS_LIMIT=auto
```

计算规则：

```text
active_processes = min(cpu_process_limit, effective_rows, configured_process_limit)
threads_per_process = ceil(min(2000, effective_rows) / active_processes)
```

示例：

| 可用进程 | 总并发 | 每进程线程 |
|---:|---:|---:|
| 8 | 2000 | 250 |
| 16 | 2000 | 125 |
| 20 | 2000 | 100 |
| 8 | 10 条账号 | 1～2，且只启动有任务的进程 |

每进程拥有独立账号范围、设备池、IP 池、公共头池和结果缓冲。父进程只负责监督、
范围划分和批量状态汇总。禁止使用跨进程 Manager 热路径、逐条 IPC 或共享全局锁。

启动前必须进行资源预检：

- `RLIMIT_NOFILE`、进程数和线程数；
- 节点可用内存、数据盘和 outbox 水位；
- 临时端口、NAT/conntrack 容量和出口带宽；
- 代理池可用量与每 IP 条数；
- CPU 核数和每条协议计算耗时。

资源不足时节点上报可用容量并降级并发，不能为了显示“2000”而把页面或进程撑死。

### 5.6 单节点验收

- 10GB 文件进入任务后账号数据内存不随文件大小增长；
- 1/2/8/16 进程无重复、无遗漏；
- `count(unique row_id) == expected`；
- 页面轮询始终可响应；
- STOP 可唤醒 producer/worker；
- 重启后能从检查点恢复；
- 小文件吞吐无明显下降。

---

## 6. 40GB 任务的数据闭环

### 6.1 总控保留内容

总控长期保存：

- 原始上传文件；
- 标准化 `source.txt`；
- 稀疏索引 `source.fidx`；
- 分片 `manifest.json`；
- 分片租约、检查点和完成状态；
- `row_id → 分类/协议结果`；
- 异常详情和审计日志。

### 6.2 不固定切成 8 个 5GB 大片

40GB 分给 8 个节点时，建议形成约 64 个逻辑分片，每片约 256MB～1GB或
10万～50万行。节点动态领取分片。亿级记录不能把“节点数”当作固定分片数。

初始分片数量可按以下三个条件取最大值，再限制在合理上下界：

```text
shard_count = max(
    ready_nodes × 8,
    ceil(source_bytes / 512MB),
    ceil(total_rows / 500000)
)
```

40GB、1 亿行时通常会得到约 200 个逻辑分片，而不是仅 8 个。分片清单可以描述
源文件中的字节/行范围；第一版也可生成物理压缩分片。总控调度按节点上报的动态
容量、已完成速度、可用磁盘和当前负载加权，不平均写死。

原因：

- 快节点可以多领，慢节点不会拖住整项任务；
- 节点断线只需重派少量未确认分片；
- 节点升级时容易排空；
- 重试和故障恢复粒度更小。

### 6.3 分片清单

```json
{
  "task_id": "task-001",
  "file_id": "file-001",
  "source_sha256": "...",
  "total_rows": 300000000,
  "shards": [
    {
      "shard_id": "shard-000017",
      "row_start": 8000000,
      "row_count": 500000,
      "size": 671088640,
      "sha256": "..."
    }
  ]
}
```

节点局部行 `n` 转换为：

```text
global_row_id = shard.row_start + n
```

结果唯一键：

```text
task_id + global_row_id
```

### 6.4 节点领取与租约

```text
PENDING → LEASED → DOWNLOADING → READY → RUNNING
        → UPLOADING_RESULTS → COMPLETED
```

租约包含 `node_id`、`lease_id`、过期时间和检查点。节点需续租；失联超过阈值后，
总控回收未完成分片并重派。晚到的旧租约结果仍可按唯一键去重，但不能覆盖已确认的
更高版本结果。

### 6.5 节点回传内容

节点按 100～500 条或 500ms 批量上报：

```json
{
  "task_id": "task-001",
  "shard_id": "shard-000017",
  "node_id": "node-003",
  "lease_id": "lease-009",
  "batch_id": "node-003-00000421",
  "results": [
    {
      "row_id": 8000123,
      "status": "wrong_password",
      "http": 200,
      "business_code": "-22406",
      "attempts": 2,
      "elapsed_ms": 1380
    }
  ]
}
```

节点不回传账号和密码。总控查询/导出时根据 `row_id` 映射原始文件。

### 6.6 导出

导出某个分类时：

1. 读取该分类的全部 `row_id`；
2. 按 `row_id` 排序；
3. 使用 `.fidx` 顺序扫描源文件；
4. 流式写出目标文件。

禁止对几百万个 `row_id` 逐条随机 seek。

---

## 7. 结果存储设计

### 7.1 亿级结果写入路径

总控不能让每个结果批次直接随机更新 PostgreSQL 单行。推荐写入链路：

```text
节点批次 → API 幂等校验 → 顺序追加 WAL/批次文件
         → 后台批量合并 results.bin/列式结果
         → 批量更新任务与分片统计
```

每个节点 2000 并发也只维持少量批量上传连接。刷新条件采用“条数、字节、时间”
三个阈值中的任一个，例如 500 条、1MB 或 500ms。总控对每节点/任务设置有界接收
队列；存储变慢时向节点返回背压，节点落本地 outbox 并暂停领取新分片。

亿级主结果应优先使用紧凑二进制/列式表示，不能把每条结果都展开为大型 JSON。
假设每条固定结果 24～48 字节，1 亿条主结果约 2.4～4.8GB，需另加索引、异常
详情、WAL、备份和临时合并空间。

### 7.2 第一版

- `results.bin`：每个 `row_id` 一个定长槽位，保存状态码、HTTP、业务码、尝试次数；
- `result-details.jsonl`：只保存异常长文、Web 复核详情等变长数据；
- `summary.json`：分类计数、性能和进度；
- PostgreSQL：任务、节点、分片、租约、批次幂等、权限、审计；
- 节点 SQLite WAL：检查点、缓存元数据、outbox 元数据；
- 节点文件 outbox：未确认批次正文。

### 后续升级

只有出现跨任务、任意字段、千万级实时筛选需求时，再增加 ClickHouse。原始 40GB
文件和分片不能存入 PostgreSQL/ClickHouse BLOB。

---

## 8. 单 Git 仓库、双独立制品

推荐同一个 Git 仓库：

```text
repo/
├── apps/
│   ├── controller-api/
│   ├── controller-web/       # Vue 3
│   └── node-web/             # 原生 HTML
├── packages/
│   ├── protocol/
│   ├── task-runner/
│   └── node-agent/
├── deploy/
│   ├── controller/
│   ├── node/
│   └── systemd/
├── migrations/
├── scripts/
└── tests/
```

一个 tag 构建两个不可变制品：

```text
controller-v1.4.0.tar.zst
node-v1.4.0-linux-x86_64.tar.zst
```

共享的是协议 schema、版本兼容测试和执行核心；总控 Vue 依赖不会安装到节点。

---

## 9. 节点批量更新

### 9.1 不允许生产节点裸 `git pull`

生产节点不执行 `git pull && restart`，原因：版本不可变性不足、依赖不锁定、无法
签名校验、半更新难回滚、需要暴露 Git 凭据，并可能让所有节点同时访问 Git。

正确流程：

```text
Git tag
  → CI 构建并测试
  → 生成 controller/node 两个制品
  → 生成带 SHA-256/签名/协议范围的 release manifest
  → 先部署总控
  → 总控灰度下发节点制品
```

### 9.2 独立 updater

每个节点安装独立 `node-updater` systemd 服务，业务进程不能替换自身代码。

```text
/opt/id-node/
├── current -> releases/v1.4.0
├── previous -> releases/v1.3.2
├── releases/
└── shared/
    ├── config/
    ├── data/
    ├── cache/
    ├── outbox/
    └── logs/
```

更新步骤：下载 `.partial` → 校验 SHA-256/签名/平台/协议 → 解包 → 离线自检 →
排空节点 → 原子切换 `current` → 重启 → 健康检查 → 失败切回 `previous`。

代码目录和数据目录严格分离；更新/回滚不得删除任务分片、SQLite、outbox、日志。

### 9.3 灰度策略

1. 1 台空闲节点金丝雀；
2. 观察 5～10 分钟并跑小型验收分片；
3. 10%；
4. 25%；
5. 剩余节点按最大并行数滚动更新；
6. 错误率、启动时间、结果一致性越过阈值时自动暂停和回滚。

运行中节点先停止领取新分片，完成/移交当前分片、刷盘 outbox 后才能安装。

### 9.4 版本兼容

- 消息有 `schema_version`；
- 总控至少兼容上一代节点协议；
- 分配任务前校验节点 `protocol_min/max` 和能力集合；
- SQLite 仅采用可回滚或向前兼容迁移；
- 不可逆迁移延后到旧节点全部淘汰后；
- updater 上报新旧版本、失败阶段、stderr 摘要和回滚结果。

---

## 10. 数据库与存储

### 总控

总控 API 必须无状态化，可在反向代理后横向扩展。任务调度器使用数据库租约或
leader election 保证同一分片只有一个有效调度决策；文件和结果不能只存在某个
API 进程的本地临时目录。

- PostgreSQL：用户、节点、任务、分片、租约、幂等批次、发布、审计；
- 本地文件系统：第一版源文件、索引、分片、结果；
- S3/COS/MinIO：后续替换本地文件存储；
- ClickHouse：后续复杂分析，不是第一版前置条件；
- Redis：仅在多总控实例需要 Pub/Sub 或短期缓存时增加，不作事实源。

### 节点

- SQLite WAL：状态、检查点、outbox 索引；
- 单独 DB writer 线程；
- 分片和批次正文保存在文件系统；
- 节点不部署 PostgreSQL/ClickHouse。

---

## 11. 分阶段实施

### 阶段 A：单节点 10GB（必须先完成）

1. TaskSpec/TaskRunner/AccountSource/ResultSink 接口；
2. `.fidx` 和流式 AccountSource；
3. 有界队列和延迟重试；
4. 多进程不相交范围；
5. 10GB 压测、停止、重启、无重复/遗漏验收。

### 阶段 B：受控节点

6. NodeAgent、local/managed 双模式、心跳和状态机；
7. 总控本地 StorageBackend、manifest、分片下载和缓存；
8. 幂等结果批次、outbox、分片租约和故障重派。

### 阶段 C：总控产品化

9. Vue 总控；
10. PostgreSQL 元数据；
11. 节点发布管理与 updater；
12. 对象存储、ClickHouse（按真实需求启用）。

禁止跳过阶段 A 直接做多节点，否则只是把单机内存问题复制到多台机器。

### 集群最终验收门槛

- 40GB / 1 亿级合成数据完成，`row_id` 无重复、无遗漏；
- 5 个节点按默认 2000 并发形成 10,000 集群并发，控制面持续可响应；
- 节点数量从 1 扩到 5 时，总吞吐在外部服务未限流的测试桩上接近线性增长；
- 单节点掉线后，租约到期的分片可重派，已确认结果不重复计数；
- 总控重启后任务、分片、批次和发布状态均可恢复；
- 结果接收变慢时节点 outbox/背压生效，不丢结果、不打满内存；
- 10,000 并发下总控不承担协议计算，CPU 消耗主要来自批量校验、聚合和磁盘写入；
- 节点更新采用金丝雀和滚动批次，更新期间集群保留设定的最低执行容量。

---

## 12. 主要风险与控制

| 风险 | 后果 | 控制措施 |
|---|---|---|
| 每进程仍扫描完整源文件 | 磁盘和启动时间放大 | 强制 `iter_range` + 测试读取字节数 |
| 分片过大 | 慢节点拖尾、重派成本高 | 256MB～1GB，多于节点数 4～16 倍 |
| 分片过小 | 调度/文件开销过大 | 压测后确定行数和字节双阈值 |
| 租约过期但旧节点仍上报 | 重复/覆盖 | `lease_id` + `task_id,row_id` 幂等 |
| outbox 无上限 | 节点磁盘打满 | 水位线、背压、停止领取新分片 |
| 结果只存状态无法审计 | 难排查 | 定长主结果 + 少量详情 JSONL |
| 总控先升级导致旧节点断开 | 集群中断 | N/N-1 协议兼容与兼容测试 |
| 所有节点同时更新 | 容量归零 | 金丝雀和分批滚动更新 |
| 更新破坏任务数据 | 无法恢复 | code/data 分离、原子软链、previous 回滚 |
| 单总控磁盘故障 | 源与结果丢失 | 快照/备份，后续对象存储 |
| 40GB ZIP 解压炸弹 | 磁盘/CPU 耗尽 | 现有 120GB/100倍/单TXT限制继续保留 |

---

## 13. 明确不做

- 不把 40GB 文件放入数据库；
- 不让每个节点下载完整 40GB；
- 不让节点逐条 WebSocket 上报结果；
- 不让生产节点直接拉 Git `main`；
- 不在同一阶段同时切协程、Vue、协议运行时和数据层；
- 不复制 local/managed 两套执行核心；
- 不用 Redis 代替持久化事实源；
- 不在未经 10GB 单节点验收时直接上 40GB 多节点生产。

---

## 14. 请求审阅者重点回答

请审核本方案并明确回答：

1. `source.txt + .fidx + 64 个逻辑分片` 是否适合 40GB/数千万至数亿行？
2. `task_id + global_row_id` 是否足以作为结果幂等键？是否还需要 source hash？
3. 分片租约、续租、晚到结果和重派的状态机是否存在竞态？
4. 第一版 `results.bin + details.jsonl` 是否合理？定长槽位应包含哪些字段？
5. 分类导出“排序 row_id 后顺序扫描源文件”是否是正确策略？
6. PostgreSQL/SQLite/文件存储的边界是否清晰？哪些元数据必须事务化？
7. 同仓库双制品 + 独立 updater + 原子软链回滚是否有遗漏？
8. 总控 N/N-1 协议兼容策略是否足够？数据库迁移应如何约束？
9. 哪些部分可能成为百万/千万结果下的新瓶颈？
10. 在不改协程、不改同步线程模型的前提下，还有哪些高收益优化？
11. 节点默认 2000 并发和 5 节点万级并发时，FD、端口、conntrack、NAT、带宽
    和结果接收端的容量预算是否完整？
12. 40GB/1 亿行约 200 个逻辑分片的公式是否合理，应如何根据实测自适应？

请按“致命问题 / 高风险 / 中风险 / 可优化 / 可接受”分级输出，并给出需要修改的
具体数据结构、状态转换或验收项，避免只给抽象建议。
