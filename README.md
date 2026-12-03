# ID 校验 v2026.12.03.8.32

当前源码版本：v2026.12.03.8.32（基于 v2026.12.03.8.30）

本仓库使用同一套 Python 核心同时支持 Linux 与 Windows，不维护独立的 PC 源码分叉。Windows 离线包只是在相同业务源码上加入内嵌 Windows x64 Python 运行时、批处理启动入口和平台适配。

## 保留的核心能力

- 上传文件落盘后即可开始验证，验证字节流边读取、边解析、边更新总数。
- 大文件采用有界字节分片、进程内线程和多进程执行，不把完整账号文件载入内存。
- 任务停止与恢复使用持久化任务身份、分片计划及 SQLite 账本。
- Linux 使用独立进程会话；Windows 使用 psutil 管理进程树并防止 PID 复用。
- Windows 文件原子替换具有占用重试，子进程日志固定使用 UTF-8。
- Windows 本地和服务器启动入口分离，并保留离线自检。
- 设备画像、Apple 根证书、SPD 分类、双重验证解密和四型号设备池逻辑均保留。
- complete 阶段的 ec=-20970 不再直接计入锁定/未激活；先按超时换 IP 重试，重试耗尽仍相同才计入“可疑”。init 阶段明确返回 iForgotAppleIdLocked 的记录仍保持锁定。
- 每条结果末尾提供“详情”，显示逐次 GSA 请求的阶段、HTTP、EC、HSC、AU、耗时、超时/换 IP 原因和代理入口变化。

## 主要运行源码

- web.py：控制台、上传、任务调度和状态接口。
- run_mp.py / simple.py / simple_async.py：多进程和业务执行入口。
- upload_store.py：大文件上传、续传和发布。
- platform_runtime.py：Linux/Windows 平台差异。
- fastcheck/、gsafast/、gsanode/：协议、设备、分片、账本和结果处理。
- verification/verify_release.py：Windows 离线包自检。

## Linux / macOS 本地启动

    ./.venv/bin/python web.py --host 127.0.0.1 --port 8777

公网部署请使用受控网络、强口令、防火墙和反向代理，具体见 DEPLOY.md。

## Windows 启动

最近已构建的完整离线包（v8.30；尚未包含 v8.31“可疑”分类和 v8.32“详情”功能）：

/Users/xxx/Documents/离线部署包/id-checker-windows-x64-offline-20261203-v8.30-complete.zip

SHA256：

275ec43ea0a04447a449e044f8c505af6d062f2a3e5a859d5d1e93f58bcc350f

解压后先运行 self-check.bat：

- 本机：start-windows.bat
- 服务器：start-windows-server.bat

## 本地状态

data/、secrets.json 和 .venv/ 是本机运行状态，不属于旧版本垃圾，清理时必须保留。账号文件、设备注册状态和历史任务不能用新版程序文件直接覆盖。
