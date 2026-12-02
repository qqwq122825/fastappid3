# T11：完成生产节点 GUI、分页和后台导出

阶段：G2 / C6–C7  
前置：T10  
当前状态：NOT_STARTED（本文件为任务书，不代表已实现）  
原仓库：`/Users/xxx/Documents/并发3`  
权威设计：[CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md)

## 目标与实施步骤

把原型 GUI 扩展为任务管理、字节/发现/在途/提交/分类分离、keyset 分页、精确查询、日志轮转。导出冻结每分片 commitBatchSequence 上界，短读事务、分块写入、原子完成；补全独立服务安装/权限/恢复。

## 必须交付

完整节点发布包、分页/导出 UI/API、快照和 WAL 测试、干净 Windows 验收；G2 reviewer 报告。

## 必选验收

10 万/1000 万结果相同分页增量峰值内存差 <=64 MiB；GUI p95<200 ms、API p95<300 ms 依方案测量；导出等于冻结上界且不会串入迟到低 offset；WAL 软512MiB/硬1GiB、磁盘不足保护；关闭 GUI、注销、系统重启均符合状态机。

## 明确禁止 / 本次不做

不持有整个百万导出的长读事务，不用深 OFFSET，不把 GUI 绑定全表；不得只提供 EXE 而漏 native 依赖。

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
pwsh -File scripts/accept.ps1 -Task T11 -EvidenceDir artifacts/evidence/T11
```

入口按当前任务调用真实 `dotnet build/test` 和专项工具，退出码：0=本次请求的全部必选用例通过，1=测试失败，2=环境/授权/输入缺失，3=配置/任务ID错误；测试失败与环境缺失同时存在时优先返回1。报告逐项列出状态。Live 用例须显式加 `-Live`，未请求 Live 时其状态为 NOT_RUN，不能转成 LIVE_PASS。任务尚未实现时不得提供固定成功脚本。

## 交接与独立验收

执行者按 `EVIDENCE_TEMPLATE.json` 生成完整报告；验收者按 `REVIEWER_PROMPT.md` 复跑本任务并签署。任务状态仅在证据提交后由 NOT_STARTED→IMPLEMENTING→READY_FOR_REVIEW→ACCEPTED/REJECTED；缺少环境则保留 BLOCKED_ENV 与未完成项。只有前置 ACCEPTED 才继续；T06 可在 Live 被阻塞时仅标 INTERNAL_PROTOTYPE_ACCEPTED，不等于 T05 Live 通过，也不解除最终验收必选项。
