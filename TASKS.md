# ID 校验节点第一阶段与总控扩展分步 Task 方案

> 修订日期：2026-11-29（Asia/Shanghai）。Task 0～7 已按顺序实现、测试、
> 独立提交并记录回滚；Task 8 以后仍未开始。
> 优先级：先交付本地上传与执行闭环，再接入节点—总控；架构从第一步预留总控边界。
> 本方案用于明确授权服务与合成数据测试；不包含第三方账号口令批量验证、代理规避或认证协议加速任务。

## 已批准的评审修订

- 大文件新路径固定 `source_order`，不保留全量全局 shuffle；
- 格式版本在各自产物首次生成的 Task 冻结，Task 14 只汇总兼容矩阵；
- Task 11A/11B/11C 独立提交、回滚和验收；
- Task 12 后新增 12A 多节点数据面验收，不被 Vue/updater 阻塞；
- Task 8 的总控从第一版就采用生产 ASGI 服务边界。

## 0. 当前状态

| 项目 | 当前值 |
|---|---|
| 日期 | 2026-11-29（Asia/Shanghai） |
| 本地分支与 HEAD | main / fe59b1b（Task 0～7 最终本地节点） |
| 原文生产基线 | v2026.11.29.6 / 8a65f2d6b6319a3db5801bd1b0711d10817afdea；目标 Linux 已只读复核 |
| 本地已有能力 | 40GB 分片上传、单一准备/稀疏索引、有界范围执行、耐久结果、停止恢复和有界导出 |
| 本次已确认运行事实 | 目标 Linux 物理 10GiB 完整上传/解析/执行通过；12 进程、总线程 2000、原生 HTML 负载 p95 2ms |
| 容量语义 | `total_concurrency` 是节点总线程预算；旧 `threads` 每进程语义只留在兼容入口 |
| 实现进度 | Task 0～7 ACCEPTED；Task 8 以后 NOT_STARTED |
| 下一步 | 停在第一阶段边界；是否部署生产或启动 Task 8 均需用户单独批准 |
| 本轮修订源 | /Users/xxx/Documents/并发3/NODE_UPGRADE_PLAN.md |
| 本轮完善副本 | /Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/supplemental-node-task-plan-q9mhz69b/MODIFIED_FILE.md |

保留原 8 个 Task 的历史映射，扩展为 Task 0～16 共 17 个验收单元。Task 0～7 是当前优先的本地版本；Task 8～12 才接真实总控。未通过 Task 7 不发布大文件新执行链。Task 11A/11B 通过后仅解锁 11C 的授权合成单片执行；11C 通过且 Task 11 ACCEPTED 后才允许一般 managed 准入。

---

## 1. 最终目标与首要架构选择

先完成当前本地节点“上传完成→验证/准备→执行→结果→停止/恢复”的闭环。保留 Python 多进程+同步线程和原生节点页面；本地与未来 NodeAgent 共用 TaskRunner。10GB 是本地合成文件验收目标；2000 是授权测试环境的节点总容量目标，不是已验证吞吐，不等于每秒请求数。

用户填写 12 个进程时，推荐“一个准备者建立索引和统计，12 个子进程各读各的范围”，不是“父进程把 10GB 全读入内存再逐条投递”。

```text
现有上传/续传 → 校验/解压 → 单一 PreparationService
                              ├─ source identity / parser version
                              ├─ 统计、有效记录总数、摘要、稀疏字节索引
                              └─ 原子发布 SOURCE_READY
                                           ↓
本地页面 ─────────┐                 ProcessSupervisor
未来 NodeAgent ───┴─ TaskRunner → 只分配范围与预算，不传整文件列表
                                    ├─ 子进程 1 → 范围读取 → 本进程有界队列 → 同步线程
                                    ├─ 子进程 2 → 范围读取 → 本进程有界队列 → 同步线程
                                    └─ 子进程 N → 范围读取 → 本进程有界队列 → 同步线程
                                           ↓
                                  ResultSink / 耐久账本
```

PREPARATION_SINGLE_OWNER：同一不可变 source generation 的准备性全文遍历只有一个所有者，页面分析与父进程计数复用其结果。NO_PER_ROW_IPC：父进程不逐记录跨进程分发、不保存全量输入。

“一次准备扫描”不等于生命周期只读一次：原始上传完整性校验、ZIP 解压/标准化、准备扫描和执行范围读取分别计量。执行阶段子进程仍会读取自己负责的数据，禁止的是 N 个子进程分别完整扫描/展开源文件。准备者可在受控后台执行单元运行，不要求把 HTTP 主进程变成长期阻塞的扫描器。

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

本地最小耐久恢复及有界分页/导出前移到 Task 6；Task 12 再做总控派生结果后端。不能一边承诺本地 10GB 全链路可用，一边保留全量源字典导出。

---

### 3.4 本次只读核对发现的兼容边界

- 当前 load_accounts() 先全量固定种子 shuffle，再按 offset/limit 选取；改为源顺序不仅改变执行顺序，还改变有限任务选中的记录集合。Task 1 保持旧行为；Task 0/2 明确新 order_policy 的获准变化。
- 当前 run_mp.py:build_jobs() 和 Web start_job() 的 threads 是每进程值。新 total_concurrency 必须是显式字段，不能复用同名字段后静默改变解释。
- 页面分析缓存只在当前进程内；新准备元数据必须持久化并绑定不可变源代际。页面统计种类也要设字节/基数预算，不能把无限 Counter 当成有界分析。
- 本次只读取业务相关代码与计划，没有读取 secrets.json、账号数据文件或进行真实协议请求。

---

## 4. 第一阶段核心数据结构

### 4.1 TaskSpec 与准备结果分离

TaskSpec 保存 schema_version、run_id、source_id/source_generation、解析/标准化/排序策略版本、row range、资源预算、结果输出与密钥引用。运行状态另存，不写入明文密钥。

SourceMetadata 保存 source_sha256、source_size、有效总数、解析错误数、有限统计、index_generation、索引版本、准备状态及进度。上传未完成、校验失败或索引未发布时不能启动执行。源变化产生新 generation，不能沿用旧检查点。

### 4.2 准备扫描与索引

准备时合并可共享的解析、计数、摘要、稀疏字节偏移与有界页面统计；重复请求订阅同一准备任务。索引写临时文件、同步并原子发布，元数据引用已发布产物。失败或重启识别未完成产物，不把半索引当 READY。

偏移为二进制字节偏移。每隔固定有效记录数建检查点只是定位策略；坏行和超长行可能使物理读取很大，须限定记录大小并约束定位字节开销，或标准化为合法记录源。size/mtime/头哈希只作辅助，不代替全文身份。

### 4.3 范围读取与容量

AccountSource.iter_range(start,count) 提供稳定 row_id 与记录；Task 1 的旧适配器仍保持旧行为，Task 2 起才按获准的新源契约执行。ProcessSupervisor 只传索引身份、合法范围和预算。

配置明确区分旧 per_process_threads 与新 total_concurrency。线程总和不超配置/资源上限，每进程不超本进程记录数；零记录不启动 worker，负参数拒绝，不可整除容量不能每进程统一向上取整。所有范围并集等于目标记录集合，交集为空。

### 4.4 全链路预算与恢复

ready、delayed、inflight、未持久化结果共同受记录/字节预算控制；本地账本、待确认窗口、磁盘 outbox、日志和缓存有独立上限及收尾余量。达到水位停止当前新工作准入，不只是停止领取下一任务。

恢复依据是耐久终态覆盖，不是读取游标或最大完成行号。使用连续提交低水位加空洞集合，或允许重放未完成范围并幂等生效。生产者异常、STOP 和结果写入失败不能伪报 COMPLETED。

---

## 5. 节点状态机

本地同样使用：UPLOADING → VERIFYING/EXTRACTING → PREPARING → SOURCE_READY → RUNNING → DRAINING → LOCAL_COMMITTED；失败、取消、停止分别记录。上述是阶段示意，不要求状态名与上传模块现有字段立即重命名；Task 3 给出兼容映射。

Task 9 起 managed 增加 FETCHING、READY 与控制命令身份，运行中持续批量交付结果。执行结束、耐久结果收齐、派生视图追平是三个不同状态，界面分别呈现。

权威分片状态由总控事务维护；节点阶段仅是报告。默认按可执行分片逐个 READY 后调度，不强制所有节点 READY 的全局屏障。确需同步启动的测试另设截止时间与失败策略，防慢节点永久阻塞。

---

## 6. 总控通信约定（Task 9 起，受控执行遵循 11A/11B/11C 准入门槛）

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

## 7. 文件服务器与分片（Task 10）

第一版总控使用 LocalStorageBackend，保留原始上传、不可变标准化源、索引、manifest 与结果事实源；API 不把大文件展开在内存。S3/COS/MinIO 放独立后续需求，不能让对象存储阻塞首版闭环。

manifest 至少绑定 run_id、source_sha256、source_generation、parser/normalization_version、total_rows。每片包含 shard_id、row_start、row_count、source_object_id、byte_start、byte_end_exclusive、compression、payload_size、payload_sha256；物理压缩片另明确解压内容摘要/行数。

所有区间对齐完整记录；明确定义 HTTP Range 与半开字节区间转换。不假设普通整体压缩流能从任意源行范围直接解码。

按字节上限、记录数上限先到先切。256MB 只是软目标，不是下限；64 或 200 是估算，不是固定架构约束。后续只调整尚未开始范围，禁止修改已执行分片身份。节点只缓存获授权的片，待执行/待交付依赖不能被 LRU 提前清除。

---

## 8. 结果交付与事实源（Task 11）

批次包含 schema_version、run_id、shard_id、node_id、lease_epoch、batch_uuid、payload_sha256 与结果；默认不回传敏感原始字段，诊断也须脱敏。run_id 永久绑定输入与执行语义；需要重新评估时创建新 run 或明确结果修订规则。

节点：正文耐久保存后，以 SQLite 事务登记 outbox/恢复信息；重启核对孤儿文件与缺失正文。批次 ID 与正文跨重启不变。SQLite WAL 的同步级别按断电承诺选择，不能把 WAL 本身当耐久保证。

总控：先校验认证与范围。已有同 ID 同摘要返回原凭据，不同摘要冲突；新正文耐久保存后，在 PG 事务内序列化租约校验与接收凭据登记，耐久提交后才 DURABLE_ACK。正文已保存而事务未提交只是待对账产物；成功凭据不能指向未落稳正文。

lease_epoch 每次授权换代单调增加。过期后首次提交的旧批次拒绝或隔离；换代前已耐久接收的批次继续有效，后台不能因当前租约变化而丢弃。已确认同内容重传不重新经过当前租约准入。

事实源为不可变批次正文与接收凭据，results.bin/details/summary 是 Task 12 才实现的可重建视图。每行终态与统计幂等生效，不承诺外部执行只发生一次；有副作用的执行须单独约定幂等边界。

分片完成必须证明合法终态集合完整覆盖预期范围，不能只比较数量、最大行号或采信节点 COMPLETE。源、结果与副本的保留/回收遵循恢复承诺；单机落盘不等于整机/磁盘丢失也零丢失。

---

## 9. 分阶段 Task 与原任务映射

所有 Task 状态均为未开始。每个 Task 只交付本节定义的结果；本次文档修订不等于完成实现。

| 阶段 | Task | 准出条件 |
|---|---|---|
| A 当前本地优先 | 0～7 | 上传、单一准备、范围执行、本地结果及恢复完整通过 |
| B 节点与最小总控 | 8～12 | 权威元数据、控制适配、分片与耐久交付闭环 |
| B2 数据面验收 | 12A | 40GB/亿级多节点核心数据面先验收 |
| C 产品与发布 | 13～15 | Vue 操作闭环、兼容制品与可恢复滚动发布 |
| D 联合验收 | 16 | 包含发布更新在内的最终故障/回滚证据完整 |

原 Task 映射：旧 1→新 1；旧 2→新 2、3；旧 3→新 4；旧 4→新 5；旧 5→新 6、7；旧 6→新 9；旧 7→新 10；旧 8→新 6、8、11、12。旧 16～18 节的附加目标纳入新 13～16，不再出现正文有目标却无执行 Task。

### Task 0：基线与验收契约冻结

前置：无。
目标：确认本地上传、参数语义和合成测试边界，不改变线上行为。

改动：记录本地 HEAD、生产自述版本、工作区和依赖；为目标 Linux 生成可复现依赖锁；冻结解析、offset/limit、旧 threads 每进程语义与新总容量语义；大文件新路径固定 `order_policy=source_order`，只允许打乱尚未领取的分片顺序，不对亿级行做全局 shuffle；制定预算与测试真值。旧小文件 `legacy_seeded_shuffle` 仅用于兼容对照。修复已确认日志句柄问题应独立提交，不混入接口重构。

验收：SYNTHETIC_ONLY_GATE：测试输入只含合成记录，执行器连接自建测试桩；记录允许的目标与授权引用。回归现有上传/续传/ZIP 安全测试。输出 MEMORY_BUDGET_BYTES、OUTBOX_BUDGET_BYTES、STOP_DEADLINE_SECONDS、UI_P95_LIMIT_MS 和 RATE_LIMIT 等有类型有单位的必填测试配置，未填不进入容量验收。原文 166 tests 是历史记录，重新运行须单独保存实际 stdout/stderr。

回滚：无业务改动；恢复环境锁定前的配置副本，不删用户数据。

不做：不运行真实第三方账号口令校验，不连接文档中的线上地址，不宣称 2000 容量已验证。

验收记录（2026-11-29）：
- 新增目标 Linux CPython 3.13/manylinux x86_64 依赖锁，解析成功；
- 新增离线合成文件、确定性执行器和强制 loopback 预算契约；
- Task 0 专项 6 项通过；全量 `unittest` 172 项通过；`py_compile` 与 `git diff --check` 通过；
- 发现但未混入本 Task 修复：现有测试仍报告少量未关闭 `run.log` 的 ResourceWarning；已排入后续本地耐久结果任务；
- 未修改生产执行行为、未部署、未进行真实网络业务请求。

### Task 1：共用执行接口与旧行为适配

前置：Task 0。
目标：本地入口通过 TaskSpec、TaskRunner、AccountSource、ResultSink，未来 NodeAgent 可复用。

改动：建立薄适配层，先包住旧执行链；TaskSpec 版本化并分离不可变任务定义、运行状态和本机密钥引用。此时保留旧装载和旧参数行为，不提前启用大文件执行。

验收：合成小文件在旧入口与适配入口的结果和所选记录集合一致；CLI/Web 兼容转换有测试；接口可注入不联网的执行器；旧配置不被静默重新解释。

回滚：通过功能开关退回旧入口，旧配置与结果保持可读。

不做：不同时修改认证协议、设备/IP 池、前端框架或全量搬迁目录。

验收记录（2026-11-29）：
- 新增版本化且不含明文密钥的 `TaskSpec`、`TaskRunner`、`AccountSource`、`ResultSink`；
- Web启动进程规划和 `run_mp.build_jobs` 已经过 `TaskRunner`，现有每进程线程、offset/limit和旧shuffle语义保持；
- 新增6项接口契约测试；全量 `unittest` 178项通过，关键16进程/小批量兼容测试通过，`py_compile` 与 `git diff --check` 通过；
- `simple.py` 仍使用旧全量装载，本Task未宣称大文件执行已优化；未部署、未进行真实网络业务请求。

### Task 2：单一准备者与不可变源索引

前置：Task 1。
目标：新增独立 PreparationService：一个源代际只允许一个准备者进行准备性全文遍历。

改动：PREPARATION_SINGLE_OWNER：同源并发上传完成/分析/开始请求合并为同一准备任务；一次准备遍历合并解析、计数、有限统计、全文摘要和 .fidx；进度持久化、临时产物原子发布、失败不 READY。固定 row_id、解析/标准化版本、`index_format_version`、最大记录字节。

验收：重复请求只产生一个准备任务；源中部等长修改拒用旧索引；BOM/CRLF/坏编码/空字段/重复记录/超长行/末尾无换行有真值。旧 loader 先全量洗牌再 offset/limit，新源顺序模式改变所选集合，必须使用 Task 0 已冻结的 `source_order`；新路径不承诺与旧全局 shuffle 选中集合等价，也不得回退全量列表冒充通过。

回滚：切回旧准备入口；保留原文件，新索引按 generation 隔离，不覆盖旧索引。

不做：不把整文件读成列表；不承诺整个上传至执行生命周期仅读一次；不把准备结果展开为逐条跨进程消息。

验收记录（2026-11-29）：
- 新增版本化 `.fidx`、源代际身份、全文 SHA-256、稀疏字节检查点、原子发布、跨进程单准备者锁和持久化进度；
- `IndexedLocalFileSource` 按 `source_order` 稳定返回 `row_id`，不装载整个账号列表，元数据不保存账号或密码样本；
- 8 项 Task 2 真值/并发/失效/范围读取测试通过；全量 `unittest` 186 项通过，`py_compile` 与 `git diff --check` 通过；
- 38,000,000 字节/1,000,000 条合成数据实测：准备 3.46s，峰值 RSS 30,785,536 字节，重复准备 `scan_count=1`，索引 2,509 字节，任意范围读取正确；
- 新路径尚未接入上传/页面/启动，未部署、未发起真实网络业务请求。

### Task 3：上传分析计数统一复用准备结果

前置：Task 2。
目标：把现有大文件上传与统一准备管线接通，消除页面、父进程各自的重复分析。

改动：现有 40GB/64MB 续传上传链保持；上传、校验/解压、准备、SOURCE_READY 分状态呈现。analyse_accounts()、count_accounts() 及任务预览/开始读取同一份已发布 source metadata；准备在后台受控执行，不占用长时间页面请求。历史文件首次触发准备，已有合法索引直接复用。

验收：上传中不能执行半文件；续传/重启后最终只发布一个源代际；点击分析/开始不会重新遍历相同源；准备失败、取消和重启均可见；样本和统计有上限且无敏感内容泄露。记录各阶段读取字节，上传完整性校验、解压和执行读取分别计量。

回滚：关闭统一准备接入开关，恢复旧元数据读取；旧上传会话与原文件不删除。

不做：不重写已实现的分片上传，不在 HTTP 请求里装载或分发 10GB 内容。

验收记录（2026-11-29）：
- 现有 40GB/64MB 断点续传和 TXT/ZIP 发布链未重写，上传后台以 `preparing` 阶段建立唯一索引；
- 页面分析、历史文件选择、开始任务和 `run_mp` 父进程计数共用已发布元数据，新增 `--source-index` 避免父进程二次全文计数；
- 大于 8MB 的首次历史文件准备非阻塞返回进度，小文件保持首次点击立即启动的旧体验；重启轮询会恢复后台处理；
- 上传元数据持久化 upload/verification/extraction/preparation 阶段读取字节，页面元数据不返回账号或密码样本；
- 6 项 Task 3 专项测试、129 项兼容子集及全量 `unittest` 192 项通过，`py_compile` 与 `git diff --check` 通过；
- `loop_1G.txt` 只读离线预验收：1,073,741,796 字节、26,441,179 条，分块扫描从 88.52s 优化到 30.34s；复用 READY 索引 0.06s 且 `scan_count=0`；8 进程×100 线程有界离线消费 25.086s，1,054,025 条/秒，0 网络请求，范围无交叉无遗漏，子进程峰值 RSS 合计 376,471,552 字节；
- 未启用 Task 5 的范围执行，`simple.py` 仍是旧全量装载；未部署、未发起真实网络业务请求。

### Task 4：全链路有界调度

前置：Task 3。
目标：就绪、重试、在途和未持久化结果共同服从资源预算。

改动：替换 DelayedRetryQueue(rows) 的全量初始输入；定义总记录/字节预算，重试迁移不释放新输入额度；结果缓冲、待确认窗口和磁盘水位均有上限。对已有工作预留收尾空间，背压不能导致死锁。

验收：全部长退避、producer 异常、结果写入阻塞、队列满和超长行测试下不无限增长；worker 不因瞬时空队列提前退出；完成判定来自一致的调度状态；STOP 能解除受控等待，阻塞 I/O 有截止时间。

状态：ACCEPTED。`DelayedRetryQueue` 现由单一 producer 流式供给，ready/admitted/bytes/inflight/delayed 和未持久化结果均有硬上限；重试保留原 admission ticket，结果仅在 JSONL flush 后按精确 ticket/字节释放。producer/超长记录/STOP/全长退避/结果背压均有回归。1GB `loop_1G.txt` 离线 8 进程×100 线程验收完整持久化 26,441,179 条、身份和与平方和一致、零网络请求，观测峰值 ready=2,048、admitted=2,916（上限 4,096）、result=512（上限 512），48.050 秒、约 550,280 条/秒、最大子进程 RSS 60,407,808 字节。该数字仅验证数据管线，不代表网络业务吞吐。

回滚：仅在小合成文件和旧配置下切回旧队列；大文件任务停在已保存状态，不自动切回无界路径。

不做：不靠“retry 很少”假设，不以强制丢结果释放内存。

### Task 5：多进程范围读取与容量语义

前置：Task 4。
目标：用户配置 12 个进程时，不再让 12 个进程分别完整扫描并展开源文件。

改动：ProcessSupervisor 只发送 source_id/index_generation、row_start/row_count、资源预算与密钥引用；子进程定位后只读取自己的范围，内部线程消费本进程有界队列。NO_PER_ROW_IPC：不使用父进程全量列表或逐记录 Manager/IPC 热路径。旧 threads 是每进程值，新配置显式引入 total_concurrency；兼容入口明确转换，页面显示实际总容量。

验收：0/1/2/12/16 进程及少记录、不可整除、非零 offset、limit=0/越界、负值拒绝均覆盖；合法范围并集精确匹配预期且互斥；总线程数不超资源/配置上限。记录逐进程读取字节，允许有限定位开销，不允许每个进程完整扫描。2000 是授权测试的总容量上限，不是每进程 2000，也不是 RPS。

状态：ACCEPTED。Web 现在显式传 `total_concurrency`，`TaskRunner` 对 0/1/2/12/16 进程、小批量、不可整除、offset/limit 和负值执行精确规划；旧 `--threads` 每进程语义只留在未传新字段的兼容入口。`run_mp` 仅下发 source index、row_start/row_count 与本进程线程预算，`simple.py` 通过 `open_account_rows()`/`IndexedLocalFileSource` 直接读取自己的互斥范围。1GB `loop_1G.txt` 离线 8进程×100线程完整持久化 26,441,179 条，身份和与平方和一致、零网络请求；八进程合计读取 1,081,326,791 字节，相对 1,073,741,796 字节源文件仅 1.0071×，而不是旧路径理论 8×；墙钟 53.442 秒、约 494,762 条/秒、最大子进程 RSS 56,999,936 字节。该测试只验数据管线。

回滚：停止新任务并保留源/结果；小文件可退回已验收适配入口；不把新总容量字段当旧每进程字段回滚使用。

不做：不跨进程共享线程任务、设备/IP 池；不提供第三方认证服务扩容或规避限流参数。

### Task 6：本地耐久结果停止恢复与有界导出

前置：Task 5。
目标：在 10GB 验收前，交付真正可停、可恢复的本地版本。

改动：结果进入耐久账本后才能推进恢复低水位；从首次落盘即定义 `checkpoint_version` 与 `local_result_version`；区分 read_cursor 与 committed_prefix，处理乱序空洞，允许未完成范围重放并幂等计数。本地 JSONL 尾部损坏可识别/修复。分页与导出走有界路径，移除大文件导出构造完整源字典的路径；若暂不支持则明确禁用且不能声称全链路验收完成。

验收：在读取、重试、结果写入/同步、检查点提交之间强杀；恢复后终态 row_id 集合与真值相等，重复执行不重复计数；STOP 在冻结期限内收尾；分页/导出不随源文件构造全量字典；修复日志句柄生命周期有回归。

状态：ACCEPTED。新增 `LocalResultLedger`（SQLite WAL/FULL，`local_result_version=1`、`checkpoint_version=1`）：结果正文先提交事实账本，再刷新兼容 JSONL，最后才释放调度 admission；重启按 row_id 流式跳过已提交记录，JSONL 尾部损坏可从账本有界重建。乱序结果维护 `committed_prefix` 与 out-of-order 数量，源代际/范围不匹配拒绝恢复。分页直接 SQL LIMIT/OFFSET；新任务导出逐行写临时文件并分块发送，不构造完整 rows/set/source 字典；缺少账本的旧任务超过 64MB 明确禁用无界导出。进程 SIGTERM 后从 5,000/10,000 条恢复到精确 10,000 条且无重复。100 万结果基准：6.457 秒提交（154,860 条/秒），首/中/末三页合计 0.226 秒，流式导出 100,000 条超时结果 0.187 秒，峰值 RSS 35,454,976 字节；这些是本地账本基准，不代表业务请求速度。

回滚：旧格式保持可读，新账本/检查点按版本隔离；不恢复旧数据快照丢弃窗口内新结果。

不做：不把最大完成行号或 producer 已读位置当安全检查点，不承诺外部副作用严格只发生一次。

### Task 7：10GB 本地上传执行联合验收

前置：Task 6。
目标：完成当前最急需的本地节点版本，单独形成可批准的发布门槛。

改动：在目标 Linux 环境用实际写入并完整解析的 10GB 合成文件，自建桩覆盖上传/续传、准备、12 进程范围读取、总容量限制、结果、分页/导出、停止与恢复。保留原生页面并显示准备和执行各阶段进度。

验收：真实多记录文件而非仅稀疏占位文件；进程组峰值内存/队列/outbox 不超冻结预算；精确集合覆盖；已确认本地结果可恢复；UI p95 与 STOP 达标。Task 0 没有冻结小文件吞吐的数值与命令，因此“90%”仅保留为建议项，不把它伪装成硬门槛通过。资源不足时降载/拒绝，不为了数字强开线程。2000 容量只在独立测试桩逐级验证，不对第三方服务压测。

状态：ACCEPTED（2026-11-29，目标 Linux）。在 32 核、94GiB 内存、XFS
`/home` 的隔离目录中物理写入并完整解析 10GiB（10,737,418,240 字节、
2,621,440 条）合成文件；160 个 64MiB 上传分片包含已提交分片重放，单一准备
扫描 `scan_count=1` 且复用不重扫。12 个互斥范围、节点总线程 2,000 完整执行
2,621,440 条，精确集合覆盖、停止后恢复、SQLite 分页与 10GiB 有界导出全部
通过；读取放大 1.0167×，进程组峰值 RSS 925,188,096 字节（预算 1GiB），
STOP 1.647 秒（预算 10 秒），墙钟 444.619 秒。冻结的 ready 8,192、
admitted 16,384 / 64MiB、result 8,192 和 outbox 2GiB 均未超限。

按用户要求另以同一 10GiB 源只执行 10,000 条并加入 250ms 合成延迟：两阶段
均启动全部 2,000 工作线程，恢复阶段同时存活峰值 2,000，外部进程采样线程
峰值 2,038、CPU 峰值 666%、RSS 632,250,368 字节；STOP 0.695 秒。
负载期间原生 HTML 与 `/api/live` 共采样 2,563 次，实时接口 p95 2ms / 最大
3ms，整页 p95 2ms / 最大 8ms，没有观察到页面卡死。所有请求仅到
127.0.0.1 测试桩，不调用第三方账号服务。正式报告：
`/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/task-07-linux-10g-accepted-20261129-145600/`；
全量报告 SHA-256 `5f1848ee55d27f0829451a55a2a5825584bffc4dd94df8f2e3790d354c43089c`，
线程可观测报告 SHA-256 `9d3a8b0b26a3f97a35e53d968fff0f562d11a1b277e6a7eb664485cc02890a70`。
生产目录、账号数据和 8600 服务未修改或重启。

回滚：先排空并保存账本，再回滚完整节点制品与兼容配置；回滚前后均保留原文件、会话和结果。

不做：本 Task 通过前不启用真实 managed 任务，不以 macOS 测试替代 Linux 容量验收。

### Task 8：最小总控事务元数据与租约

前置：Task 7。
目标：本地门槛通过后，再建立真实总控的权威状态，不先铺 Vue。

改动：最小生产 Controller API + PostgreSQL：运行、节点、分片、租约、批次凭据、授权及审计；从首次建库即定义 `db_schema_version` 与 `control_api_version`；定义 run_id/source identity、单调 lease_epoch、领取/续租/撤销/重派事务；存储文件归属与写者边界明确。API 使用生产 ASGI 服务边界，包含认证、请求体/连接/超时限制、数据库连接池、TLS 反向代理与审计，禁止把标准库 ThreadingHTTPServer 用作公网总控。

验收：并发领取只形成一个有效授权；续租与重派互斥；认证身份绑定 node/run/shard；数据库重启恢复状态；只有持久状态能驱动调度。此时真实 managed RUNNING 仍关闭。

回滚：停用调度入口并排空事务，使用向前兼容迁移；不恢复旧库快照覆盖新提交。

不做：不以 Redis 或 API 内存作事实源，不把多实例 API 等同存储 HA。

### Task 9：NodeAgent 与双模式控制适配

前置：Task 8。
目标：local/managed 调用同一个 TaskRunner，建立可恢复控制面。

改动：节点身份、能力/格式版本、出站心跳、命令幂等和状态回报；模拟 PREPARE/READY/START/STOP；运行中禁止模式切换，命令绑定 run 与 generation。

验收：重复/乱序 START/STOP 不产生第二个运行；本地模式兼容；断线不损坏本地账本；未知必填能力拒绝；模拟通过只算控制契约通过。11A/11B 通过后仅允许 11C 的授权合成单片验收；11C 通过且 Task 11 ACCEPTED 后才开放一般 managed 准入。

回滚：空闲时退回 local，保留未确认状态；密钥可撤销且不落日志。

不做：不在此处复制第二套执行核心，不把心跳正常当成结果已交付。

### Task 10：总控本地存储分片与节点准备

前置：Task 9。
目标：先用 LocalStorageBackend 打通一个小合成分片的下载、校验与 READY。

改动：上传到存储流而非 API 全量缓冲；不可变源/manifest 发布；明确行/字节范围、对象位置、载荷与解压后校验、解析版本。节点 .partial 下载恢复、磁盘配额、受保护缓存。S3 单列后续，不在首版同时引入。

验收：损坏/错误源代际/磁盘不足不能 READY；只下载所分配范围；下载重启可恢复；缓存不能清除待执行或未完成交付依赖。按字节/记录硬上限切片，不强制 64 片或 256MB 下限。

回滚：撤销新分配，保留已确认源、manifest 和不可回收缓存；回到已验收本地任务。

不做：不让每个节点下载完整 40GB，不假定整体压缩流支持任意行 Range 解压。

### Task 11：耐久 outbox 接收确认与故障闭环

前置：Task 10。
目标：真实 managed 执行的准入条件：结果可可靠交付、重放且不重复生效。

改动：分三子 Task 独立提交、回滚并分别记录状态：11A 节点正文先耐久保存再登记 SQLite outbox，并定义 `outbox_schema_version`；11B 总控正文耐久保存后在 PG 事务内校验租约、登记接收凭据并提交，之后 DURABLE_ACK，同时定义 `batch_schema_version`；11C 单分片执行、ACK 丢失、断线、重派闭环。

验收：同 batch ID 同 hash 返回原确认，不同 hash 冲突；旧租约已确认批次继续有效，过期后首次提交的新批次拒绝；在各持久化边界强杀。outbox 水位停止当前新工作准入并保留收尾空间。声明进程/系统崩溃承诺，不擅称整机/磁盘丢失零丢失。11A/11B 未通过不得真实 RUNNING。

回滚：先停止领取与排空，保持正文/凭据可读，兼容版本重放；禁止删除未确认 outbox。

不做：不以 HTTP 200、仅 SQLite WAL 或内存去重表代替耐久确认。

### Task 12：派生结果查询统计与导出

前置：Task 11。
目标：可靠接收之后，再建设大规模结果可见性。

改动：不可变批次正文及接收凭据作为事实源；results.bin/details/summary 可重建；从首次生成即定义 `result_format_version`，并定义格式头、字段宽度、业务码编码、提交序列、写者及 generation。分页/分类统计/导出来自同一可见版本。

验收：清空派生视图可重建且真值一致；终态合法集合精确覆盖才算收齐；分别显示执行结束、耐久收齐、视图追平；导出有界且明示原始或标准化表示；回收前保留足够恢复依据。

回滚：回到上一可读视图 generation 或重建，不回滚权威已确认结果。

不做：不把定长槽位假设成断电原子，不把 24～48 字节估算当已验证布局，不仅凭亿级行数排除数据库。

### Task 12A：40GB/亿级多节点数据面验收

前置：Task 12。
目标：在 Vue 与 updater 之前验证核心数据面，避免产品层掩盖分片、租约和结果闭环问题。

改动：使用授权合成数据与自建测试桩，依次验证单节点、多个节点、动态领取、节点断线、租约重派、ACK 丢失、重复批次、总控重启、视图重建和有界导出。40GB 与亿级记录是两个独立维度，分别留下证据。

验收：合法终态集合精确等于真值；旧 epoch 首次提交不进入权威结果；已 ACK 批次在声明故障范围内可恢复；控制面在背压与重建期间持续响应；资源不足会降载或拒绝。11A/11B/11C 必须分别 ACCEPTED。

回滚：停止新租约，保留源、事实批次、接收凭据和未确认 outbox；回到 Task 12 已验收版本继续重放。

不做：不要求 Vue 或自动更新系统完成，不连接未授权第三方服务。

### Task 13：Vue 总控与权限操作闭环

前置：Task 12。
目标：在可靠 API 上提供文件、任务、节点、结果与审计界面。

改动：Vue 3 + TypeScript；界面状态从 API 恢复；任务提交和控制命令幂等；权限、错误、准备/执行/交付进度清晰；节点仍保留原生本地页面。

验收：刷新恢复状态、重复点击不重复建任务；跨租户/未授权节点拒绝；界面与真实 API 状态一致；没有能力实现的按钮不伪装可用。

回滚：前端回滚不改变任务状态；兼容 API 仍能查询和停止。

不做：不让 Vue 状态成为事实源，不把 UI 交付代替故障恢复验收。

### Task 14：兼容契约与双制品构建

前置：Task 13。
目标：形成可回滚且可复现的总控/节点制品。

改动：汇总并验证 Task 2/6/8/11/12 已经冻结的 API、outbox、checkpoint、index、result、DB 格式版本与兼容矩阵，再构建独立 controller/node 包；目标 Linux/Python ABI/原生依赖锁定；可信根、签名、manifest 版本/有效期和防重放。

验收：干净机器离线安装成功；新总控+旧节点、总控回滚+新节点、新版写状态后旧节点回滚均可重放；坏签名/错误平台/过期清单/恶意解包拒绝。venv 不默认可搬运；不可逆 contract 等回滚窗口结束且旧 outbox 消化后。

回滚：恢复上一完整制品与兼容配置，保留数据目录；授权回滚与恶意降级分开。

不做：不生产 git pull && restart，不把总控前端依赖装到节点。

### Task 15：独立 updater 与滚动发布

前置：Task 14。
目标：分两个验收点完成单节点更新恢复，再接集群发布管理。

改动：15A 持久更新事务、互斥、排空截止、last-known-good、原子路径切换和故障恢复；15B 金丝雀与滚动批次、最小保留容量、最大并行数、阈值与取整。新版本业务进程固定真实 release 路径，防新旧代码混用。

验收：各阶段杀死 updater 可恢复；新版本真实小合成分片及 outbox 重放通过才健康；金丝雀失败阻断后续；控制器重启续接同一发布；运行中不直接安装。不能只观察 5～10 分钟，需覆盖规定样本与恢复状态。

回滚：按持久记录切回 last-known-good 并复验任务/交付；禁止以恢复旧数据快照完成代码回滚。

不做：不删任务分片、检查点、outbox、日志；不同时排空全部节点。

### Task 16：40GB 与多节点最终联合验收

前置：Task 12A、Task 15。
目标：在数据面已独立通过后，最后验证总控—节点、结果、界面和发布在同一授权测试环境闭环。

改动：40GB/亿级为独立数据维度，用实际合成数据与测试桩，不固定文件大小与记录数等价；先单节点与无故障，再多节点，最后组合重派/断网/背压/重启/更新回滚。集群万级仅是独立测试目标，不是 5×配置值即通过。

验收：合法终态集合、分类和导出等于真值；重复上报不重复生效；已 ACK 数据在承诺故障范围内可恢复；内存/磁盘有界；RPO/RTO 演练通过；资源不足场景正确拒绝或降载。每项保存命令、输入、stdout/stderr、退出状态、预算和环境。

回滚：先停新任务，按已演练步骤回滚制品；保留事实源、源文件和待确认批次，恢复后继续而不是清空重跑。

不做：不对未授权第三方系统压测，不把计划或 mock 成功当成生产能力，不把对象存储/ClickHouse/Redis变成第一版前置。

---

## 10. Task 执行规则

先确认基线与本 Task 契约，再做最小实现、离线单元/集成测试、同输入对照、补丁重放和回滚；授权合成测试通过后记录证据，单独提交，再由用户确认进入下一 Task。阅读计划本身不是执行或部署授权。

每个 Task 记录：状态、前置通过证据、changed symbol/field、commit/artifact SHA、输入真值、完整命令、stdout/stderr、退出状态、预算、环境、基线/修改/回滚结果、是否部署及下一条可执行动作。不得把过去 166 tests 或文档校验当作新实现测试。

状态统一：NOT_STARTED / IN_PROGRESS / ACCEPTED / BLOCKED；阻断须写具体原因，不能用“已设计”冒充 ACCEPTED。任务状态、数据准备状态和分片租约状态分别记录。

保留既有生产四角色及历史证据；文档修订和后续任务作为补充事务归档，不覆盖旧源码制品或反向补丁。不要在一个 Task 同时修改协议、设备/IP 池、数据源和节点通信。

---

## 11. 第一阶段资源与性能验收

所有数值是测试门槛，不是本次已观测结果。Task 0 冻结必填测试预算和授权目标；未冻结不得以机器配置或线程数推断通过。

1. 内存：分别记录准备扫描和执行阶段进程组/cgroup 峰值、源缓冲、ready/delayed/inflight、结果缓冲与统计基数；比较不同输入规模，均不超预算。不要只测成功路径或单进程 RSS。
2. I/O：记录每阶段、每进程实际读取字节。准备元数据只创建一次；子进程累计执行读取约为目标范围加受限定位开销，不是进程数倍全文读取。上传校验、解压与准备不得混为同一计量口径。
3. 容量：页面明确旧每进程线程参数与新总容量；2000 为总容量上限。线程数、连接数、许可速率、CPU 工作和磁盘积压分别测量，不提供针对第三方认证的内核/代理调优。
4. 磁盘：输入、标准化副本、索引、结果、日志、缓存、outbox、临时合并、导出与安全余量都计入；不用固定“50GB足够”代替实际预算。
5. 正确性：接收时拒绝非法/越界记录；最终终态键集合严格等于合法目标范围或获准选择集合。相同条数、min/max 正确也不能代替集合相等。
6. 停止/恢复：覆盖准备中、队列满、长退避、结果写阻塞和总控断连；按 STOP 截止收尾，重启恢复不越过未提交空洞。
7. 端到端：主验收必须实际写入并解析多记录文件；稀疏文件或逻辑模拟仅作补充，不代替 10GB 物理 I/O 与结果写入验收。上传、页面、分页、导出也属于本地闭环。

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
方式执行 10GB/40GB 账号任务。Task 1～7 正是为了解决这个差距；现有上传能力先回归并接入统一准备，不重复建设。

---

## 13. 明确禁止事项

以下全量装载和重复扫描禁令适用于 Task 2 起的新执行路径。Task 1 仅为合成小文件的旧行为兼容对照保留旧实现；不得据此运行大文件，或在新路径失败时回退到旧全量列表。Task 7 通过前不发布大文件新执行链。

- 禁止将整个账号文件读入 Python 列表；
- 禁止每个进程从头扫描完整文件；
- 禁止本地模式和节点模式复制两份执行代码；
- 禁止节点通过 WebSocket 逐条上报结果；
- 禁止每个节点下载完整 40GB 文件；
- 禁止在运行中切换节点模式；
- 禁止在日志、页面或任务定义中暴露代理密码、节点令牌；
- 禁止为了这次改造同时切换协程或 Vue；
- 禁止未通过当前 Task 验收就开始下一 Task。
- 禁止单一准备者装载全量列表或逐条跨进程分发。
- 禁止把合成桩测试等同生产或未经授权服务的承载证明。

---

## 14. 当前事务与回滚证据

既有生产四角色保持原路径，旧源码制品、补丁和回滚不被文档替换：

```text
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/MODIFIED_FILE
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/DIFF_FILE.patch
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/VERIFICATION.txt
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/ROLLBACK.sh
```

既有验证记录自述：BASELINE v2026.11.29.5 / 8GB / 无续传会话；MODIFIED v2026.11.29.6 / 40GB / 64MB / TXT、ZIP、续传；ROLLBACK 恢复旧版。该记录本次已重读，历史业务行为没有重新运行验证。

本次文档事务作为同一证据树的补充，不改变生产能力：

```text
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/supplemental-node-task-plan-q9mhz69b/MODIFIED_FILE.md
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/supplemental-node-task-plan-q9mhz69b/DIFF_FILE.patch
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/supplemental-node-task-plan-q9mhz69b/VERIFICATION.txt
/Users/xxx/Documents/fast3-device-pool-transaction-PdLPxP/supplemental-node-task-plan-q9mhz69b/ROLLBACK.sh
```

本次验证对象是 Task 文档结构、依赖、补丁重建与原字节回滚，不是业务执行能力。原项目计划、架构背景和业务代码保持不变；规范文档待用户审核后再采用，不自动替换仓库原文件。

---

## 15. 下一步与继续规则

用户已经批准按顺序开始开发。Task 0～6 已通过；下一步只执行 Task 7：10GB 本地上传执行联合验收；Task 6 已完成耐久账本、强杀恢复、SQL 分页与有界导出；不能跳到 NodeAgent、总控界面或 2000 线程真实请求。

后续继续时先读当前状态、Task 状态和最近验收记录，执行第一个未验收任务。Task 1 只包接口；Task 2 实现单一准备者；Task 3 接入上传/页面/计数复用；Task 5 才替换多进程范围执行；Task 7 形成当前本地版本准入。Task 8 后再连接真实总控；11A/11B 通过后仅运行 11C 的授权合成单片验收，Task 11 ACCEPTED 后才开放一般 managed 准入。

代码定位以本地只读检查为准：
- /Users/xxx/Documents/并发3/web.py：analyse_accounts、start_job、上传完成分析调用点。
- /Users/xxx/Documents/并发3/run_mp.py：count_accounts、build_jobs、spawn。
- /Users/xxx/Documents/并发3/simple.py：load_accounts、DelayedRetryQueue、全量装载后切片及完成条件。
- /Users/xxx/Documents/并发3/upload_store.py：既有上传/续传/校验/解压链，仅先回归，不因架构调整默认重写。

---

## 16. 单仓库结构与制品边界

以下是 Task 14 的目标结构，不是当前已经存在的目录；早期任务不为目录美观批量搬迁代码。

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

## 17. 节点批量更新方案（Task 15，先单节点再滚动）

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

更新只允许在已确认无活动执行的 `IDLE/DRAINED` 安全态安装。DRAINED 必须代表执行已停、必要状态与 outbox 已耐久且租约完成交接；排空有截止时间。运行中的节点先停止领取新分片，完成或移交当前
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

- 协议消息必须有 `schema_version`；版本化规定可忽略字段，缺失必填或未知关键能力拒绝；
- 总控在分配任务前检查节点 `protocol_min/max`、运行时能力和文件格式能力；
- SQLite 迁移优先采用向前兼容的 additive migration；
- 不可逆迁移必须延后到回滚窗口结束、旧 outbox 消化且旧版本淘汰之后；
- 健康检查至少验证 NodeAgent 心跳、TaskRunner 导入、SQLite、磁盘读写和结果
  outbox；
- 新版本在限定时间内未健康，updater 自动切换 `previous`；
- 回滚后节点上报失败阶段、stderr 摘要、旧/新版本和回滚结果。

所以后续日常流程是：开发者只合并一次同仓库代码，CI 生成总控和节点两个制品；
先部署总控，再由总控对节点执行灰度更新。节点会自己下载并安装节点制品，但
不会自己对 Git 仓库执行裸拉取。

---

## 18. 最终总控—节点闭环（Task 16）

1. 上传到总控存储，完成原有安全校验。
2. 单一准备者生成不可变源身份、索引、有界统计与 manifest。
3. 事务调度逐片授权，节点验证所分配片后 READY；分片数量由实际行/字节上限决定，不固定 64。
4. 节点调用同一个 TaskRunner，只在自己的范围内执行合成测试工作。
5. 结果进入耐久 outbox，总控持久正文与接收凭据后 ACK，旧租约按 fencing 规则处理。
6. 总控幂等物化视图，分别报告执行结束、耐久收齐与查询追平。
7. 查询/导出流式关联稳定 row_id；回收仅针对满足保留与交付条件的数据。
8. 更新先排空并保存状态，独立 updater/发布事务可恢复，出错按兼容矩阵回滚。

可选后续：对象存储替换、跨任务分析、ClickHouse、Redis 短期缓存。只有真实需求与验收证明后才立新 Task，不改变本地优先的主线。

## 19. 资料与证据边界

本次新增任务的语义参考既有设计评审；通用机制资料：
- Python Queue：https://docs.python.org/3.13/library/queue.html
- SQLite 同步与 WAL：https://www.sqlite.org/pragma.html#pragma_synchronous
- Linux 文件与目录持久化：https://man7.org/linux/man-pages/man2/fsync.2.html
- 可信更新与防重放：https://theupdateframework.github.io/specification/latest/
- Python 虚拟环境部署边界：https://docs.python.org/3.13/library/venv.html

这些资料不证明本项目通过实现、兼容或性能测试。所有实现 Task 都待审核后逐项执行，本次只观测文档事务。
