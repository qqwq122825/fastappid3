# T6 字节分片运行时交付说明

版本：`2026.11.30.1`

## 已交付

- full 多分片与 prefix 严格前 N 条路由；
- 连续安全水位恢复、首次终态去重、JSONL/SQLite 对账；
- 记录数和字节数双重信用，结果信用直到持久提交后才释放；
- 容量 reserve/quota 预检与 `paused_capacity` 错误；
- 运行中 SQL 有界分页及流式导出；
- Windows `run-t6-byte.bat` 离线验收入口；
- 4/8/12 进程本机矩阵和 prefix 验收。

## 证据边界

本次自动测试不请求第三方业务接口。F1 进程终止恢复已有故障注入；F2 必须在
目标 Windows/Linux 主机执行系统崩溃或强制断电，不能用进程 kill 代替。
ZIP 内的验收工具会生成 `t6-report.json`，供 PC 端继续自动验收。
