# ID 校验：千万级本地节点与总控节点升级方案

> 本文件是后续开发的权威上下文。每次继续开发前先阅读本文件；每完成一个
> Task，必须更新“当前状态”“验收记录”和“下一步”。不得只依赖聊天记录。

## 0. 当前状态

| 项目 | 当前值 |
|---|---|
| 日期 | 2026-11-29（Asia/Shanghai） |
| Git 分支 | `main` |
| 基线提交 | `8a65f2d6b6319a3db5801bd1b0711d10817afdea` |
| 页面版本 | `v2026.11.29.6` |
| 线上地址 | `http://69.30.245.10:8600/` |
| 当前生产模型 | Python 多进程 + 每进程线程池 |
| 当前上传能力 | TXT/ZIP 最大 40GB、64MB 分片、断点续传 |
| ZIP 约束 | 只能包含一个非加密 TXT；解压后最大 120GB；压缩比最大 100 倍 |
| 当前开发阶段 | Task 0～7 ACCEPTED；第一阶段本地节点完成 |
| 下一步 | 停在第一阶段边界；经用户单独批准后才开始 `TASKS.md` 的 Task 8 |

远程生产仍是 `v2026.11.29.6` / `8a65f2d`。Task 7 仅在 `/home` 隔离目录
完成目标 Linux 验收，没有修改生产目录、数据或 8600 服务；是否部署第一阶段
节点版本必须另行批准。

详细执行顺序、状态和准出条件以仓库根目录 `TASKS.md` 为准；本文件保留总体架构和历史映射。

---

## 1. 最终目标

项目需要逐步达到以下状态：

1. 当前单节点可以稳定处理 10GB、数千万条账号文件；
2. 账号文件大小不再决定进程内存占用；
3. 多进程之间不重复读取、不重复处理、不遗漏账号；
4. 保留当前“线程负责到底”的同步线程模型，不迁移协程；
5. 保留本地页面操作模式；
6. 后续增加受总控管理的节点模式；
7. 总控可以上传 40GB 文件、准备分片、等待节点 READY 后统一开始；
8. 节点批量上报结果，断网和重启后可以恢复；
9. 本地模式和受控模式共用同一个执行核心，禁止复制两套业务代码。

最终结构：

```text
                         ┌─ LocalController（当前 Web 页面）
TaskRunner ◄─────────────┤
                         └─ NodeAgent（连接总控）

TaskRunner
 ├─ AccountSource
 │   ├─ IndexedLocalFileSource
 │   └─ ObjectShardSource
 ├─ BoundedTaskQueue
 ├─ ProcessSupervisor
 ├─ 现有 Device/IP/PublicHeader/GSA Runtime
 └─ ResultSink
     ├─ LocalJsonlSink
     └─ ControllerBatchSink
```

---

## 2. 已冻结的架构决策

### 2.1 采用渐进式换架构

不是整体推倒重写，也不继续在 `simple.py` 中无限追加条件分支。

需要替换的层：

- 账号数据层；
- 任务执行编排层；
- 本地/总控控制适配层；
- 后续的文件存储和结果传输层。

继续保留的稳定能力：

- GSA、IDMSA、SRP、TLS 和 Apple 协议；
- `gmpy2` 加速；
- 同步线程、线程负责到底；
- 设备池、线程设备租约和设备使用上限；
- 每进程独立 IP 池；
- 公共头获取和复用；
- 延迟重试、换代理、Web 复核；
- Apple 原因分类；
- 当前 JSONL 结果兼容格式。

### 2.2 节点不改 Vue；总控使用 Vue

节点继续使用当前原生 HTML/CSS/JavaScript，只承担本地模式、应急观察、日志和
停止操作。千万级瓶颈位于账号读取、进程分片、结果存储和节点通信，不在节点
UI 框架。

总控是独立产品，使用 Vue 3 + TypeScript + Vite + Pinia + Vue Router +
Element Plus，实现文件、任务、节点、分片、结果、发布和权限管理。节点页面与
总控页面不得共享业务状态代码；两端只共享协议 schema 和生成的客户端类型。

### 2.3 不迁移协程

继续使用多进程 + 同步线程。节点升级不能同时引入异步网络栈，以免把数据层
改造和协议运行时改造混成一个不可定位的大版本。

### 2.4 本地模式必须长期保留

```text
NODE_MODE=local
NODE_MODE=managed
```

- `local`：当前页面上传/选择文件、设置参数、开始任务；
- `managed`：NodeAgent 主动连接总控并接受任务；
- 节点只有空闲时才能切换模式；
- 两种模式必须生成同一种 `TaskSpec` 并调用同一个 `TaskRunner`。

---

## 3. 当前实现与明确瓶颈

当前调用链：

```text
web.py → run_mp.py → simple.py → fastcheck/ + gsafast/ippool.py
```

### 3.1 最大瓶颈：每个进程完整加载文件

当前 `simple.py:load_accounts()` 会：

1. 将完整文件读成 Python 字符串列表；
2. 对完整列表执行固定种子洗牌；
3. 多进程子任务再使用 `offset/limit` 截取自己的部分。

结果是每个子进程都展开同一个 10GB 文件。Python 字符串、元组和列表的内存
占用远大于原始文本，8 个进程会把内存和磁盘读取放大多倍。

以下代码路径必须被替换：

- `simple.py:load_accounts`
- `simple.py` 中 `full = load_accounts(...); full[start:end]`
- `DelayedRetryQueue(rows)` 一次接收全部账号
- 以 `len(rows)` 作为唯一完成条件的路径

### 3.2 启动阶段重复扫描

- `web.py:analyse_accounts()` 会完整扫描文件；
- `run_mp.py:count_accounts()` 再扫描一次；
- 每个 `simple.py` 子进程又完整加载一次。

第一阶段改造后，文件统计和行定位应复用同一份持久稀疏索引。

### 3.3 结果侧现状

当前结果已经使用每进程 JSONL、增量读取和 64 位偏移索引，分页刷新不再反复
扫描完整结果文件。这部分可用于第一阶段，但千万级仍有以下后续问题：

- 任意账号首次搜索仍需扫描结果；
- 导出账号会建立完整源账号字典；
- JSONL 历史结果长期保留会持续占用磁盘；
- 总控节点版需要批量、幂等结果上报。

结果存储的大改放在 Task 8，不得阻塞 Task 1～5 的本地 10GB 改造。

---

## 4. 第一阶段核心数据结构

### 4.1 TaskSpec

本地和节点任务统一转换为：

```json
{
  "schema": 1,
  "task_id": "TASK_ID",
  "mode": "local",
  "source": {
    "kind": "local_file",
    "path": "/absolute/path/accounts.txt",
    "size": 10737418240,
    "sha256": null,
    "total": 28000000
  },
  "execution": {
    "processes": 8,
    "total_threads": 1000,
    "threads_per_process": 125,
    "timeout": 20,
    "retry": 2,
    "device_max_uses": 30
  }
}
```

`TaskSpec` 只保存任务定义，不保存代理接口密码等明文密钥。密钥继续从本地
`secrets.json` 或环境变量解析；受控模式以后使用短期凭据引用。

### 4.2 稀疏账号索引

本地文件旁生成索引，推荐路径：

```text
data/account-index/<file-id>.fidx
```

逻辑结构：

```json
{
  "schema": 1,
  "source_size": 10737418240,
  "source_mtime_ns": 1795900000000000000,
  "source_head_hash": "HASH",
  "total_valid": 28000000,
  "format_errors": 0,
  "checkpoint_every": 10000,
  "checkpoints": [
    [0, 0],
    [10000, 385920],
    [20000, 771631]
  ]
}
```

要求：

- 索引使用临时文件 + `os.replace` 原子发布；
- 文件大小、`mtime_ns` 或头部哈希变化时索引失效；
- 建索引时按块读取，禁止 `read()` 整个文件；
- 索引创建进度实时写入 live 状态；
- 1000 万条、每 1 万条一个检查点约 1000 个记录，索引很小；
- 从检查点定位目标行后最多再顺序扫描 9999 条。

### 4.3 AccountSource

```python
class AccountSource:
    @property
    def total(self) -> int: ...

    def iter_range(self, start: int, count: int):
        """Yield (row_id, email, password) without loading the full source."""
```

第一阶段实现 `IndexedLocalFileSource`。Task 7 再实现 `ObjectShardSource`。

### 4.4 有界任务队列

普通账号不能全部进入 `deque`。建议普通就绪队列容量：

```text
max(4096, threads × 4)
```

结构：

```text
AccountSource producer
       ↓ 有背压
bounded ready queue
       ↓
worker threads

delayed retry heap（只保存实际正在重试的少量账号）
```

队列必须跟踪：

- source 是否读完；
- ready 数量；
- delayed 数量；
- inflight 数量；
- completed 数量；
- producer 异常；
- stop 事件。

不能因为 ready 队列暂时为空就让工作线程提前退出。

### 4.5 多进程范围

`run_mp.py` 仍然负责进程数和设备槽位分配，但 job 增加明确范围：

```json
{
  "index": 0,
  "row_start": 0,
  "row_count": 3500000,
  "threads": 125
}
```

每个进程只调用：

```python
source.iter_range(job.row_start, job.row_count)
```

进程间范围必须首尾相接，且：

```text
所有 row_count 之和 == effective_total
交集 == 0
空洞 == 0
```

---

## 5. 节点状态机（Task 6 起使用）

```text
IDLE
  ↓ 接收任务
FETCHING
  ↓ 文件/分片到达
VERIFYING
  ↓ SHA-256 正确
INDEXING
  ↓ 本地数据源准备完成
READY
  ↓ 总控 START
RUNNING
  ↓ 输入读完，等待重试和在途请求
DRAINING
  ↓
COMPLETED / FAILED / STOPPED
```

总控不能在下发任务后立即认为节点正在运行。节点必须先上报 READY：

```json
{
  "node_id": "node-001",
  "task_id": "TASK_ID",
  "state": "READY",
  "file_verified": true,
  "total": 28000000,
  "processes": 8,
  "threads": 1000,
  "free_disk": 85899345920
}
```

总控可配置“全部节点 READY 后开始”或“达到指定比例后开始”。默认必须等待全部
目标节点 READY。

---

## 6. 总控通信约定（Task 6 起实现）

节点主动建立出站连接，避免总控访问节点入站端口：

```text
节点 ── WebSocket/HTTPS ──► 总控
节点 ── HTTPS Range/S3 ───► 文件存储
```

控制通道负责：

- REGISTER
- HEARTBEAT
- ASSIGN_TASK
- PREPARE_PROGRESS
- READY
- START
- PAUSE（后续可选）
- STOP
- LIVE_METRICS
- COMPLETE / FAILED

文件传输和大量结果不得通过 WebSocket 单条发送。

建议配置：

```text
NODE_MODE=local|managed
CONTROLLER_URL=https://controller.example.com
NODE_ID=node-001
NODE_TOKEN=<secret>
```

任何日志和页面不得显示完整 `NODE_TOKEN`。

---

## 7. 文件服务器与分片（Task 7）

第一版采用总控本地文件存储：40GB 原始文件上传并持久化到总控的数据盘。总控
保存原始文件、标准化 TXT、稀疏行索引、分片清单和最终结果；节点不保存完整
40GB 文件，只缓存当前领取的分片。

后续可替换为 S3 兼容对象存储（腾讯云 COS、S3 或 MinIO）。使用对象存储时，
浏览器通过短期预签名 multipart URL 直传，控制 API 不转发 40GB 数据。无论
使用本地盘还是对象存储，上层统一调用 `StorageBackend`，任务协议不变。

总控上传完成后流式验证和切分：

```text
file-id/
├── source.txt
├── source.fidx
├── manifest.json
├── shards/
│   ├── shard-000001.txt.zst
│   └── ...
└── results/
    ├── results.bin
    ├── result-details.jsonl
    └── summary.json
```

每片建议 256MB～1GB 或 10万～50万条，必须以完整账号行为边界。40GB 文件分配
给 8 个节点时，不固定切成 8 个 5GB 大片；建议先形成约 64 个逻辑分片，再由
8 个节点动态领取。这样单节点慢、掉线或升级时只需回收少量未完成分片。

节点只下载自己负责的分片，禁止每个节点都下载完整 40GB 文件。相同文件通过
内容哈希去重，节点使用本地 LRU 缓存。

每个分片必须携带全局行范围：

```json
{
  "shard_id": "shard-000017",
  "row_start": 8000000,
  "row_count": 500000,
  "sha256": "SHA256",
  "size": 671088640
}
```

节点内部的局部第 `n` 行结果必须转换为 `global_row_id = row_start + n`。总控以
`task_id + global_row_id` 作为唯一键，因此可以安全重派分片并去重。

存储接口：

```python
class StorageBackend:
    def create_upload(...): ...
    def complete_upload(...): ...
    def stat(...): ...
    def open_stream(...): ...
    def create_download_url(...): ...
    def delete(...): ...
```

保留 `LocalStorageBackend`，增加 `S3StorageBackend`。

---

## 8. 结果上报（Task 8）

节点不能每完成一条就请求总控。建议每 100～500 条或每 500ms 形成一个批次：

```json
{
  "task_id": "TASK_ID",
  "node_id": "node-001",
  "batch_id": "node-001-000001",
  "results": [
    {
      "row_id": 8000123,
      "status": "wrong_password",
      "http": 200,
      "business_code": "-22406",
      "attempts": 2,
      "elapsed_ms": 1380,
      "detail_ref": null
    }
  ]
}
```

要求：

- `batch_id` 幂等；
- 未确认批次写入节点本地 outbox；
- 网络恢复后继续上传；
- 总控重复收到同一批次只确认，不重复计数；
- 本地 JSONL 继续作为节点故障恢复账本；
- 每条输入使用稳定键 `task_id + global_row_id`；
- 默认采用“至少一次执行 + 总控幂等去重”，不追求脆弱的严格一次执行。

节点默认不回传账号和密码，只回传全局 `row_id`、分类、协议结果和必要诊断。
总控保留原始 40GB 文件，通过稀疏索引把 `row_id` 映射回原始账号。分类导出时
先排序目标 `row_id`，再顺序扫描源文件，禁止为几千万条结果做随机逐行读取。

第一版总控结果存储可采用固定槽位 `results.bin` 加异常详情 JSONL；需要跨任务
复杂查询后再接入 ClickHouse。任务、节点、分片租约、批次幂等和权限元数据存入
PostgreSQL。节点仅使用 SQLite WAL 保存检查点和 outbox 元数据，结果批次正文
保存在本地文件中。

---

## 9. 八个独立 Task

每个 Task 必须单独提交、测试、验收、记录回滚。禁止跨 Task 偷跑未验收功能。

### Task 1：执行架构骨架

目标：新增 `TaskSpec`、`TaskRunner`、`AccountSource`、`ResultSink`，让当前本地
任务经过新接口，但不改变业务行为。

建议新增：

```text
gsanode/__init__.py
gsanode/task_spec.py
gsanode/account_source.py
gsanode/runner.py
gsanode/result_sink.py
```

验收：

- 当前测试全部通过；
- 小文件运行结果与基线一致；
- 命令行和 Web 参数兼容；
- 尚不改变账号加载方式；
- 可以单独回滚。

### Task 2：稀疏索引与流式账号源

目标：实现 `.fidx` 和 `IndexedLocalFileSource.iter_range()`。

验收：

- 空文件、BOM、无效行、超长行、末尾无换行均覆盖；
- 百万级合成数据随机范围与原始顺序逐条一致；
- 索引失效判定正确；
- 建索引峰值内存有上限；
- 索引原子发布。

### Task 3：有界任务队列

目标：普通账号改为生产者流式填充；保留延迟重试语义。

验收：

- 队列容量不超过配置上限；
- producer 未结束时线程不会误退出；
- 延迟重试优先级和 3 秒等待保持；
- STOP 能唤醒 producer 和 worker；
- 完成数、在途数、剩余数一致。

### Task 4：多进程流式范围

目标：`run_mp.py` 给每个进程传不相交的 row range；每个子进程只读自己的范围。

验收：

- 1、2、8、16 进程均无重复、无遗漏；
- 账号少于线程/进程时按需缩容；
- 设备槽位仍不跨进程；
- 不再调用完整 `load_accounts()`；
- 多进程启动不重复全文件扫描。

### Task 5：10GB 本地验收

目标：完成千万级本地节点版本。

必须增加：

- 索引阶段实时进度；
- source/ready/delayed/inflight 队列指标；
- 内存和读取速度记录；
- 10GB 等价稀疏或生成式测试工具；
- 停止、重启和异常文件测试；
- 部署和回滚说明。

验收门槛：

- 10GB 文件可进入任务；
- 账号队列内存不随文件大小增长；
- 8 进程不分别加载完整文件；
- 结果无重复、无遗漏；
- 页面轮询持续响应；
- 小文件吞吐无明显回退；
- Task 1～5 全部通过后才能开始 Task 6。

### Task 6：NodeAgent 与双模式

目标：实现 `local/managed`、节点身份、心跳、状态机和模拟总控。

验收：

- 本地模式完整兼容；
- 模拟总控可 ASSIGN、等待 READY、START、STOP；
- 节点断开后本地任务状态不损坏；
- 运行中禁止切换模式。

### Task 7：文件服务器与任务分片

目标：接入 StorageBackend、对象存储、分片 manifest、节点下载/缓存/校验。

验收：

- 用户 40GB 文件不经过总控进程中转；
- 节点只下载自己的分片；
- SHA-256 不符禁止 READY；
- 磁盘不足提前拒绝；
- 下载可恢复；
- 多节点不重复下载完整源文件。

### Task 8：批量结果与故障恢复

目标：幂等批量上报、outbox、检查点、节点失败重分配和千万级结果后端。

验收：

- 节点断网、节点重启、总控重启均不丢结果；
- 重复批次不重复计数；
- 分片重分配后结果可去重；
- 千万级分页、分类统计和导出可用；
- 完整端到端压力测试通过。

---

## 10. Task 执行规则

每个 Task 必须按以下顺序：

```text
确认基线
→ 最小接口/实现
→ 单元测试
→ 基线与改造版对照
→ 回滚测试
→ 小规模真实运行
→ 更新本文件
→ Git 提交
→ 用户确认后进入下一 Task
```

每次提交必须记录：

- 版本号；
- commit SHA；
- 改动文件；
- 测试数量和结果；
- 基线行为；
- 修改后行为；
- 回滚行为；
- 是否部署；
- 已知限制；
- 下一 Task 的第一动作。

不要同时修改协议、设备池、IP池、账号数据源和节点通信。一个 Task 只解决一个
主要机制。

---

## 11. 第一阶段资源与性能验收

### 11.1 内存

文件账号数据的内存必须有固定上限。业务协议、HTTP连接和设备对象产生的内存
另行统计，不能把它们误算成账号文件内存。

建议记录：

```text
RSS
account_source_buffered
ready_queue
delayed_queue
inflight
result_buffer
```

### 11.2 磁盘

运行 10GB 本地任务建议至少 50GB 空闲空间，用于输入、结果、日志、缓存和安全
余量。Task 7 后总控必须在分配前检查节点磁盘。

### 11.3 文件描述符

继续保留 `ensure_open_file_limit()`。1000 线程仍需足够的 `RLIMIT_NOFILE`，但
不能为每个账号长期持有文件句柄。

### 11.4 正确性

为合成输入中的每条账号分配递增 `row_id`。测试结束必须验证：

```text
count(result row_id) == expected
count(unique row_id) == expected
min(row_id) == range_start
max(row_id) == range_end - 1
```

---

## 12. 当前生产上传能力（不得误解）

`v2026.11.29.6` 已经支持：

- 单个 TXT/ZIP 最大 40GB；
- 64MB 分片；
- 浏览器断点续传；
- 分片落盘后 fsync；
- 服务重启后恢复校验/解压/分析；
- ZIP 解压后最大 120GB；
- ZIP 路径、符号链接、加密和压缩比安全检查。

但这只代表“可以安全上传和保存大文件”，不代表当前 `simple.py` 已能以内存稳定
方式执行 10GB/40GB 账号任务。Task 1～5 正是为了解决这个差距。

---

## 13. 明确禁止事项

- 禁止将整个账号文件读入 Python 列表；
- 禁止每个进程从头扫描完整文件；
- 禁止本地模式和节点模式复制两份执行代码；
- 禁止节点通过 WebSocket 逐条上报结果；
- 禁止每个节点下载完整 40GB 文件；
- 禁止在运行中切换节点模式；
- 禁止在日志、页面或任务定义中暴露代理密码、节点令牌；
- 禁止为了这次改造同时切换协程或 Vue；
- 禁止未通过当前 Task 验收就开始下一 Task。

---

## 14. 当前事务与回滚证据

现有 v2026.11.29.6 四角色文件：

```text
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/MODIFIED_FILE
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/DIFF_FILE.patch
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/VERIFICATION.txt
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/ROLLBACK.sh
```

现有行为记录：

- BASELINE：v2026.11.29.5，最大 8GB，无 resumable session；
- MODIFIED：v2026.11.29.6，最大 40GB、64MB 分片、TXT/ZIP、断点续传；
- ROLLBACK：恢复 v2026.11.29.5 行为；
- 远程已部署提交：`8a65f2d6b6319a3db5801bd1b0711d10817afdea`。

Task 1 开始后继续复用同一套四角色路径，并在验证记录中追加新版本证据，不得
删除旧证据目录。

---

## 15. 继续开发时的第一条指令

如果聊天上下文已经丢失，新的执行者应当：

1. 阅读本文件；
2. 确认 Git `main` 和当前 HEAD；
3. 确认工作区是否干净；
4. 读取 `simple.py:load_accounts`、`run_mp.py:build_jobs`、
   `web.py:start_job`；
5. 只开始 Task 1；
6. Task 1 不得实现稀疏索引或 NodeAgent；
7. 先建立接口并让旧流程通过接口运行；
8. 完整测试、记录基线/修改/回滚后停止，等待进入 Task 2。

---

## 16. 单仓库结构与制品边界

总控和节点放在同一个 Git 仓库，便于协议、版本和端到端测试保持一致，但必须
构建成两个独立制品，禁止把总控依赖全部装到节点。

推荐目录：

```text
repo/
├── apps/
│   ├── controller-api/       # FastAPI：任务、节点、文件、结果、发布
│   ├── controller-web/       # Vue 3 总控页面
│   └── node-web/             # 当前原生 HTML 节点页面
├── packages/
│   ├── protocol/             # TaskSpec、消息 schema、版本兼容规则
│   ├── task-runner/          # Python 执行核心
│   └── node-agent/           # managed 模式、心跳、下载、上报
├── deploy/
│   ├── controller/
│   ├── node/
│   └── systemd/
├── migrations/
│   ├── controller-postgres/
│   └── node-sqlite/
├── scripts/
│   ├── build-controller.sh
│   ├── build-node.sh
│   └── make-release-manifest.py
└── tests/
    ├── unit/
    ├── integration/
    └── compatibility/
```

一个 Git tag 产生两个制品：

```text
controller-v1.4.0.tar.zst
node-v1.4.0-linux-x86_64.tar.zst
```

发布清单示例：

```json
{
  "release_id": "v1.4.0",
  "git_commit": "COMMIT_SHA",
  "protocol_min": 3,
  "protocol_max": 4,
  "controller": {
    "url": ".../controller-v1.4.0.tar.zst",
    "sha256": "SHA256"
  },
  "node": {
    "url": ".../node-v1.4.0-linux-x86_64.tar.zst",
    "sha256": "SHA256",
    "signature": "SIGNATURE"
  }
}
```

总控与节点各自显示 Git commit、制品版本和协议版本。总控升级后必须继续兼容
至少一个上一代节点协议，不能要求所有节点同一秒升级。

---

## 17. 节点批量更新方案

### 17.1 生产节点不直接执行 `git pull`

开发机可以从 Git 拉源码；生产节点不能收到命令后直接对 `main` 执行
`git pull && restart`。裸 Git 更新存在以下问题：

- `main` 不是不可变制品，同名版本可能得到不同代码；
- 节点缺少依赖锁定、哈希校验和签名校验；
- 半拉取、依赖安装失败或进程重启失败后难以自动回滚；
- 所有节点同时访问 Git 会造成发布洪峰；
- 节点需要 Git 凭据，扩大密钥暴露面。

正确模型是：Git/CI 构建不可变节点包，总控只下发已批准的发布清单。节点通过
HTTPS 从制品存储下载，并校验 SHA-256 和签名。

### 17.2 独立 Node Updater

节点业务进程不能替换自己的可执行文件。每台节点安装一个很小、稳定、独立的
`node-updater` 服务，由 systemd 管理：

```text
node-agent（业务进程）
   └─ 收到 UPGRADE_PREPARE，只负责排空任务并写入更新请求

node-updater（独立服务）
   ├─ 下载到 releases/<version>.partial
   ├─ 校验大小、SHA-256、签名、平台和协议版本
   ├─ 解包到 releases/<version>/
   ├─ 执行离线自检
   ├─ 原子切换 current 软链接
   ├─ 重启 node-agent
   ├─ 等待健康检查
   └─ 失败时切回 previous 并再次重启
```

节点目录建议：

```text
/opt/id-node/
├── current -> releases/v1.4.0
├── previous -> releases/v1.3.2
├── releases/
├── shared/
│   ├── config/
│   ├── data/
│   ├── cache/
│   ├── outbox/
│   └── logs/
└── update-state.json
```

代码版本目录和任务数据目录必须分离。升级或回滚只能切换代码软链接，绝不能
删除源分片、SQLite 检查点、outbox 或设备缓存。

### 17.3 总控发布状态机

```text
DRAFT → VALIDATED → CANARY → ROLLING_OUT → COMPLETED
                         └→ PAUSED / ROLLING_BACK / FAILED
```

单节点更新状态：

```text
PENDING → DRAINING → DOWNLOADING → VERIFYING → INSTALLING
        → RESTARTING → HEALTHY
        └→ ROLLED_BACK / FAILED
```

更新只允许在节点 `IDLE` 时安装。运行中的节点先停止领取新分片，完成或移交当前
分片、刷盘 outbox、上报检查点后进入 `DRAINED`。除紧急安全更新外，不强杀正在
执行的分片。

### 17.4 灰度和批次

默认发布策略：

1. 先更新 1 台空闲节点；
2. 健康观察 5～10 分钟并跑一份小型验收分片；
3. 更新 10% 节点；
4. 更新 25% 节点；
5. 更新剩余节点，每批设置最大并行数；
6. 任一批错误率、启动时间或结果一致性越过阈值时自动暂停。

总控必须允许按节点标签、机房、CPU 架构和版本筛选发布范围。不得在同一批次
把一个任务所依赖的全部节点同时排空。

### 17.5 更新消息

```json
{
  "type": "UPGRADE_PREPARE",
  "release_id": "v1.4.0",
  "artifact_url": "https://artifacts.example/node-v1.4.0-linux-x86_64.tar.zst",
  "sha256": "SHA256",
  "signature": "SIGNATURE",
  "protocol_min": 3,
  "protocol_max": 4,
  "deadline": "2026-11-30T02:00:00+08:00"
}
```

节点依次上报 `DRAINED`、下载进度、校验结果、安装结果、启动后的版本与健康状态。
总控数据库保存每台节点每次升级的完整审计记录。

### 17.6 兼容、迁移和回滚

- 协议消息必须有 `schema_version`；未知字段忽略，缺失必填字段拒绝；
- 总控在分配任务前检查节点 `protocol_min/max`、运行时能力和文件格式能力；
- SQLite 迁移优先采用向前兼容的 additive migration；
- 不可逆迁移必须延后到旧版本淘汰之后；
- 健康检查至少验证 NodeAgent 心跳、TaskRunner 导入、SQLite、磁盘读写和结果
  outbox；
- 新版本在限定时间内未健康，updater 自动切换 `previous`；
- 回滚后节点上报失败阶段、stderr 摘要、旧/新版本和回滚结果。

所以后续日常流程是：开发者只合并一次同仓库代码，CI 生成总控和节点两个制品；
先部署总控，再由总控对节点执行灰度更新。节点会自己下载并安装节点制品，但
不会自己对 Git 仓库执行裸拉取。

---

## 18. 40GB 任务的总控—节点数据闭环

标准流程：

```text
1. 用户把 40GB 文件上传到总控存储
2. 总控标准化为 source.txt，生成 source.fidx 和 manifest
3. 总控生成约 64 个逻辑分片，而不是固定 8 个 5GB 分片
4. 8 个 READY 节点动态领取分片并下载到本地缓存
5. 节点执行并批量回传 row_id + result
6. 总控以 task_id + row_id 幂等落盘并实时聚合
7. 节点完成后删除可回收分片缓存；总控继续保留原始文件和结果
8. 查询或导出时，总控用 row_id 映射回 source.txt 中的账号
```

节点失败时，总控只回收其租约未确认的分片并分配给其他节点。已确认结果由唯一键
去重；节点本地未确认批次继续保留在 outbox，恢复连接后可以再次提交。

总控保留：

- 原始/标准化 40GB 文件；
- 稀疏索引和分片 manifest；
- 每个分片的租约、检查点和完成状态；
- 全部 `row_id → 分类/协议结果`；
- 少量异常详情和审计日志。

节点仅保留运行所需的分片、检查点和未确认 outbox。默认结果批次不包含账号密码，
既减少网络流量，也避免凭据在节点和网络间重复扩散。

