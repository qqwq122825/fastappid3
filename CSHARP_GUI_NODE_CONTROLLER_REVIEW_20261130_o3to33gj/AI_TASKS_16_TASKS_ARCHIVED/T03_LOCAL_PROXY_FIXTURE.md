# T03：建立本地 SOCKS5 与 HTTP CONNECT 测试夹具

阶段：P1 / 连通性原型  
前置：T01  
当前状态：NOT_STARTED（本文件为任务书，不代表已实现）  
原仓库：`/Users/xxx/Documents/并发3`  
权威设计：[CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md)

## 目标与实施步骤

新增 tools/ProbeFixture，只监听 loopback 随机端口；提供本地 HTTPS 目标、最小 SOCKS5 CONNECT（无认证与 RFC1929 用户密码）及 HTTP CONNECT。目标白名单只允许夹具注册的本地 HTTPS 端口；不成为开放代理。SOCKS 记录脱敏握手方法、ATYP、目标、结果、关联 ID；用 probe.fixture.invalid 由夹具映射到 loopback，验证代理侧域名请求。处理 TCP 分段读写，不假设一包一消息。实现拒绝认证、拒绝连接、延时、挂起、截断握手、异常 HTTP、错误证书故障模式。

## 必须交付

夹具可执行项目；fixture-info.json（端口、CA 路径、映射、假凭据引用）；协议单元测试；启动/清理脚本；非公开测试 CA。

## 必选验收

同一次测试可并发启动两个隔离夹具；所有协议边界按 RFC1928/1929 测试；不支持的方法/CMD/ATYP 明确拒绝；错误凭据失败；只允许已注册目的端口；完成后监听器/证书/进程可清理。CA 仅供单次夹具验证，不安装全系统根证书；不能跳过证书或主机名验证。

## 明确禁止 / 本次不做

仅做测试所需 CONNECT，不做 UDP/BIND、公共代理发现、远程开放转发或生产代理服务器。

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
pwsh -File scripts/accept.ps1 -Task T03 -EvidenceDir artifacts/evidence/T03
```

入口按当前任务调用真实 `dotnet build/test` 和专项工具，退出码：0=本次请求的全部必选用例通过，1=测试失败，2=环境/授权/输入缺失，3=配置/任务ID错误；测试失败与环境缺失同时存在时优先返回1。报告逐项列出状态。Live 用例须显式加 `-Live`，未请求 Live 时其状态为 NOT_RUN，不能转成 LIVE_PASS。任务尚未实现时不得提供固定成功脚本。

## 交接与独立验收

执行者按 `EVIDENCE_TEMPLATE.json` 生成完整报告；验收者按 `REVIEWER_PROMPT.md` 复跑本任务并签署。任务状态仅在证据提交后由 NOT_STARTED→IMPLEMENTING→READY_FOR_REVIEW→ACCEPTED/REJECTED；缺少环境则保留 BLOCKED_ENV 与未完成项。只有前置 ACCEPTED 才继续；T06 可在 Live 被阻塞时仅标 INTERNAL_PROTOTYPE_ACCEPTED，不等于 T05 Live 通过，也不解除最终验收必选项。
