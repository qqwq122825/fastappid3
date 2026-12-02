实施目录：`/Users/xxx/Documents/并发c#`；Python只读参考：`/Users/xxx/Documents/并发3`  
权威方案：[CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md)

# P1：先实现架构与 WPF，用 Google 的单进程 10/20 并发验收

状态：NOT_STARTED。只实施本阶段；独立验收通过前不开展第二阶段。

## 目标

交付 Windows 可启动 EXE：WPF 配置与显示，独立 Node.Host 执行进程接收命令，一个可替换的执行器通过 async/await 请求 Google。先证明“GUI→Host→有界调度→网络请求→结果与统计”的完整链路，不写 Apple ID 请求、不做大文件/数据库/多节点。

单进程指所有网络执行都在同一个 Host PID 内；WPF 是独立客户端进程，不是 worker。不得起10/20个子进程冒充并发，也不要求10/20个OS线程或TCP连接（HTTP/2可复用连接）。

## 开发机与运行机（按用户最新确认执行）

- 开发目录：`/Users/xxx/Documents/并发c#`；用户在 **macOS Apple Silicon** 上开发；最终 **win-x64 EXE在用户的Windows服务器运行**。保留C#+WPF，不改成HTML替代，也不要求Mac本地运行WPF/安装Windows虚拟机。
- Contracts/Engine/Probes与Host console模式采用跨平台 `net10.0`；Windows专有服务能力隔离，不能让核心类库依赖WPF或Windows-only API。Mac可先实现/测试核心、网络请求和CLI。
- WPF项目采用 `net10.0-windows`、`UseWPF=true`；Mac构建显式启用 `EnableWindowsTargeting=true`。初版不启用trimming/Native AOT/ReadyToRun；跨目标构建成功不等于Windows UI运行验收通过。
- 成品优先在Mac交叉发布win-x64自包含包；若真实依赖有Windows-only构建步骤，记录实际错误，提供Windows构建脚本在服务器/Windows构建机完成，不能据此声称C#不能在Mac开发。
- 服务器验收必须来自实际EXE与真实WPF窗口；服务器需Windows桌面体验/可交互RDP会话。若实际服务器是Server Core，只能验Host，WPF完整验收仍需带桌面的Windows环境。`SERVER_OS_VERSION`、`SERVER_DESKTOP_MODE`目前待用户执行环境检查后填入，不能假定已确认。
- AI无法连接服务器时，先交付代码、发布包或明确的待构建项、一键启动/验收脚本及操作说明；记录 `DEVELOPMENT_DELIVERED / SERVER_ACCEPTANCE_PENDING`。这不阻塞Mac开发，但不能签P1_ACCEPTED。用户在服务器运行并回传真实日志/截图，独立AI核验后再放行。
- SDK只要求开发/构建机器具备；自包含Windows成品运行不要求服务器预装.NET SDK。服务器验收入口须可用系统自带Windows PowerShell 5.1，不能默认服务器已安装pwsh7或dotnet CLI；交付的AcceptanceCli也发布为win-x64可执行文件。

官方依据：[Windows目标在macOS上的构建开关](https://learn.microsoft.com/dotnet/core/tools/sdk-errors/netsdk1100)、[WPF只在Windows运行](https://learn.microsoft.com/dotnet/desktop/wpf/overview/)。

## 实施范围（一个任务内按顺序完成）

1. 盘点Mac的.NET SDK/架构，记录服务器环境待验收项；固定.NET 10 SDK与包版本。不要因Mac无法运行WPF而停止实施。现有Python只读参考，不修改原项目。新增 NodeController.slnx 和 Contracts、Node.Engine、Node.Probes、Node.Host、Node.Gui；类库提供 IWorkExecutor / GoogleProbeExecutor，不能把Google地址写死在通用调度器里。后续通过接口替换业务。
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

同一验收会话先1、再10、再20，各仅一批，批次间至少等待5秒；标准会话总共31次Google请求，不循环、不做持续压测、不升到2000。最终会话在用户的Windows服务器运行；Mac上的核心联调记录单独保留，不冒充服务器记录。独立AI可复核运行日志和时间线；如需复跑再由用户明确启动一个有限会话。第三方出现429/403/挑战或异常时停止后续批次，记录 ENV_LIMITED/NETWORK_FAILED，不能自动重试/切换代理绕过；不能算已通过。需要大样本或2000并发时在第二阶段只用自建模拟上游。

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

以下是Mac开发与服务器验收的不同入口；实施AI必须真正实现脚本和程序，当前任务包没有实际.NET程序。

Mac开发/交叉发布（SDK安装后执行；命令是待实现工程的交付约定）：

```sh
cd '/Users/xxx/Documents/并发c#'
dotnet build src/Node.Host/Node.Host.csproj -c Release
dotnet publish src/Node.Host/Node.Host.csproj -c Release -r win-x64 --self-contained true -p:PublishSingleFile=true -p:PublishReadyToRun=false -o artifacts/win-x64/host
dotnet publish src/Node.Gui/Node.Gui.csproj -c Release -r win-x64 --self-contained true -p:EnableWindowsTargeting=true -p:PublishSingleFile=true -p:PublishReadyToRun=false -p:PublishTrimmed=false -o artifacts/win-x64/gui
```

Windows服务器上解压成品后（无需源码/dotnet SDK/pwsh7）：

```powershell
powershell.exe -NoProfile -File .\Start-Node.ps1
powershell.exe -NoProfile -File .\Run-Acceptance.ps1 -Phase P1 -EvidenceDir .\evidence\P1
```

服务器脚本负责连接一次启动的同一Host、确认用户所选路由、先1条预检，再间隔至少5秒依次10/20各一批，保存明细/PID/事件/summary/退出码，并提示用户提供真实UI截图；不得自动循环重试、另开Host或把截图步骤静默当通过。打包启动入口要使用实际发布的EXE文件名与路径。


这些命令必须复用同一个正在运行的Host PID；CLI只调用本地API，不另开执行Host。凭据从GUI安全输入/受保护临时凭据引用获取，不放命令参数/URL。启动说明必须给出实际Host启动与认证方式，不让验收者猜端口/token。

## 放行

独立AI在同一候选commit复跑。P1-G01/G10/G20全部真实成功，单PID和实测峰值10/20、UI交互/错误处理/发布包通过才签P1_ACCEPTED。未能接入Windows服务器时继续Mac开发与构建，交付后标SERVER_ACCEPTANCE_PENDING；代理/Google不可达则对应项标BLOCKED_ENV/NOT_RUN。都不能把第一阶段最终验收签通过。Google只证明这条架构链路，不证明Apple业务、大文件恢复、2000并发或集群能力。

官方参考：[HttpClient生命周期](https://learn.microsoft.com/dotnet/fundamentals/networking/http/httpclient-guidelines)、[.NET SOCKS支持](https://devblogs.microsoft.com/dotnet/dotnet-6-networking-improvements/)。
