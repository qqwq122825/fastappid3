# 通用高并发执行集群 C# GUI 节点 EXE 与 HTML 总控开发方案

> 文档状态：专业评审修订稿 r3（Mac开发／Windows服务器运行，两阶段实施）；尚未实现，须分别验收P1/P2  
> 编写日期：2026-11-30（Asia/Shanghai）；评审修订：2026-11-30  
> 对应 Python 基线：`v2026.11.30.2` / commit `78073e2`  
> 目标：第一阶段交付WPF与单Host执行架构，以Google请求验证10/20异步并发；第二阶段完成业务适配、10–40 GiB输入及HTML多节点总控，2,000并发仅为受控上游上的待测目标。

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

- **节点：** 独立 `Node.Host` Windows Service 执行引擎 + WPF GUI 客户端 + Host 内本地 Kestrel API，分别发布 `win-x64` 自包含 EXE；“单进程引擎”不包含 GUI/updater。
- **总控：** ASP.NET Core Web API + HTML/Vue 3 管理页；
- **通信：** HTTPS REST 传输命令和文件清单，SignalR 传输心跳和进度；
- **大文件：** 上传一次到对象存储/文件服务，节点按字节范围下载，不经过总控 Web 进程内存中转。

---

## 开发机与运行机（按用户最新确认执行）

- 开发目录：`/Users/xxx/Documents/并发c#`；用户在 **macOS Apple Silicon** 上开发；最终 **win-x64 EXE在用户的Windows服务器运行**。保留C#+WPF，不改成HTML替代，也不要求Mac本地运行WPF/安装Windows虚拟机。
- Contracts/Engine/Probes与Host console模式采用跨平台 `net10.0`；Windows专有服务能力隔离，不能让核心类库依赖WPF或Windows-only API。Mac可先实现/测试核心、网络请求和CLI。
- WPF项目采用 `net10.0-windows`、`UseWPF=true`；Mac构建显式启用 `EnableWindowsTargeting=true`。初版不启用trimming/Native AOT/ReadyToRun；跨目标构建成功不等于Windows UI运行验收通过。
- 成品优先在Mac交叉发布win-x64自包含包；若真实依赖有Windows-only构建步骤，记录实际错误，提供Windows构建脚本在服务器/Windows构建机完成，不能据此声称C#不能在Mac开发。
- 服务器验收必须来自实际EXE与真实WPF窗口；服务器需Windows桌面体验/可交互RDP会话。若实际服务器是Server Core，只能验Host，WPF完整验收仍需带桌面的Windows环境。`SERVER_OS_VERSION`、`SERVER_DESKTOP_MODE`目前待用户执行环境检查后填入，不能假定已确认。
- AI无法连接服务器时，先交付代码、发布包或明确的待构建项、一键启动/验收脚本及操作说明；记录 `DEVELOPMENT_DELIVERED / SERVER_ACCEPTANCE_PENDING`。这不阻塞Mac开发，但不能签P1_ACCEPTED。用户在服务器运行并回传真实日志/截图，独立AI核验后再放行。
- SDK只要求开发/构建机器具备；自包含Windows成品运行不要求服务器预装.NET SDK。服务器验收入口须可用系统自带Windows PowerShell 5.1，不能默认服务器已安装pwsh7或dotnet CLI；交付的AcceptanceCli也发布为win-x64可执行文件。

官方依据：[Windows目标在macOS上的构建开关](https://learn.microsoft.com/dotnet/core/tools/sdk-errors/netsdk1100)、[WPF只在Windows运行](https://learn.microsoft.com/dotnet/desktop/wpf/overview/)。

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
| 运行时 | .NET 10 LTS，固定 SDK 与安全补丁版本 | 保持迁移基线稳定；选择版本时核对实际支持终止日期，不能仅凭 LTS/STS 推断剩余寿命 |
| 节点 GUI | WPF + MVVM | Windows Server/Windows 10/11 部署成熟，远程桌面下稳定 |
| 节点宿主 | Generic Host + `BackgroundService` + Windows Service | GUI 与引擎进程分离；任务生命周期、服务恢复、DI、日志和优雅停止统一 |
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
- [Windows Service 托管](https://learn.microsoft.com/dotnet/core/extensions/windows-service)
- [SQLite WAL、长读事务与 checkpoint](https://www.sqlite.org/wal.html)
- [S3 GetObject：Range、versionId 与条件请求](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html)
- [HttpClient 生命周期、代理和 Cookie 隔离](https://learn.microsoft.com/dotnet/fundamentals/networking/http/httpclient-guidelines)

---

## 4. 目标系统边界

### 4.1 节点负责

- 本地大文件直读或从对象存储下载指定字节范围；
- 字节分片、行边界对齐、有界解析；
- 资源池、网络出口池、会话上下文池和远程任务调用；
- 本地耐久账本、断点恢复、分页和流式导出；
- 向总控上报摘要、两级安全水位、指标和已持久化结果分段引用；本地提交不等于集群已确认。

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
- 不保证外部网络请求 exactly-once；本地结果与集群结果发布使用稳定 ID 幂等提交。节点永久丢盘后，尚未复制的本地结果允许重算，外部调用可能重复；不得把这些结果描述为“已获集群耐久确认”。

---

## 5. 节点内部架构

```text
WPF GUI.exe / Local HTML (可独立退出)
        │ authenticated loopback API + snapshots
        ▼
Node.Host.exe Windows Service (Generic Host + Kestrel + SignalR)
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
                  ├─ checkpoint / localCommittedOffset
                  └─ ResultReplicator → immutable segments → Controller acceptance
                                                           └─ replicatedSafeOffset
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
- 活动记录上限默认 2,000；HTTP 在途请求另设 `SemaphoreSlim(2000)` 或等价调度器，资源初始化/后置请求也计入节点请求预算；延时重试等待期间不占 HTTP 通行证。
- 每个记录是一个状态机，网络等待期不占用专属线程；
- 资源准备、会话初始化、CPU 阶段和后置处理有独立限流，不一律放到 2,000；
- 只有进入终态且账本提交后才退还活动记录信用；HTTP 通行证在响应消费/释放后归还，不能持有到记录退休；
- 乱序窗口信用必须等连续水位跨过该记录才释放，不能随任意终态提交释放；读入同时受活动记录、窗口条数和窗口字节三重约束；
- 延时重试、后置处理不得重新申请自己已持有的活动记录信用；持有稀缺资源时不得等待需要同一资源才能排空的队列；
- `HttpClient`/handler 按代理路由与安全隔离域有界复用；会话 Cookie/认证状态不得跨记录串用，响应正文设置流式读取和解压后大小上限。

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

文件进度采用**完整物理行的耐久覆盖字节**，分母始终是不可变源文件大小，不能使用理论分片终点减对齐起点：

```text
N = manifest.sourceSize
localDurableBytes = Σ length([alignedStart_i, localCommittedOffset_i))
replicatedDurableBytes = length(union(acceptedDurableIntervals))
localProgress = localDurableBytes / N
clusterProgress = replicatedDurableBytes / N
```

- `localProgress` 的求和只包含同一固定计划、当前选定执行视图中不重叠的物理行归属区间；不得把旧/新 lease 的本地计数相加。单节点只承担部分任务时，该值表示对整个源文件的本地贡献；分片自己的进度在拥有字节总量未知时不报百分比。
- `localCommittedOffset` 即原 `nextSafeOffset`；可越过理论 `rangeEnd`，但不得超过 `N`，也不得越过未提交的物理行。尚未发现对齐起点的分片贡献为 0；空分片的区间长度为 0，不单独做除法。
- 空行、非法行、超长行、BOM 和换行符同样计入物理字节覆盖；跳过记录也须提交终态，不能靠读取游标推进耐久进度。
- `acceptedDurableIntervals` 只能由第 9.3 节已确认的结果分段推导，包含此前已接受的 epoch；重叠区间取并集。集群另显示连续 `replicatedSafeOffset`，不得把最大完成偏移当作连续水位。
- `N == 0` 时避免除零；在空输入状态经耐久确认前显示“待确认”，确认后显示 100%。非空任务只有所有分片读尽、无在途/重试、完整物理覆盖且结果发布获确认，才能转为集群 `Completed`。
- 回归样例：14 字节输入 `A----1\nB----2\n`，范围 `[0,4)`/`[4,14)`，完成贡献为 7+7，进度 14/14=100%；一条 30 字节行跨 `[0,10)`/`[10,20)`/`[20,30)` 时贡献为 30+0+0，仍为 100%，不能出现负分母或除零。

不得再使用 `已完成记录 / 当前已发现记录` 表示文件进度；百分比越界须作为契约错误报警，不能仅在 UI 截断掩盖。

### 6.2 分片规则

- 固定 `[rangeStart, rangeEnd)`；
- 起点已在行首则直接读，位于行内才跳过残行；
- CRLF 不得将 `\r` 和 `\n` 中间误判为新行首；
- 行首 `< rangeEnd` 则归当前分片，并完整消费该行；
- 稳定结果 ID = 结构化元组 `(taskId, sourceVersion, planId, shardId, lineStartOffset)`，采用规范化编码，禁止无分隔字符串拼接；`sourceVersion` 必须是跨机器一致的源身份，不使用节点本地路径/mtime 代替对象版本；
- `leaseEpoch`/`attemptId` 只标识执行尝试，不进入稳定结果 ID；重分配保持原逻辑分片与计划，运行并发调整不重建计划；
- 同样支持 Python 基线的单独 CR 换行；UTF-16/UTF-32 明确拒绝，非法 UTF-8 进入有界非法行终态。

### 6.3 连续安全水位

`nextSafeOffset` 是已耐久提交的连续前缀末端，不是最大完成偏移。如果前面一条还在重试，后面结果即使已提交，水位也不得跨过空洞。

必须限制乱序窗口，防止一条长重试让后方数百万结果处于“完成但不可退休”状态。窗口条数/字节预算见 12.3；长期重试须受累计时间与尝试数双重上限约束，耗尽后按冻结的业务分类提交，不能永久阻塞水位。

本地水位只由同一 SQLite 事务已提交的连续物理终态推导；外部 checkpoint 是可重建投影。崩溃后只信账本，不信更靠前的缓存游标；跨节点恢复另遵循 `replicatedSafeOffset`，不能直接使用心跳携带的本地水位。

---

## 7. 结果账本、分页和百万级导出

### 7.1 账本模式

每个分片一个 SQLite 账本，一个单写入器批量提交；页面和导出使用只读连接。

主要表：

```sql
TaskManifest(... immutable sourceVersion / planId / parser / business versions ...)
TerminalResult(lineStart PRIMARY KEY, nextStart, kind, status, record_key,
               payload, payloadHash, commitBatchSequence, committedAt)
CommitLog(sequence PRIMARY KEY, commitId UNIQUE, ...)
Checkpoint(shardId PRIMARY KEY, localCommittedOffset, counters, commitSequence)
PendingStage(lineStart PRIMARY KEY, stage, retryAttempt, nextEligibleAt,
             contextVersion, boundedContext)
ReplicationOutbox(segmentId PRIMARY KEY, firstSequence, lastSequence,
                  objectKey, checksum, publicationState)
```

账本约束：

- 上述为逻辑表草图，不是可直接执行的迁移 SQL；C3 必须交付带字段类型、约束、索引及 schema 版本的真实迁移。
- 一个数据库严格绑定一个不可变逻辑分片；否则 `lineStart` 单列主键不成立。`TerminalResult` 只追加、不更新、不删除；重复 ID+相同内容幂等，内容冲突报警并隔离，不静默覆盖。
- 终态、`CommitLog`、计数器、水位及对应 `PendingStage` 删除在同一事务内提交；待发布 outbox 必须耐久可重建。外部调用与本地事务不能假装成原子操作。
- `PendingStage` 用于可恢复的后置阶段与重试；不落盘明文令牌，过期上下文按版本化恢复策略重建。不能声称仅终态表就能保证崩溃后不重走前置流程。
- `durability=process` 使用 WAL + `synchronous=NORMAL`，只承诺进程崩溃恢复；`durability=power_loss` 使用 WAL + `synchronous=FULL` 并以实际存储可靠性为前提。两模式均不得把 `COMMIT` 前的结果算作已提交。
- 配置 checkpoint、busy timeout、事务条数/字节/时长上限；连接启动时读取并核验 PRAGMA。不可把活动 WAL 数据库直接复制为备份，也不把 WAL 数据库置于网络共享盘。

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
2. 服务器持久化导出 ID、规范化筛选、格式/列版本，以及每个逻辑分片的 `maxCommitBatchSequence`；这是一组分片上界，不宣称跨分片同一时刻的全局事务快照；
3. 只查询追加且不可变的终态，增加 `commitBatchSequence <= capturedUpperBound`；每块使用短读事务和 `lineStart` keyset，读完关闭 reader/事务后才写文件，不用整个导出周期的长读事务；
4. 显示已写条数、字节数、速度、预估时间和取消；
5. 写完后原子重命名，再提供断点下载；
6. 文件保留时间由策略控制，超时自动删除；
7. 复用键必须包含任务/计划/源版本、各分片快照上界、筛选、格式及列版本；运行中任务不能仅按相同筛选复用旧导出。

单块默认最多 1,000 行且序列化后不超过 8 MiB，读事务最长目标 1 秒，超限则取消并缩小块重试；无法在阈值内读取时使导出显式失败，不持有快照等待网络下载。全任务排序 cursor 使用 `(shardId, lineStart)`，并发分片数受控。跨节点导出只读取已接受的不可变结果分段及其冻结 manifest，不临时向在线节点拉取未复制数据。

WAL 软阈值 512 MiB/库，硬阈值 1 GiB/库：软阈值降低/暂停导出并主动尝试 checkpoint；不得强制破坏活跃读事务；到硬阈值暂停该库的新业务准入，排空有界在途并处理阻塞读者。不能把 `journal_size_limit` 当作有读者时的 WAL 硬上限。磁盘低水位处理见 12.3。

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
- GUI 关闭即结束 GUI 进程，不向 Host 发送取消命令；Windows Service 独立运行，用户注销也不依赖 GUI 存活；再次打开从认证本地 API 恢复状态。
- 服务安装/升级需要管理员授权，日常 GUI 使用不要求管理员；服务采用最小权限专用身份，数据放在带 ACL 的 ProgramData 目录，GUI 偏好放用户目录。
- 服务停止执行“停止领取→禁止新业务调用→有界排空→提交账本→退出”；超过停止期限只承诺已提交状态可恢复，未复制结果不提升集群水位。系统重启后的自动启动/恢复、服务重复启动锁和卸载数据保留均列入 C7。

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
- 当前任务 lease、分片、`leaseEpoch`、`attemptId`、`localCommittedOffset`、`replicatedSafeOffset`；
- 并发、速度、各队列深度和错误摘要；
- 待更新/需重启/磁盘不足等状态。

### 9.3 任务租约

#### 9.3.1 身份、租约与旧执行者隔离

- 总控创建不可变 manifest，冻结源对象版本、解析器/业务契约版本、逻辑分片及稳定 ID 编码；协议 DTO 与 manifest 均有 schema 版本。
- 每个逻辑分片保存 `leaseEpoch`（递增 64 位整数）、`attemptId`、owner、到期时间、任务取消代次；获取/重分配通过 PostgreSQL 事务及分片行锁或等价 CAS 实现，epoch 不复用。
- 续约、进度、发布结果、完成确认必须携带 `leaseEpoch`；总控在同一分片事务中核验 owner、epoch、未取消且租约有效，再写入接受记录。重分配与结果接受使用同一串行化边界，避免“校验后失效仍提交”。
- `commitSequence` 只在 `(shardId, leaseEpoch, attemptId)` 内单调，不能跨执行实例直接比较；稳定结果 ID 不随 epoch 改变。
- 默认心跳 5 秒、租约 30 秒、续约请求预算 5 秒；宽限已包含在这 30 秒中，不额外无限延长。总控以数据库时间判定失效；节点根据成功续约请求的本地单调计时、扣除耗时与安全余量设置更早的停止准入期限，不依赖节点墙钟对齐。
- 到本地截止期限未续约，节点停止新业务请求和阶段切换，尽力取消在途，但不能保证已发出的外部请求撤销。隔离仅保证旧执行者不能再修改总控权威状态，不等于外部副作用 exactly-once。
- 已在有效租约下接受的历史结果继续有效，不能因 epoch 更新而删除；旧 epoch 的迟到发布/心跳/完成确认被拒绝，孤立上传对象只按未引用对象策略回收。
- 任务取消先持久化取消代次并拒绝新的接受/领取，再通知节点；节点安全停止只影响本机，不能隐式取消整个任务。控制命令携带幂等 commandId，SignalR 通知不能代替持久化命令及确认。

#### 9.3.2 两级提交与结果复制

| 状态 | 达成条件 | 故障承诺 |
|---|---|---|
| `LocalCommitted` | 本地账本事务完成，得到 `localCommittedOffset` | 受 7.1 的耐久模式约束；节点永久丢盘后未复制部分可重算 |
| `ClusterAccepted` | 不可变结果分段完整上传、校验通过，总控事务接受分段引用 | 可由其他节点从共享存储恢复，不依赖原节点在线 |
| `replicatedSafeOffset` | 已接受物理终态构成的连续前缀末端 | 是跨节点恢复起点，不是最大的已接受偏移 |

发布顺序固定：

1. 从已提交账本生成不可变结果分段，含源/计划/分片身份、epoch/attempt、稳定 ID、物理区间、内容哈希、批次范围、schema 版本；段默认最多 64 MiB 或 10,000 条，低流量最长 5 秒封段。
2. 分段上传到不可变对象 key，记录长度与 SHA-256；完成并通过存储校验后提交分段 manifest。校验不得只把 multipart ETag 当作整对象 SHA-256，也不让总控 Web 进程逐条中转正文。
3. 接受端验证段内容/索引与 manifest 一致、区间归属合法、终态结构完整，再在 9.3.1 的租约事务中登记引用并更新覆盖/连续水位。验证可以交给有界后台 worker，但最终权威提交仍须重新核验租约；心跳自报偏移不作为证据。
4. 一个任务分片的重叠发布由有界接受 worker 串行合并，以不可变分段索引/规范化结果块执行稳定 ID 去重，不要求亿级结果 ID 全进入 PostgreSQL。相同 ID 相同内容不重复计数；同一 ID 内容冲突隔离告警，保留已接受结果，不以迟到内容覆盖。
5. 接受成功的引用、规范化结果块版本及水位在同一元数据事务提交；上传成功但事务失败是未引用对象，允许幂等重试。已接受对象由引用保护，禁止生命周期规则提前删除。节点收到确认后更新 outbox，才可按保留策略清理本地副本。
6. 确认响应丢失时以 segmentId 查询/重试；租约已失效时不能把旧 outbox 直接按新 epoch 发布。接管者根据已接受 manifest 恢复，未确认内容重算或经新执行者校验后重新生成分段。

接管节点先加载已接受的分片快照，从 `replicatedSafeOffset` 继续读取；遇到前缀之后已接受的乱序稳定 ID 时跳过业务调用并保留其终态，不能只恢复水位而丢弃已接受的后方结果。本地已有但未获集群接受的结果不自动计入全局完成量。

复制故障不会让水位前移：可继续运行但未确认结果积压受 12.3 预算限制，触顶暂停准入。异步复制的“5 秒封段”不是结果不丢失的 RPO 保证；只有 `ClusterAccepted` 才获跨节点耐久承诺。总控或共享存储不可用时不授予新租约；本地独立模式可运行，但明确无集群接管保证。

集群任务只有全部逻辑分片读尽、完整物理区间已获接受、连续链无洞、无未决冲突且取消代次未改变时才为 `Completed`。备份/恢复必须共同覆盖总控元数据与其引用的对象版本，定期执行恢复演练。

#### 9.3.3 本地与管理面安全

本地 Kestrel 默认只绑定 loopback；仍必须鉴权，不能把 localhost 当作认证。WPF 使用受 Windows ACL 保护的用户授权凭据；本地 HTML 使用短期会话、严格 Origin/CORS 与 CSRF 防护，拒绝浏览器跨站启停/导出请求。总控启停、下载、更新按角色授权并写审计；节点证书可轮换/吊销，对象凭据只授予指定任务 key 的最小权限，不记录敏感输入、密码或令牌到日志/遥测。

### 9.4 大文件分发

1. PC 或浏览器使用 multipart 直传对象存储；上传会话持久化 uploadId、part number、已确认分段及校验值，重开浏览器后可继续，过期会话/孤立分段有清理策略。
2. 完成上传、校验和确认前不得调度。manifest 固定对象 key、versionId、大小与校验算法/值；未提供版本化的存储必须采用不可覆盖 key 并用条件读取，不能只保存可变 key。
3. 调度器分配不重叠的**逻辑行首范围** `[rangeStart, rangeEnd)`；实际网络读取可重叠边界字节，不能把“下载范围不重叠”误当作正确性条件。
4. 节点以固定对象版本执行 Range GET；HTTP Range 的闭区间与内部半开区间须显式转换。校验 206、Content-Range、实际长度及对象版本，拒绝忽略 Range 的 200 响应或版本变化；EOF/416 只能在已知大小契约下判定，不能当成功的空数据。
5. 起点读取必要前置字节识别 LF/CRLF/CR 与 BOM；落在行中则用有界块扫描到下一行首，保留全局绝对偏移。归属当前分片的最后一行跨 `rangeEnd` 时，继续按同一版本追加 Range，直到行尾或 EOF；不能按固定少量 overlap 假设超长行必定完整。
6. 超长行只保存有界预览/长度/哈希并流式跳过，但仍完整确认其物理区间后提交。边界扫描可能很长，不预先扫描全部边界，也不对任意长首行承诺两秒可处理记录；该启动 SLA 只适用于 12.3 的受控正常输入。
7. 缓存键包含源版本、绝对区间、校验及格式版本；缓存路径偏移须映射回源绝对偏移。LRU 不能删除活跃/待复制数据；校验失败重新下载或失败停机，禁止拼接不同版本。
8. 总控 API 不代理 40 GiB 正文流量。分发测试覆盖“范围前一字节为 CR、当前为 LF”、换行跨网络块、长行跨多个 Range、截断响应、超时续传及下载中对象替换。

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

节点发布包含独立 Host、GUI、updater 的 `win-x64` 自包含包，用户无需另装 .NET；不再承诺只有一个物理 EXE：

```powershell
dotnet publish src/Node.Host/Node.Host.csproj `
  -c Release -r win-x64 --self-contained true `
  -p:PublishSingleFile=true -p:PublishReadyToRun=true -o artifacts/host

dotnet publish src/Node.Gui/Node.Gui.csproj `
  -c Release -r win-x64 --self-contained true `
  -p:PublishSingleFile=true -p:PublishReadyToRun=true -o artifacts/gui
```

第一版不默认启用 trimming/Native AOT，先避免 SQLite、WPF、序列化或 native 组件的兼容性风险。

产物：

- `IDCheck.Node.Host.exe`、`IDCheck.Node.Gui.exe`、独立 updater 及服务安装/卸载入口；native SQLite 等依赖以实际发布清单为准，不能只复制主 EXE；
- 签名的 `release-manifest.json`；
- SHA-256；
- 可选 MSI/MSIX；
- PDB/symbol 单独保留，不默认发给普通节点。

### 10.3 总控批量更新

- CI 从固定 commit 构建、测试和签名产物；
- 总控发布环指定版本、节点分组和最小协议版本；
- 节点下载到 staging，校验签名和 SHA-256；
- 任务空闲或安全排空后，由独立 updater 停止服务并切换版本目录；Windows 锁定的运行中 EXE 不原位覆盖，健康检查成功才更新活动版本指针；
- 启动自检失败自动回滚二进制；账本/配置采用向后兼容迁移，破坏性迁移须先备份并提供可验证数据恢复，不能把换回旧 EXE 当作数据回滚；
- 节点不保存 GitHub token，也不执行总控下发的任意命令。

---

## 11. 完整能力技术检查清单（不是独立派发阶段）

### C0：冻结 Python 行为契约

**交付：**分类、重试、后置处理、网络出口更换、资源使用、文件边界、恢复的黄金样例；稳定身份、两级水位、租约状态机及预算契约。  
**验收：**Python 和后续 C# 对同一样例输出同一分类与状态转移；七项评审修订均有对应测试 ID 和负责人，契约签字后才冻结基线。

### C1：解决方案和协议骨架

**交付：**solution、独立 Windows Service/GUI 项目边界、版本化 manifest/DTO、CI、日志与配置；租约接受事务与对象发布协议设计。  
**验收：**Windows 可编译，节点和总控完成版本握手。

### C2：字节分片读取器

**交付：**UTF-8/UTF-8 BOM、CRLF/LF、超长行、固定分片、稳定 ID。  
**验收：**T1 边界集不重不漏（含单独 CR）；两个进度反例完成均精确为 100%，空文件不除零；受控正常 10 GiB 输入首条输出 < 2 秒，无全量扫描。

### C3：SQLite 账本与崩溃恢复

**交付：**真实迁移 SQL、单写入器、事务原子水位、乱序窗口、PendingStage/outbox、两种耐久模式、幂等提交、JSONL 投影尾部修复。  
**验收：**在读取、业务、批量提交和 checkpoint 各位置强制终止后，恢复不漏结果，本地账本无重复稳定 ID；另测后置恢复、提交确认丢失及断电模式，账本与投影冲突以账本为准。

### C4：有界异步执行器

**交付：**Channel 流水线、2,000 I/O 并发、取消、暂停、延时重试。  
**验收：**按 12.3 固定机器/负载验证 10 GiB 内存和队列预算；长重试不突破退休窗口；停止准入后无新业务请求启动，已发请求取消为尽力而为。

### C5：任务协议插件和 CPU 计算

**交付：**C# 通用任务流、`IExecutionPlugin`/`IComputePlugin` 示例插件、结果分类、CPU 计算、资源池、网络出口、会话上下文和后置处理。  
**验收：**黄金向量 100% 匹配；后置阶段重试及 PendingStage 已提交后的崩溃恢复均直接返回后置队列；无法恢复的上下文按冻结策略处置，不承诺外部调用恰好一次。

### C6：节点本地 API 和 WPF GUI

**交付：**GUI、Kestrel、SignalR、页面分页、查询和后台导出。  
**验收：**按 12.3 定义测量 GUI 操作 p95 < 200 ms；百万结果不加载全表；并发导出结果与冻结上界一致，短事务不使 WAL 超预算；关闭 GUI 不停止任务，本地未授权调用被拒绝。

### C7：节点自包含 EXE

**交付：**`win-x64` ZIP、启动自检、本地进程锁、日志轮转、崩溃报告。  
**验收：**新装带桌面体验的 Windows Server 2022 无需预装 .NET 即可安装运行；GUI 退出/用户注销/系统重启后 Host 行为符合 8.3；Server Core 仅验收无 GUI Host；启动失败显示明确原因。

### C8：总控 API 与 HTML

**交付：**节点注册、心跳、任务、分片、fencing lease、版本化控制命令、两级进度、Vue UI；使用测试存储适配器验证接受事务。  
**验收：**A 失联→B 接管→A 恢复时旧 epoch 不能更新权威状态；已获 ClusterAccepted 的结果不依赖原节点存活；仅本地提交的丢盘部分从 replicatedSafeOffset 重算，不计作已获集群确认的结果丢失。

### C9：对象存储和多节点分发

**交付：**multipart 续传、固定版本 Range GET、边界追加读取、缓存、完整性校验、结果分段复制/outbox、稳定 ID 去重索引及接管恢复。  
**验收：**40 GiB 上传可断点续传；逻辑行首范围不重叠且所有物理行不重不漏，边界下载允许重叠；上传/接受/确认各点强杀及永久丢盘后符合两级承诺；总控 Web 内存不随文件大小增长。C8+C9 联合通过前不宣布多节点容灾完成。

### C10：批量更新与回滚

**交付：**签名产物、分批发布、空闲更新、健康检查和自动回滚。  
**验收：**损坏包、签名不匹配、新版本无法启动均不会破坏已安装版本；服务切换、二进制回退及账本 schema 回退/恢复分别演练。

### C11：性能与长时稳定性

**交付：**1/10/40 GiB 测试、100/500/1000/2000 并发矩阵、隔离测试环境故障注入、固定种子/硬件/配置及原始指标报告；生产故障演练另行审批。  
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
- 文件任务期间被替换或截断时必须中止，不能继续产生不可信结果；
- `R1`：复制前/上传完成后/接受事务后/确认响应前逐点断电或强杀，验证 LocalCommitted 与 ClusterAccepted 的区别；永久丢盘后重放未复制部分，已接受后方乱序结果不丢；
- `R2`：网络分区、租约交接与旧请求延迟到达，旧 epoch 被拒绝；取消与发布竞争由同一权威事务决定，重复控制命令不重复执行；
- `R3`：14 字节两分片、30 字节跨三分片长行、空文件、全非法行均有正确进度；任务未读尽不能仅靠计数标为完成；
- `R4`：GUI 退出、用户注销、服务停止超时与重启，任务状态可恢复；
- `R5`：持续写入同时导出百万终态，输出恰等于冻结批次上界，迟到低 offset 终态不串入；WAL 软/硬阈值、取消和磁盘满得到明确状态；
- `R6`：网络块/Range 边界的 CRLF、超长行、固定对象版本、错误 Content-Range、截断/200/416 响应；
- `R7`：内存、未复制积压、窗口、连接及磁盘预算触顶时降载/暂停而非无界增长；令牌脱敏、本地 API 鉴权及跨站控制拒绝。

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

### 12.3 可执行性能门槛与资源预算（首轮工程目标，非已测结果）

参考环境先固定为：Windows Server 2022 Desktop Experience x64、8 个逻辑 CPU、32 GiB RAM、本地 NVMe、至少 250 GiB 可用数据盘；记录实际 CPU/SSD 型号、.NET/SQLite 版本、网络速率与所有配置。Host 与 GUI 分别统计，再汇总节点预算。

可重复上游使用隔离模拟服务：固定随机种子，响应延迟 50/200/1000 ms 三档，无故障及 1%/10% 可重试故障三档；延时分布、限流/超时响应及响应大小写入 fixture。正常性能输入行长不超过 4 KiB、单行硬上限 64 KiB；超长/非法数据作为独立正确性负载。CPU 插件、冷/热缓存、导出开/关、结果 payload 分布分别记录，真实外部服务仅作补充，不代替可重复基准。

| 项目 | 初始硬预算/门槛 | 达到阈值时行为 |
|---|---|---|
| Host 内存 | Private Bytes 峰值 <= 4 GiB；GUI <= 512 MiB | 80% 软水位停止新增准入并排空；触达硬预算测试失败，不宣称可在任意负载维持 2,000 并发 |
| 内存趋势 | 24h 稳态最后 6h 的每小时 Private Bytes 中位数拟合斜率 <= 10 MiB/h，且总预算不超限 | 超标判失败，结合 GC/池/缓存数据定位；趋势通过也不等于证明不存在泄漏 |
| 内存子预算 | 通道/延时队列/乱序元数据合计 256 MiB；会话上下文合计 256 MiB；响应正文合计 256 MiB；SQLite cache 合计 128 MiB | 使用按字节计费的配额，不仅限制对象数；无法获取配额时背压 |
| 单项数据 | 输入行 64 KiB；结果 256 KiB；解压后响应正文 1 MiB；会话上下文 128 KiB | 有界预览/哈希或明确分类失败，禁止静默截断业务关键字段 |
| 乱序与活跃记录 | 活动记录 <= 2,000；未退休窗口 <= 8,192 条且元数据 <= 64 MiB | 三类信用分别计费；窗口满停止读入，优先处理前缀空洞 |
| 网络与重试 | 在途 HTTP <= 2,000；handler/路由池 <= 128；会话 <= 2,000；初始累计尝试 <= 8、耗时 <= 120 秒 | 代理/路由另设分组限流，池满 LRU 只回收空闲实例；业务确需不同重试上限必须进入 C0 版本化契约，不能暗改 Python 分类 |
| 磁盘积压 | 未获集群确认的本地结果 <= 10 GiB/节点；WAL 512 MiB 软/1 GiB 硬阈值每库 | 8 GiB 积压软水位降载，10 GiB 暂停准入；WAL 依 7.3 处理；未接受结果不得清理冒充成功 |
| 磁盘空间 | 低于 max(20 GiB, 卷容量 10%) 停止新任务/导出/业务准入；低于 5 GiB 进入 DiskPressure | 前一阈值留排空余量；分配缓存/导出前预留空间。写满/IO 错误不更新水位，停止任务并保留最后已提交状态 |
| SQLite 写入 | 每批 <= 256 条且 <= 8 MiB；低流量最长 100 ms 触发提交 | 单写入器；事务开始前编码准备，批次/时长以 profile 调整并记录 |
| 前台查询 | 当前页 <= 500；导出同时运行 <= 1/节点；活跃账本读写库数初始 <= 16 | 跨分片顺序/有界归并，不创建随总分片数增长的连接/cache |

预算通过工程试验才能调整；降低并发是合法保护措施，但在被测 2,000 并发档降载后不能将该档性能标记通过。

测量口径：GUI 操作延迟为自动化输入到本地可见确认，不把每 250–500 ms 才刷新的完整统计快照混作按钮响应；本地 API 从客户端发出请求到完整响应，固定端点/分页大小。每档预热 5 分钟、测量至少 15 分钟且至少 1,000 次交互，报告样本数及 p50/p95/p99；10 万/1,000 万结果下相同查询的增量峰值内存差 <= 64 MiB，排除账本文件页缓存后仍需报告总 Private Bytes。启动两秒 SLA 仅适用正常行长本地 SSD fixture，超长首行报告扫描速度/取消响应而不承诺两秒发现有效行。

以下指标与上述预算共同验收：

- 10 GiB 任务无启动前全扫描；
- 开始后 2 秒内出现首批可处理记录（本地 SSD）；
- 2,000 并发下 GUI p95 < 200 ms，本地 API p95 < 300 ms；
- 结果数从 10 万增长到 1,000 万时，相同普通分页的增量峰值内存差 <= 64 MiB；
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
| 本地丢盘与旧 lease 双写 | 两级水位 + 不可变结果段 + 接受事务 fencing；未复制部分允许重放 |
| 长导出/WAL 与磁盘耗尽 | 不可变终态批次上界、短事务、磁盘预留和硬预算暂停 |
| 更新回退与数据库不兼容 | 二进制与 schema 分别验证回退；破坏性迁移需独立备份/恢复 |

---

## 14. 最终建议

1. **按两阶段交付。** P1先做架构/WPF和Google的10/20并发功能验证；P2再完成业务引擎正确性、恢复和生产功能，不能拿UI原型替代业务验收；
2. **第一阶段明确验证单Host的10/20异步并发。** 第二阶段的2,000不是强制承诺，需在自建模拟上游按CPU、网络、磁盘与业务成本实测；
3. **先用单进程充分利用多核，再证明多进程必要。**
4. **本地耐久与集群耐久分开。** 总控只保存权威元数据，明细按不可变分段复制到共享存储；不要将每条结果同步 RPC 到中央数据库，也不要把本地水位当作跨节点恢复承诺；
5. **进度以耐久物理字节覆盖为准、恢复以连续安全水位为准。** 分母是源文件大小，区分本地贡献与集群已接受覆盖；“已完成/已发现”不是大文件完成百分比；
6. **项目保持单仓库、多产物、版本化协议。** 总控批量升级使用签名发布包和可回滚 updater，不用节点直接 `git pull` 作生产更新。


## 15. 两阶段专业监督与放行

只有两个对外派发阶段：**P1：架构与Google功能验证** → 独立验收 → **P2：业务与完整能力** → 独立验收。第11节C0–C11和R1–R7只是P2内部实现/检查清单，已有架构直接复用，不再单独派发16个任务，也不要求第一阶段先完成大文件、SQLite或集群。

| 阶段 | 必须实现 | 放行证据 |
|---|---|---|
| P1：架构与Google功能验证 | WPF、独立单Host、可替换执行器、有界async调度、HTTP/授权代理、状态/取消/日志、自包含Windows包 | 同一执行PID请求Google，1/10/20各一批；10/20档实测peakInFlight分别10/20，严格TLS且所有请求HTTP200，UI与EXE真实运行；独立验收签P1_ACCEPTED |
| P2：业务与完整能力 | 明确授权的真实业务（含要求的既有Apple适配）、大文件/账本恢复、生产GUI/服务、总控/对象存储/租约复制、更新长稳 | C0–C11适用项及R1–R7真实证据，业务黄金样例/强杀/多节点容灾/模拟上游性能/回退及24h长稳通过，独立验收签P2_ACCEPTED |

P1正常验收仅31次Google请求、批次间至少5秒，0自动重试，不持续压测；第三方限流/挑战须停止记录，不能换IP绕过。不得对 Google 做 2000 并发压测。高并发与长稳在P2只使用自建模拟上游。配置并发不等于实测并发，不能以多进程/假计数/人为延时充数。Apple请求不进入P1，Google成功不证明Apple业务正确。

两阶段均NOT_STARTED。Mac未接入服务器不阻塞开发；交付后服务器部分标SERVER_ACCEPTANCE_PENDING，代理/授权/网络缺失记录BLOCKED_ENV/NOT_RUN，不得冒充最终通过；每阶段记录commit、硬件/配置、命令、输入哈希、原始脱敏输出、PID/并发、UI/产物及独立验收结论。本修订仍是任务说明，不是已实现或已访问Google。

## 16. AI任务入口（两阶段，替代旧T00–T15）

- [总入口](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/README.md)
- [P1：架构/WPF/Google 10与20并发](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/PHASE1_ARCHITECTURE_GOOGLE.md)
- [P2：业务适配与完整能力](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/PHASE2_BUSINESS_CLUSTER.md)
- [独立验收AI提示](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/REVIEWER_PROMPT.md)

旧16任务保存在 `/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS_16_TASKS_ARCHIVED`，只作历史记录，不作为当前派发依据。先只把P1交给实现AI，代码与真实证据交另一AI验收；P1_ACCEPTED后再派P2。

## 17. 新C#项目交接日志

用户指定实施目录 `/Users/xxx/Documents/并发c#`，交接前检查为空。现已把方案副本、两阶段任务、启动提示和项目日志放入该目录；旧Python目录 `/Users/xxx/Documents/并发3` 仅为只读参考，不作为C#新工程写入点。

- 用户在Mac开发，成品Windows EXE在用户服务器运行；保留WPF，不采用先前建议的HTML替代。
- 当前无C#工程/EXE/Google实测；下一位AI应从P1创建真实工程、测试、构建/交付，不再重复写方案。
- 日志：[/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/PROJECT_LOG.md](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/PROJECT_LOG.md)；启动提示：[/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/AI_START_PROMPT.txt](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/AI_START_PROMPT.txt)。
- 既有原稿不覆盖，修改差异/原始验证/回滚四角色继续保留在 `/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj`；新目录记录作为补充交接，不替代历史证据。
