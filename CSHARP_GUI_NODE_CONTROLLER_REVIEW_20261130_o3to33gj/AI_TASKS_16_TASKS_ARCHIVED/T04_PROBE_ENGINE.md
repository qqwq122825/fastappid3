# T04：实现真正的代理连通性探测引擎

阶段：P1 / 连通性原型  
前置：T00, T03  
当前状态：NOT_STARTED（本文件为任务书，不代表已实现）  
原仓库：`/Users/xxx/Documents/并发3`  
权威设计：[CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md)

## 目标与实施步骤

实现 IProbeRunner.RunAsync(ProbeRequest,CancellationToken) 和 tools/AcceptanceCli。Direct 使用 UseProxy=false，代理模式显式配置 SocketsHttpHandler.Proxy/WebProxy；SOCKS5 URI 使用 socks5://HOST:PORT，认证通过 Credentials 传入而非拼进 URL。handler 生命周期按路由/安全域管理；取消、连接超时、总预算覆盖响应读取。使用 ResponseHeadersRead、有界采样、禁自动任意跳转；TLS 验证正常启用。把网络结论与测试用例是否按预期通过分开。

## 必须交付

真实 ProbeRunner；CLI；单元与 ProbeIntegrationTests；直连/代理不同路径证据；错误映射说明。

## 必选验收

本地 HTTPS 经 direct、SOCKS5 无认证/正确认证、HTTP CONNECT 均成功；错误密码、代理未监听、连接拒绝、挂起、坏证书、错误主机名、取消均与预期一致。代理停止后不能悄悄直连成功；SOCKS 证据含 ATYP=DOMAIN 的目标，无本地解析目标域名依赖；总超时到期或取消后 2 秒内返回；连续 100 次夹具请求无句柄/连接持续泄漏。不能准确定位的阶段返回 NetworkError/Unknown，不猜测错误来源或分阶段耗时。

## 明确禁止 / 本次不做

不手写生产 SOCKS 客户端替代已支持的 .NET handler；socks5h 及 DNS 语义不得照搬其他语言库；不禁证书验证，不将 TCP 端口可连当 HTTPS 成功。

## 给执行 AI 的硬约束

- 这是实施任务，不是再次写方案。先核验前置验收和当前 commit，再修改本任务范围内代码、运行测试、修复失败、交付证据；不要一次实现后续全部任务。
- 使用同一已有仓库，保留 Python 基线；用户没有要求时不迁移仓库、不创建聊天、不覆盖旧实现。文档中的工程路径都是待创建/实现的交付目标，不表示它们当前存在。
- 开发 AI 交付后由另一位验收 AI 独立复跑；验收者只修报告，不替开发者偷偷修代码后签字。失败返回开发者，修改后重新验收同一新 commit。
- 每次交付包含：commit、文件差异、环境、命令、输入/fixture 哈希、完整脱敏 stdout/stderr/退出码、结果 JSON、必要截图、已知问题和回退方式。不可将期望输出写成实际输出。
- 必选用例失败=FAIL；环境/授权/代理/Windows 缺失=BLOCKED_ENV；未执行=NOT_RUN。预期的网络失败用例可测试通过，但其 ProbeResult 仍须标失败，不能把“错误被正确显示”记作访问成功。
- 不静默降低验收门槛，不跳过缺失测试后返回 0。所有机器时间包含时区，外部连接只使用用户有权使用的地址和凭据；真实秘密不进入仓库/命令参数/截图/报告。

## 统一执行入口（须由实施 AI 实现后实际运行）

在仓库根目录的 Windows PowerShell 运行；`scripts/accept.ps1` 是 T00 建立最小环境/契约检查、T01 扩展、各任务补充的验收入口，不是本任务包已实现的脚本：

```powershell
pwsh -File scripts/accept.ps1 -Task T04 -EvidenceDir artifacts/evidence/T04
```

入口按当前任务调用真实 `dotnet build/test` 和专项工具，退出码：0=本次请求的全部必选用例通过，1=测试失败，2=环境/授权/输入缺失，3=配置/任务ID错误；测试失败与环境缺失同时存在时优先返回1。报告逐项列出状态。Live 用例须显式加 `-Live`，未请求 Live 时其状态为 NOT_RUN，不能转成 LIVE_PASS。任务尚未实现时不得提供固定成功脚本。

## 交接与独立验收

执行者按 `EVIDENCE_TEMPLATE.json` 生成完整报告；验收者按 `REVIEWER_PROMPT.md` 复跑本任务并签署。任务状态仅在证据提交后由 NOT_STARTED→IMPLEMENTING→READY_FOR_REVIEW→ACCEPTED/REJECTED；缺少环境则保留 BLOCKED_ENV 与未完成项。只有前置 ACCEPTED 才继续；T06 可在 Live 被阻塞时仅标 INTERNAL_PROTOTYPE_ACCEPTED，不等于 T05 Live 通过，也不解除最终验收必选项。
