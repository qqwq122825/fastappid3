# C# 节点与 HTML 总控：可直接派发给其他 AI 的分阶段任务包

状态：仅任务书已生成；16 个开发任务均 NOT_STARTED，未创建任何执行 AI 或新聊天，未声称已编译/访问 Google。
原仓库：`/Users/xxx/Documents/并发3`；权威方案：[CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md)。

## 先完成什么

第一轮只派发 T00→T01→T02/T03→T04→T05→T06：得到真实 Windows WPF 界面，能配置 SOCKS5/HTTP 代理，访问本地 HTTPS，并在用户提供真实代理后验证 Google。不要一上来把整个集群交给一个 AI。

“scokt”按 SOCKS5 理解。真实公网连接默认关闭；2000 并发仅用于受控模拟上游，不打 Google。UI 原型不替代主引擎正确性门禁。

## 任务顺序

```text
T00 → T01 → T02 ───────────┐
          └→ T03 → T04 ───┴→ T05 → T06（可演示原型）
T06 → T07 → T08（G1）→ T09 → T10 → T11（G2）
T11 → T12 → T13（G3）→ T14 → T15（G4）
```

依赖允许顺序执行；如将 T02/T03 分给不同 AI，分别只修改 GUI 与 fixture 范围，共享 DTO 变更由 T00 契约维护者审核后合并。不要并行改同一共享文件。

| Task | 内容 | 前置 | 阶段 |
|---|---|---|---|
| [T00](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T00_CONTRACTS.md) | 冻结环境、接口与验收约定 | 无 | P0 / G0 |
| [T01](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T01_SOLUTION_HOST.md) | 创建 C# 解决方案与独立 Host | T00 | P1 / 连通性原型 |
| [T02](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T02_WPF_GUI.md) | 制作可操作的 WPF 图形界面 | T01 | P1 / 连通性原型 |
| [T03](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T03_LOCAL_PROXY_FIXTURE.md) | 建立本地 SOCKS5 与 HTTP CONNECT 测试夹具 | T01 | P1 / 连通性原型 |
| [T04](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T04_PROBE_ENGINE.md) | 实现真正的代理连通性探测引擎 | T00,T03 | P1 / 连通性原型 |
| [T05](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T05_LIVE_GOOGLE.md) | 联调 GUI、真实代理与 Google 访问 | T02,T04 | P1 / 连通性原型 |
| [T06](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T06_PROTOTYPE_ACCEPTANCE.md) | 交付第一个 Windows 可运行原型并独立验收 | T05 | P1 / 原型放行 P-GATE |
| [T07](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T07_BYTE_READER.md) | 移植字节分片读取器与正确进度 | T06 | G1 / C2 |
| [T08](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T08_LEDGER_RECOVERY.md) | 实现 SQLite 账本、恢复和后置状态 | T07 | G1 / C3 |
| [T09](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T09_BOUNDED_PIPELINE.md) | 实现有界异步流水线与取消重试 | T08 | G2 / C4 |
| [T10](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T10_PLUGINS.md) | 迁移插件与业务黄金契约 | T09 | G2 / C5 |
| [T11](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T11_NODE_DELIVERY.md) | 完成生产节点 GUI、分页和后台导出 | T10 | G2 / C6–C7 |
| [T12](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T12_CONTROLLER.md) | 实现 HTML 总控与租约 fencing | T11 | G3 / C8 |
| [T13](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T13_OBJECT_STORAGE.md) | 完成对象存储分发与跨节点结果恢复 | T12 | G3 / C9 |
| [T14](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T14_UPDATER.md) | 实现签名更新、版本及数据回滚 | T13 | G4 / C10 |
| [T15](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/T15_FINAL_ACCEPTANCE.md) | 长稳、灾备恢复与最终独立验收 | T14 | G4 / C11 |

## 发给开发 AI 的复制模板

```text
在已有仓库 /Users/xxx/Documents/并发3 实施 TASK_ID。
先读 /Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/README.md、PROBE_CONTRACT.md 和 TASK_ID 对应任务书。
权威设计为 /Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md。
只做当前任务；核验前置任务是否 ACCEPTED。交付代码、测试、实际命令与脱敏证据，不能只写方案。
遇到缺 Windows/代理/网络/授权，写 BLOCKED_ENV 和所缺输入，不编造通过，不跳过必选用例。
完成后停止，交给独立验收 AI；不要自行宣布下一个阶段通过。
```

## 发给验收 AI

使用 [AI_TASKS/REVIEWER_PROMPT.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/REVIEWER_PROMPT.md)，给它同一任务书、候选 commit 和实际 evidence；验收失败回同一任务修复。

## 需要用户提供的真实联网参数

`PROXY_HOST: string`、`PROXY_PORT: integer`、`PROXY_USERNAME: optional string`、`PROXY_PASSWORD: secret`、`WINDOWS_HOST: Windows 11/Server 2022 Desktop Experience`。不要把秘密发到代码或报告；让用户在 GUI 密码框或安全输入中提供。Google 默认 `https://www.google.com/`，只做低频单次诊断。

## 交付约定

共享接口和 N01–N14/L01–L03 用例见 [PROBE_CONTRACT.md](/Users/xxx/Documents/并发3/CSHARP_GUI_NODE_CONTROLLER_REVIEW_20261130_o3to33gj/AI_TASKS/PROBE_CONTRACT.md)。验收入口由实施 AI 在 T00 建最小环境/契约检查、T01 扩展，模板文件不是已有程序。先产生真实测试，再签字；所有必选项/依赖通过才能推进，Live 不能被离线模拟替代。

本任务包附的校验脚本仅检查任务文件、依赖与归档完整性，不执行 .NET、Windows GUI、SOCKS 或 Google 网络请求。
