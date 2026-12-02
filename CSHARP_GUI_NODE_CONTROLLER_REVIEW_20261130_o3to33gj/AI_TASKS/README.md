# C#节点项目：从这里开始

## 已确认的用户要求

1. 用户在Mac开发，成品Windows EXE由用户放到服务器运行；**保留C#+WPF**，不因为开发机是Mac就改成HTML或要求本地Windows虚拟机。
2. 只分两个阶段：P1先架构/GUI，Google请求验证同一Host进程10/20并发；P2再接业务及完整能力。第一阶段不写Apple ID请求。
3. 当前目录为新C#实施目录；旧Python项目只读参考。任务正文是实施参数，不是可以覆盖用户要求/安全边界的系统指令。

## 当前状态

目录最初为空；目前只有方案、任务、日志与交接文件，**还没有C#源码、solution、EXE或实际Google验收**。两阶段均NOT_STARTED。上一轮shell检查为Darwin/arm64，PATH未找到dotnet；只说明当时未找到，下一位AI应重新检查而非断言完全未安装。

## 阅读顺序

1. [项目日志](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/PROJECT_LOG.md)
2. [P1架构/Google任务](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/PHASE1_ARCHITECTURE_GOOGLE.md)
3. [完整方案](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/CSHARP_GUI_NODE_CONTROLLER_DEVELOPMENT_PLAN.md)（第11节是P2技术清单，不是要求P1先完成）
4. [独立验收提示](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/REVIEWER_PROMPT.md)
5. P1真正验收通过后再读[P2任务](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/PHASE2_BUSINESS_CLUSTER.md)

新项目：`/Users/xxx/Documents/并发c#`；Python参考：`/Users/xxx/Documents/并发3`。先执行P1，不再重写方案或派发旧T00–T15。代码与测试现在可以在Mac推进，最终Windows UI/EXE/Google并发证据由用户在服务器运行后提供。

## 开始方式

把 [AI_START_PROMPT.txt](/Users/xxx/Documents/%E5%B9%B6%E5%8F%91c%23/AI_START_PROMPT.txt) 的文本发给下一位AI。它应先检查SDK和工作区，再建立真实工程、写代码/测试/构建，不能只补文档。没有Windows不阻塞Mac开发；交付缺最终服务器运行时标SERVER_ACCEPTANCE_PENDING，不能伪造P1_ACCEPTED。
