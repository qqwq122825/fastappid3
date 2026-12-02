# 两阶段AI任务（当前唯一有效版本）

只派发 **P1 → 验收 → P2 → 验收**，不再派发T00–T15；旧16任务仅存档于 `/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS_16_TASKS_ARCHIVED`。当前两阶段均NOT_STARTED，任务包不是已运行的软件。

| 阶段 | 实施 | 验收 |
|---|---|---|
| [P1：架构与GUI](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/PHASE1_ARCHITECTURE_GOOGLE.md) | C#工程、独立单进程Host、WPF、async有界调度、真实HTTP/代理 | 同一Host PID分别1/10/20并发请求Google，各1批，总31次；实测峰值10/20、结果、UI与EXE |
| [P2：业务与完整能力](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/PHASE2_BUSINESS_CLUSTER.md) | 复用P1，接入明确授权业务（如既有Apple适配）、大文件、账本/恢复、总控/存储/升级 | 业务黄金样例、模拟上游高并发、强杀恢复、多节点容灾、24h长稳与回退 |

## 直接发给第一位AI

```text
请在 /Users/xxx/Documents/并发3 实施第一阶段。
读取 /Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/PHASE1_ARCHITECTURE_GOOGLE.md 和 /Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md。
只完成架构、WPF和Google请求链路；一个Host执行进程，分别10/20并发。
不提前写Apple业务、不做完整集群、不先造本地代理服务器。
必须交代码、可运行Windows EXE及真实请求/PID/峰值并发/截图证据，不只写方案。
Google用有限批次，不持续压测；缺Windows/代理/网络如实标阻塞。
完成后停止，由另一AI按 REVIEWER_PROMPT.md 独立验收，同意后再做P2。
```

## 统一口径

- “单进程”指唯一Host执行PID；WPF可为独立GUI进程，不计作worker。10/20是异步在途数，不是进程数、线程数或必须有10/20条socket。
- 第一阶段只用Google请求进行功能联调，不先建复杂14项夹具；严格TLS、无代理fallback、可取消和真实计数是架构本身的必要条件。
- 预检1请求，再10/20各一批；批次间至少5秒，不自动重试，不因403/429/挑战切代理规避；2000并发只能在第二阶段的自建模拟上游验证。
- Direct/授权现有SOCKS5/HTTP CONNECT可选；以用户选择路线实测，代理密码走GUI安全输入。无代理时不能宣称代理验收通过；Google200也不能替代Apple业务正确性。
- 开发AI与独立验收AI分开；任务书、脚本命令为未来实施要求，当前未运行.NET/Windows/Google。报告状态NOT_RUN/BLOCKED_ENV/FAIL/PASS必须真实；最终P1/P2放行另记P1_ACCEPTED/P2_ACCEPTED。

证据模板：[/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/EVIDENCE_TEMPLATE.json](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/EVIDENCE_TEMPLATE.json)；独立验收提示：[/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/REVIEWER_PROMPT.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/REVIEWER_PROMPT.md)。
