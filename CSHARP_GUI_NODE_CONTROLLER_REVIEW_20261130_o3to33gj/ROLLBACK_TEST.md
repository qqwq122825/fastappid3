# 通用高并发执行集群 C# GUI 节点 EXE 与 HTML 总控开发方案

> 文档状态：开发基线方案，尚未实现  
> 编写日期：2026-11-30（Asia/Shanghai）  
> 对应 Python 基线：`v2026.11.30.2` / commit `78073e2`  
> 目标：Windows 集群节点可执行 EXE，单节点默认 2,000 I/O 并发，支持 10–40 GiB 以上任务文件；总控使用 HTML Web UI 编排、调度和管理多节点。

---

## 1. 结论先行

### 1.1 C# 能否单进程跑 2,000 并发

可以，但应实现为 **2,000 个受控异步 I/O 任务**，不是 2,000 个 OS 线程，也不是无界地 `Task.Run` 2,000 次。C# `async/await` 会在编译后生成状态机，等待网络时不长期占用工作线程。

建议结构：

- 全局最大在途任务：2,000；
- 记录输入、资源池、网络出口、会话上下文、远程任务调用、后置处理、结果落盘之间使用 **有界 `Channel<T>`**；
- I/O 使用 `async/await`；
- 可插拔 CPU 密集计算放入独立有界 CPU 队列；
- CPU worker 数默认 `Environment.ProcessorCount`，通过基准测调整，而不是 2,000；
- GUI 线程只渲染，不做文件扫描、SQLite 查询、网络请求或统计合并。

### 1.2 能否利用多核

可以。.NET 没有 Python GIL 这种对受管 C# 代码的全局解释器锁；同一进程内的 CPU worker 可同时运行在多个核上。第一版不建议为了多核复制 Python 的多进程模型；优先使用单进程 + 异步 I/O + 有界 CPU worker。

仅在下列情况增加多进程 worker：

1. CPU 原生插件不可重入；
2. 需要故障隔离，避免一个 native crash 中止整个节点；
3. 超大堆/GC 实测表明拆分 worker 有明显收益；
4. 单进程经过 profile 后仍无法压满目标 CPU。

### 1.3 GUI 和总控形态

- **节点：** Windows WPF GUI + .NET Worker + 本地 Kestrel API，发布为 `win-x64` 自包含 EXE；
- **总控：** ASP.NET Core Web API + HTML/Vue 3 管理页；
- **通信：** HTTPS REST 传输命令和文件清单，SignalR 传输心跳和进度；
- **大文件：** 上传一次到对象存储/文件服务，节点按字节范围下载，不经过总控 Web 进程内存中转。

---

## 2. 现有 Python 项目基线

当前仓库已经存在的可复用行为：

1. `web.py`：本地 HTML 控制台、任务启停、任务数据文件管理、分页、历史任务与导出；
2. `run_mp.py`：按字节分片制定固定计划，分配进程和并发；
3. `simple.py`：现有任务 worker，包含资源池、网络出口、会话上下文、远程调用、重试、后置处理和结果分类；
4. `gsanode/byte_range_source.py`：大文件字节范围、行边界对齐和稳定分片标识；
5. `gsanode/local_ledger.py`：SQLite WAL 事实账本、JSONL 投影、连续安全水位与恢复；
6. 目前线程模型可实现高并发，但 Python 统计锁、进程合并、JSON 序列化和进程间孤立增加了复杂度。

C# 版必须先通过黄金样例复制上述行为，不能在迁移语言时顺便改变错误分类、重试或资源使用语义。

---

## 3. 技术栈决策

| 层 | 建议 | 原因 |
|---|---|---|
| 运行时 | .NET 10 LTS，固定最新安全补丁 | 截至文档日期仍在支持周期；不选 .NET 11 STS 作长期节点基线 |
| 节点 GUI | WPF + MVVM | Windows Server/Windows 10/11 部署成熟，远程桌面下稳定 |
| 节点宿主 | Generic Host + `BackgroundService` | 任务生命周期、DI、日志和优雅停止统一 |
| 节点本地 API | ASP.NET Core Kestrel | GUI、本地 HTML 和自动化调用共用一套 API |
| 节点实时状态 | SignalR，无法连接时降级为轮询 | 避免页面每秒读大文件 |
| 有界流水线 | `System.Threading.Channels` | 支持背压、取消和多消费者 |
| HTTP | 长生命周期 `HttpClient` + `SocketsHttpHandler` | 避免端口耗尽和连接池抖动 |
| 节点账本 | `Microsoft.Data.Sqlite` / SQLite WAL，每执行分片单写入器 | 恢复、分页、状态索引与流式导出成熟 |
| 序列化 | `System.Text.Json` source generation | 减少反射和临时分配 |
| 可观测性 | `ILogger` + OpenTelemetry + `System.Diagnostics.Metrics` | 性能数据不依赖 GUI |
| 总控前端 | Vue 3 + TypeScript，构建后静态文件嵌入 ASP.NET Core | 复杂节点、任务、导出、更新管理更易维护 |
| 总控元数据 | PostgreSQL | 任务、节点、分片、租约、导出任务和审计 |
| 大文件/结果 | S3 兼容对象存储（MinIO/云 OSS） | Range GET、断点续传、校验和生命周期清理 |

Microsoft 官方资料：

- [.NET 支持政策](https://dotnet.microsoft.com/en-us/platform/support/policy)
- [自包含单文件发布](https://learn.microsoft.com/dotnet/core/deploying/single-file)
- [ASP.NET Core SignalR 与 BackgroundService](https://learn.microsoft.com/aspnet/core/signalr/background-services)

---

## 4. 目标系统边界

### 4.1 节点负责

- 本地大文件直读或从对象存储下载指定字节范围；
- 字节分片、行边界对齐、有界解析；
- 资源池、网络出口池、会话上下文池和远程任务调用；
- 本地耐久账本、断点恢复、分页和流式导出；
- 向总控上报摘要、安全水位、指标和结果分段引用。

### 4.2 总控负责

- 上传与管理 10–40 GiB 以上任务数据文件；
- 生成不可变任务 manifest，按节点能力分配分片；
- 通过 lease 分配任务，处理节点断线、超时和重分配；
- 展示全局字节进度、发现数、完成数、分类数和节点健康；
- 批量更新节点，但不让节点使用高权限 Git 凭据直接执行任意仓库代码。

### 4.3 非目标

- 第一版不将所有亿级结果实时复制到 PostgreSQL；
- 不把 GUI 列表当作结果存储；
- 不在启动前扫描整个 40 GiB 文件获取总行数；
- 不保证外部网络请求 exactly-once；本地结果使用稳定 ID 幂等提交。

---

## 5. 节点内部架构

```text
WPF GUI / Local HTML
        │ commands + snapshots
        ▼
NodeHost (Generic Host + Kestrel + SignalR)
        │
TaskCoordinator ── CancellationToken / pause gate / lease
        │
        ├─ ByteShardReader (bounded bytes + max line length)
        ├─ RecordParser
        ├─ ResourcePool
        ├─ NetworkRoutePool
        ├─ SessionContextPool
        ├─ CpuComputePool (bounded, ~= logical cores)
        ├─ ExecutionPipeline (up to 2,000 async in-flight)
        ├─ PostProcessQueue (independent retry state)
        └─ ResultCommitter (single writer per shard)
                  ├─ SQLite WAL fact ledger
                  ├─ optional JSONL compatibility projection
                  └─ checkpoint / contiguous safe watermark
```

### 5.1 有界通道

初始值只是基准起点，必须通过实机调优：

| 通道 | 容量建议 | 写入者 | 消费者 |
|---|---:|---|---|
| `ParsedRecords` | `min(concurrency*2, 8192)` | 文件解析器 | 校验调度器 |
| `CpuWork` | `cpuWorkers*4` | 执行流水线 | CPU workers |
| `RetryDelay` | 有界时间轮 | 网络失败处理 | 重试调度器 |
| `WebReview` | `concurrency` | 需要后置处理的结果分类 | 后置处理 workers |
| `Results` | `concurrency*2` + 字节上限 | 所有终态 | 单写入器 |

所有通道同时限制条数和估算字节数。超长行在流式跳过时不得整行读入内存。

### 5.2 2,000 并发的准确含义

- 用户输入：节点总 I/O 并发，默认 2,000；
- 执行通行证：`SemaphoreSlim(2000)` 或等价调度器；
- 每个记录是一个状态机，网络等待期不占用专属线程；
- 资源准备、会话初始化、CPU 阶段和后置处理有独立限流，不一律放到 2,000；
- 只有进入终态且账本提交后才退还对应的背压信用。

### 5.3 CPU 密集计算插件

集群核心不绑定某一种业务算法。CPU 阶段通过 `IComputePlugin` 接口装载，第一版先提供可重复的基准插件和示例转换插件：

1. 使用纯 C# 实现正确性基线；
2. 从现有 Python 实现导出固定输入/输出黄金向量；
3. 使用 BenchmarkDotNet 对单核、多核、批量大小和分配率进行对比；
4. 纯 C# 无法达到目标时，再按插件单独引入 SIMD 或受控 native backend；
5. native 路径必须支持可重入、取消、异常边界、超时和资源释放测试；
6. 每个插件声明 CPU 成本、内存上限、是否线程安全和协议版本，调度器据此限流。

不能在未完成基准测试前承诺某一种 C# 算法与 Python 原生扩展速度相同。系统多数时间如果处于外部 I/O 等待，即使单次 CPU 计算较慢，节点总吞吐也不一定下降；必须使用阶段 profile 判定真正瓶颈。

---

## 6. 10–40 GiB 输入和恢复

### 6.1 不预扫描

任务启动只读取：

- 文件大小；
- 文件标识（任务期间不可变）；
- 分片范围；
- 少量边界数据。

不得启动前统计总行数。UI 分开显示：

- 文件耐久字节进度；
- 已发现有效记录；
- 已耐久提交结果；
- 当前在途/延迟重试数。

文件完成百分比：

```text
Σ(shard.nextSafeOffset - shard.alignedStart)
------------------------------------------------
Σ(shard.rangeEnd - shard.alignedStart)
```

不得再使用 `已完成记录 / 当前已发现记录` 表示文件进度。

### 6.2 分片规则

- 固定 `[rangeStart, rangeEnd)`；
- 起点已在行首则直接读，位于行内才跳过残行；
- CRLF 不得将 `\r` 和 `\n` 中间误判为新行首；
- 行首 `< rangeEnd` 则归当前分片，并完整消费该行；
- 稳定结果 ID = `taskId + planId + shardId + lineStartOffset`。

### 6.3 连续安全水位

`nextSafeOffset` 是已耐久提交的连续前缀末端，不是最大完成偏移。如果前面一条还在重试，后面结果即使已提交，水位也不得跨过空洞。

必须限制乱序窗口，防止一条长重试让后方数百万结果处于“完成但不可退休”状态。

---

## 7. 结果账本、分页和百万级导出

### 7.1 账本模式

每个分片一个 SQLite 账本，一个单写入器批量提交；页面和导出使用只读连接。

主要表：

```sql
TaskManifest(... immutable identity ...)
TerminalResult(lineStart PRIMARY KEY, nextStart, kind, status, record_key,
               payload, committedAt)
CommitLog(sequence PRIMARY KEY, commitId UNIQUE, ...)
Checkpoint(shardId PRIMARY KEY, nextSafeOffset, counters, commitSequence)
```

索引：

- `(status, lineStart)`；
- `(record_key)` 精确搜索；
- 如确有业务键后缀查询需求，额外存储 `domain` 并建索引；
- 不对 `%substring%` 承诺亿级低延迟。

### 7.2 GUI 分页

- 每页 50/100/200，最大 500；
- 使用 keyset/cursor 分页，不用深层 `OFFSET`；
- 返回 `nextCursor` 和 `prevCursor`；
- 列表仅保留当前页，切换筛选取消前一个查询；
- 动态追加不得使当前页反复整表重绘。

### 7.3 导出

导出是后台任务，不是一次 HTTP 请求内的内存拼接：

1. 客户端提交筛选条件；
2. 服务器固化查询快照和导出 ID；
3. 后台 worker 使用顺序只读 cursor 分块写入 TXT/CSV；
4. 显示已写条数、字节数、速度、预估时间和取消；
5. 写完后原子重命名，再提供断点下载；
6. 文件保留时间由策略控制，超时自动删除；
7. 同一任务+筛选+格式可复用已完成且仍有效的导出产物。

---

## 8. 节点 GUI

### 8.1 主页

- 节点 ID、版本、连接状态、本机 CPU/内存/磁盘/网络；
- 本地文件选择、总控任务列表、历史任务；
- 总并发、CPU worker 数、超时、重试、网络出口参数；
- 启动、暂停领取、恢复、安全停止、立即取消；
- 进度必须区分字节、发现、在途、提交和分类。

### 8.2 详情页

- 流水线各通道深度；
- p50/p90/p99 和各阶段耗时；
- 网络路由切换、HTTP 状态、重试延迟队列；
- 设备已注册/使用中/退役；
- 最近结果和按记录精确查询；
- 日志只保留有界最近窗口，完整日志落盘并轮转。

### 8.3 GUI 性能约束

- 界面快照最多 2–4 次/秒；
- 计数器在 worker 本地累加，每 200–500 ms 批量合并；
- 不对每个记录发送 GUI 事件；
- 列表虚拟化，不允许绑定数百万对象；
- GUI 可退出，后台任务继续运行，再次打开后从本地 API 恢复状态。

---

## 9. HTML 总控

### 9.1 基础服务

```text
Browser (Vue 3)
   │ HTTPS + SignalR
Controller API (ASP.NET Core)
   ├─ PostgreSQL: node/task/shard/lease/export/audit metadata
   ├─ Object Storage: source files, result segments, release artifacts
   ├─ Scheduler: capability-aware assignment
   ├─ Export workers
   └─ Update service
        │ mTLS/short-lived node token
        ├─ Node A
        ├─ Node B
        └─ Node N
```

### 9.2 节点注册与心跳

节点首次用一次性 enrollment token 换取节点证书/短期凭据。心跳包含：

- 节点版本与协议版本；
- CPU 核数、内存、磁盘空间和实测能力；
- 当前任务 lease、分片和安全水位；
- 并发、速度、各队列深度和错误摘要；
- 待更新/需重启/磁盘不足等状态。

### 9.3 任务租约

- 总控创建不可变 manifest；
- 节点获取分片 lease，定期续约；
- 节点上报的 commit sequence 必须单调；
- lease 失效后可重分配，同一稳定结果 ID 在总控侧幂等；
- 节点断线不立即判失败，先进入宽限期；
- 任务取消与节点安全停止是两个不同命令。

### 9.4 大文件分发

1. PC 或浏览器使用 multipart 直传对象存储；
2. 总控保存对象 key、大小、分段校验值和完整性状态；
3. 调度器将不重叠字节范围分给节点；
4. 节点通过 Range GET 流式读取或下载到本地缓存；
5. 任务重试复用本地缓存，LRU/保留策略清理；
6. 总控 API 不代理 40 GiB 正文流量。

---

## 10. 更新、发布与仓库

### 10.1 单仓库建议

```text
/src
  /Contracts                 # 节点/总控协议 DTO，版本化
  /Core                      # 分类、重试、稳定 ID、业务接口
  /Node.Engine               # Channel 流水线、文件分片、账本
  /Node.Host                 # Generic Host、Kestrel、SignalR、节点客户端
  /Node.Gui                  # WPF/MVVM
  /Controller.Api            # ASP.NET Core 总控
  /Controller.Workers        # 导出、调度、清理、更新
  /Controller.Web            # Vue 3
/tests
  /Golden                    # Python/C# 对照向量
  /Unit
  /Integration
  /CrashRecovery
  /Performance
/tools
  /FixtureGenerator
  /Migration
/legacy-python               # 迁移期保留当前 Python 实现
```

### 10.2 EXE 发布

节点发布 `win-x64` 自包含包，用户无需另装 .NET：

```powershell
dotnet publish src/Node.Gui/Node.Gui.csproj `
  -c Release -r win-x64 --self-contained true `
  -p:PublishSingleFile=true -p:PublishReadyToRun=true
```

第一版不默认启用 trimming/Native AOT，先避免 SQLite、WPF、序列化或 native 组件的兼容性风险。

产物：

- `IDCheck.Node.exe`；
- 签名的 `release-manifest.json`；
- SHA-256；
- 可选 MSI/MSIX；
- PDB/symbol 单独保留，不默认发给普通节点。

### 10.3 总控批量更新

- CI 从固定 commit 构建、测试和签名产物；
- 总控发布环指定版本、节点分组和最小协议版本；
- 节点下载到 staging，校验签名和 SHA-256；
- 任务空闲时由小型 updater 进程原子替换；
- 启动自检失败自动回滚；
- 节点不保存 GitHub token，也不执行总控下发的任意命令。

---

## 11. 分阶段开发任务

### C0：冻结 Python 行为契约

**交付：**分类、重试、后置处理、网络出口更换、资源使用、文件边界和恢复的黄金样例。  
**验收：**Python 和后续 C# 对同一样例输出同一分类与状态转移。

### C1：解决方案和协议骨架

**交付：**solution、项目边界、DTO 版本、CI、日志与配置。  
**验收：**Windows 可编译，节点和总控完成版本握手。

### C2：字节分片读取器

**交付：**UTF-8/UTF-8 BOM、CRLF/LF、超长行、固定分片、稳定 ID。  
**验收：**T1 边界集不重不漏；10 GiB 首条输出 < 2 秒；无全量扫描。

### C3：SQLite 账本与崩溃恢复

**交付：**单写入器、连续水位、乱序窗口、幂等提交、尾部修复。  
**验收：**在读取、业务、批量提交和 checkpoint 各位置强制终止后，恢复不漏结果，本地账本无重复稳定 ID。

### C4：有界异步执行器

**交付：**Channel 流水线、2,000 I/O 并发、取消、暂停、延时重试。  
**验收：**10 GiB 任务峰值内存符合预算，通道深度受控，停止后无新请求泄漏。

### C5：任务协议插件和 CPU 计算

**交付：**C# 通用任务流、`IExecutionPlugin`/`IComputePlugin` 示例插件、结果分类、CPU 计算、资源池、网络出口、会话上下文和后置处理。  
**验收：**黄金向量 100% 匹配；后置阶段重试直接返回后置队列，不重走前置流程。

### C6：节点本地 API 和 WPF GUI

**交付：**GUI、Kestrel、SignalR、页面分页、查询和后台导出。  
**验收：**2,000 并发下 GUI 操作 p95 < 200 ms；百万结果不加载全表；导出内存增长有界。

### C7：节点自包含 EXE

**交付：**`win-x64` ZIP、启动自检、本地进程锁、日志轮转、崩溃报告。  
**验收：**新装 Windows Server 2022 无需预装 .NET 即可运行；黑框不闪退，启动失败显示明确原因。

### C8：总控 API 与 HTML

**交付：**节点注册、心跳、任务、分片、lease、全局进度、Vue UI。  
**验收：**节点断线/恢复/重分配不导致已提交结果丢失。

### C9：对象存储和多节点分发

**交付：**multipart upload、Range GET、缓存、完整性校验、分片调度。  
**验收：**40 GiB 上传可断点续传；多节点分片字节范围不重叠；总控 Web 内存不随文件大小增长。

### C10：批量更新与回滚

**交付：**签名产物、分批发布、空闲更新、健康检查和自动回滚。  
**验收：**损坏包、签名不匹配、新版本无法启动均不会破坏已安装版本。

### C11：性能与长时稳定性

**交付：**1/10/40 GiB 测试、100/500/1000/2000 并发矩阵、线上故障注入。  
**验收：**24 小时内无无界内存增长，无端口耗尽，页面持续响应，恢复水位正确。

---

## 12. 验收矩阵

### 12.1 正确性

- LF / CRLF / BOM / 无结尾换行；
- 分片起点恰好是行首、行中、CRLF 中间；
- 空行、非法行、超长行；
- 前方长重试+后方先完成；
- 读取器、网络、账本、checkpoint 各位置强杀；
- 同一分片重复执行；
- 文件任务期间被替换或截断时必须中止，不能继续产生不可信结果。

### 12.2 性能

固定同一输入、网络出口集和外部环境，记录：

- 启动到首条业务请求时间；
- 持久字节吞吐、发现条数/秒、提交条数/秒；
- CPU 每核利用率、GC pause、分配率、工作线程数；
- 句柄、socket、TIME_WAIT、连接池命中；
- 通道深度和消费者断粮比例；
- GUI/API p50/p95/p99；
- 账本批次大小、提交耗时、WAL 大小和 checkpoint 耗时；
- 导出吞吐、临时空间和峰值内存。

### 12.3 性能门槛初稿

- 10 GiB 任务无启动前全扫描；
- 开始后 2 秒内出现首批可处理记录（本地 SSD）；
- 2,000 并发下 GUI p95 < 200 ms，本地 API p95 < 300 ms；
- 结果数从 10 万增长到 1,000 万时，普通分页内存基本不变；
- 后台导出不停止业务 worker；
- 强杀恢复后不跳过未提交条目；
- 最终吞吐以实际外部延迟、网络出口质量和 CPU 计算 profile 为准，不以“并发数”代替吞吐验收。

---

## 13. 风险与回退

| 风险 | 缓解 |
|---|---|
| C# CPU 计算 与 Python 结果或性能不一致 | 黄金向量 + BenchmarkDotNet；保留可插拔 native backend |
| 2,000 并发导致端口/网络出口/上游拥塞 | 全局和各阶段独立限流，以延迟与错误率自适应降载 |
| GUI 事件风暴 | 批量指标、固定快照频率、虚拟化列表 |
| SQLite 单写入瓶颈 | 每分片账本、批量事务、一个写入器；以 profile 而不是猜测决定是否换引擎 |
| 总控中央库被亿级明细压垮 | 中央只存元数据/摘要，明细放对象存储；需跨任务分析再引入 ClickHouse |
| 迁移期一次重写风险 | Python/C# 并行对照，按 C0–C7 逐步替换，保留 Python 节点作回退 |

---

## 14. 最终建议

1. **不直接从 GUI 开始。** 先做 C0–C5 的无界面引擎，证明正确性、恢复和性能；
2. **单进程 2,000 async 是第一目标，不是强制值。** 真实最佳并发由 CPU、网络出口质量、网络延迟、上游和磁盘联合决定；
3. **先用单进程充分利用多核，再证明多进程必要。**
4. **节点本地耐久、总控只管理。** 不要将每条结果同步 RPC 到总控数据库；
5. **进度以连续安全字节为准。** “已完成/已发现”只是当前队列比例，不是大文件完成百分比；
6. **项目保持单仓库、多产物、版本化协议。** 总控批量升级使用签名发布包和可回滚 updater，不用节点直接 `git pull` 作生产更新。

