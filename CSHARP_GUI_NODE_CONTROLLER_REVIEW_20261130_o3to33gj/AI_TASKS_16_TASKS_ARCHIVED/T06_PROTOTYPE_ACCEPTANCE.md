# T06：交付第一个 Windows 可运行原型并独立验收

阶段：P1 / 原型放行 P-GATE  
前置：T05  
当前状态：NOT_STARTED（本文件为任务书，不代表已实现）  
原仓库：`/Users/xxx/Documents/并发3`  
权威设计：[CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md)

## 目标与实施步骤

发布 win-x64 自包含 GUI/Host 与必要 native 依赖；提供带签名策略说明的 release-manifest、SHA256、README、安装/卸载/安全停止脚本。普通用户启动 GUI，安装服务单独提权。让未参与实现的验收 AI 在同一 commit 的干净 Windows 环境复跑 T01–T05，禁止开发者自评直接通过。

## 必须交付

artifacts/prototype-win-x64.zip；manifest；用户说明；独立 reviewer 报告；缺陷和阻塞项清单。

## 必选验收

无预装 .NET 的干净 Windows 完成安装、启动、代理表单输入、夹具请求、取消、重开 GUI；用户注销 Host 仍运行；卸载后无残留监听/进程，数据保留选项明确。Live 结果单列：离线代码通过但 Live 被阻塞，只能放行内部原型，不得标记 Google 验收通过。

## 明确禁止 / 本次不做

不把原型称为生产集群、2,000 并发引擎或完整 C0–C7；不覆盖现有 Python 部署。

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
pwsh -File scripts/accept.ps1 -Task T06 -EvidenceDir artifacts/evidence/T06
```

入口按当前任务调用真实 `dotnet build/test` 和专项工具，退出码：0=本次请求的全部必选用例通过，1=测试失败，2=环境/授权/输入缺失，3=配置/任务ID错误；测试失败与环境缺失同时存在时优先返回1。报告逐项列出状态。Live 用例须显式加 `-Live`，未请求 Live 时其状态为 NOT_RUN，不能转成 LIVE_PASS。任务尚未实现时不得提供固定成功脚本。

## 交接与独立验收

执行者按 `EVIDENCE_TEMPLATE.json` 生成完整报告；验收者按 `REVIEWER_PROMPT.md` 复跑本任务并签署。任务状态仅在证据提交后由 NOT_STARTED→IMPLEMENTING→READY_FOR_REVIEW→ACCEPTED/REJECTED；缺少环境则保留 BLOCKED_ENV 与未完成项。只有前置 ACCEPTED 才继续；T06 可在 Live 被阻塞时仅标 INTERNAL_PROTOTYPE_ACCEPTED，不等于 T05 Live 通过，也不解除最终验收必选项。
