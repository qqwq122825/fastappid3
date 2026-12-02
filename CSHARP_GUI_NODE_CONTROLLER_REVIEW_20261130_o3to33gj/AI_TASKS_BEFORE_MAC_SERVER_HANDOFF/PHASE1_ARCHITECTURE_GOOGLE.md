原仓库：`/Users/xxx/Documents/并发3`  
权威方案：[CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md)

# P1：先实现架构与 WPF，用 Google 的单进程 10/20 并发验收

状态：NOT_STARTED。只实施本阶段；独立验收通过前不开展第二阶段。

## 目标

交付 Windows 可启动 EXE：WPF 配置与显示，独立 Node.Host 执行进程接收命令，一个可替换的执行器通过 async/await 请求 Google。先证明“GUI→Host→有界调度→网络请求→结果与统计”的完整链路，不写 Apple ID 请求、不做大文件/数据库/多节点。

单进程指所有网络执行都在同一个 Host PID 内；WPF 是独立客户端进程，不是 worker。不得起10/20个子进程冒充并发，也不要求10/20个OS线程或TCP连接（HTTP/2可复用连接）。

## 实施范围（一个任务内按顺序完成）

1. 盘点实际 Windows/.NET 环境；固定 .NET 10 SDK 与包版本。保留现有 Python。新增 NodeController.slnx 和 Contracts、Node.Engine、Node.Probes、Node.Host、Node.Gui；类库提供 IWorkExecutor / GoogleProbeExecutor，不能把Google地址写死在通用调度器里。后续通过接口替换业务。
2. Host 使用 Generic Host，开发/验收先用独立 console 模式；WPF 不内嵌执行引擎。Windows Service 注册只保留扩展边界，不作为第一阶段必选交付。Host 本地API只绑定loopback并鉴权，提供 start/status/cancel 与 health；请求有runId，重复启动不生成重复批次。
3. WPF+MVVM 显示 Host PID/版本、目标URL、并发（1/10/20）、本批请求总数、Direct/SOCKS5/HTTP CONNECT、代理地址/端口、可选用户名/密码框、超时、开始/取消、待执行/在途/成功/失败/取消、耗时与有界最近日志。允许清晰朴素界面，不先做复杂皮肤或HTML总控。密码默认只保内存且不回显。
4. 建立有界 Channel/等价队列和明确并发控制；队列初始上限40、单次批次最多20条、活动请求上限按所选并发。使用长生命周期 HttpClient/handler，代理按路由和凭据安全域隔离；Direct显式禁系统代理继承，代理失败不直连回退。初始化/CPU密集插件本阶段不做。
5. HTTPS 请求严格验证证书/主机名，默认 https://www.google.com/，GET、ResponseHeadersRead、解压后最多采样64KiB、默认不跟随重定向，读完/截断均释放响应。总超时15秒，连接预算5秒；默认0自动重试。30x/403/429/5xx/验证码页不能伪装成成功。
6. 记录每条的runId/requestId、hostPid、targetHost、路由脱敏标识、配置并发、单调start/end计时、HTTP状态、TLS结果、结果分类及批次真实peakInFlight；不可编造DNS/TLS分段耗时。采用统一开始屏障在所有工作项准备好后放行，计数区间仅覆盖真实SendAsync与有界响应读取/释放，不能用sleep撑高并发。
7. 实现 tools/AcceptanceCli 和 scripts/accept.ps1；发布 win-x64 自包含 Host/GUI 包、SHA256、启动/关闭说明。Windows GUI操作不要求管理员；本阶段无需服务安装权限、对象存储或PostgreSQL。

## Google 必选验收矩阵

| 用例 | 并发上限 | 总请求数 | 核验 |
|---|---:|---:|---|
| P1-G01 基础连通 | 1 | 1 | 本程序严格TLS+目标HTTP200，真实结果入表 |
| P1-G10 | 10 | 10 | 一个Host PID，真实peakInFlight=10，10条终态且全部成功 |
| P1-G20 | 20 | 20 | 同一个Host PID，真实peakInFlight=20，20条终态且全部成功 |

同一验收会话先1、再10、再20，各仅一批，批次间至少等待5秒；标准会话总共31次Google请求，不循环、不做持续压测、不升到2000。开发者和独立验收者各自会话分别留证据。第三方出现429/403/挑战或异常时停止后续批次，记录 ENV_LIMITED/NETWORK_FAILED，不能自动重试/切换代理绕过；不能算已通过。需要大样本或2000并发时在第二阶段只用自建模拟上游。

“配置20”不等于“观测20”。报告必须包含事件时间线和可重算的重叠数、PID；未达到真实峰值如实写 CONCURRENCY_NOT_DEMONSTRATED，排查调度/连接池/上游限制，不插入假延时或只把配置值复制到观测值。全局活动计数不得出现负值/超过上限，全部条目恰好一个终态。

本阶段仅把“请求Google”当功能验收，不要求先实现本地代理服务器、14项完整网络夹具或复杂协议测试。Google实测不能被curl/浏览器/假结果替代。若用户选SOCKS5/HTTP代理，必须实际走该路由并提交脱敏代理日志或等价路径证据；公网不可达时不能私自换Direct通过。使用用户授权的现有代理，不自行搜寻/购买代理。

## UI / 架构补充验收（不增加大规模网络测试）

- 慢请求期间WPF可拖动/切页，无同步Wait/Result阻塞UI；显示统计每秒2–4次，日志最多1000条，结果只保本次最多20条。100%/150%DPI基础控件可用。
- 开始后防重复点击；取消禁止新请求开始，尽力中止在途，2秒内UI确认命令，最终清楚显示Cancelled。可在开发者的一次手动请求中观察，不为此循环向Google造流量；取消样例与标准31次会话分开记录。
- 关闭GUI后Host仍独立运行；重开可查询同一runId；正常退出Host提供明确停止/排空行为。服务安装、注销自动运行等放第二阶段。
- 错误端口/非法URL/负并发/总数>20在发请求前拒绝；无认证API拒绝。代理关停反证只需单次手动请求，失败不得直连fallback。无真实代理时标 PROXY_NOT_TESTED，不宣称代理已验收。
- Windows新环境无需预装.NET即可启动发布包，提供真实UI截图/录屏与运行PID。不要以macOS交叉编译结果冒充Windows运行成功。

## 交付与命令

必交付：代码与测试、win-x64 ZIP、发布清单/哈希、README、架构图、真实Windows UI截图、31条请求的脱敏明细与可重算并发时间线、批次summary.json、独立reviewer报告。禁止只写方案或返回固定PASS。

以下命令是实施AI必须实现并运行的入口，当前任务包没有提供实际.NET程序：

```powershell
dotnet restore NodeController.slnx
dotnet build NodeController.slnx -c Release
pwsh -File scripts/accept.ps1 -Phase P1 -Live -Concurrency 1 -Count 1 -EvidenceDir artifacts/evidence/P1/G01
# G01通过后等待至少5秒
pwsh -File scripts/accept.ps1 -Phase P1 -Live -Concurrency 10 -Count 10 -EvidenceDir artifacts/evidence/P1/G10
# G10通过后等待至少5秒
pwsh -File scripts/accept.ps1 -Phase P1 -Live -Concurrency 20 -Count 20 -EvidenceDir artifacts/evidence/P1/G20
```

这些命令必须复用同一个正在运行的Host PID；CLI只调用本地API，不另开执行Host。凭据从GUI安全输入/受保护临时凭据引用获取，不放命令参数/URL。启动说明必须给出实际Host启动与认证方式，不让验收者猜端口/token。

## 放行

独立AI在同一候选commit复跑。P1-G01/G10/G20全部真实成功，单PID和实测峰值10/20、UI交互/错误处理/发布包通过才签P1_ACCEPTED。没有Windows、代理或Google可达性时标BLOCKED_ENV/NOT_RUN；只能标代码已交付，不能把第一阶段验收签通过。Google只证明这条架构链路，不证明Apple业务、大文件恢复、2000并发或集群能力。

官方参考：[HttpClient生命周期](https://learn.microsoft.com/dotnet/fundamentals/networking/http/httpclient-guidelines)、[.NET SOCKS支持](https://devblogs.microsoft.com/dotnet/dotnet-6-networking-improvements/)。
