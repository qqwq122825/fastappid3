# Windows 11 / Windows Server 2022 本地节点

## 前置条件

- Windows x64
- Python 3.15 x64（安装时勾选 Python Launcher）
- 建议将项目放在 NTFS 本地 SSD，不要放网盘同步目录

## 安装

1. 双击 `setup-windows.bat`。
2. 安装完成后双击 `start-windows.bat`。
3. 浏览器打开 <http://127.0.0.1:8777>。

## Windows 服务器对外访问

1. 右键 `open-firewall-8777.bat`，选择“以管理员身份运行”。
2. 在云服务商安全组中放行 TCP 8777，来源建议限定为管理员公网 IP。
3. 双击 `start-windows-server.bat`，输入强密码并保持黑色窗口运行。
4. 外部打开 `http://服务器公网IP:8777`。

对外启动监听 `0.0.0.0:8777`；当前是 HTTP，不要继续使用默认密码。

## 生成 10GiB 稳定性测试文件

将一个只含 2 条“账号----密码”的 UTF-8 TXT 直接拖到
`generate-10gb.bat` 上。工具会在源文件旁边生成 `原文件名-10GiB.txt`：

- 精确 10GiB，不是稀疏占位文件；
- 流式写入，不会占用 10GiB 内存；
- 实时显示进度、写盘速度和剩余时间；
- 每一行仍是可解析的账号记录。
- 同时生成 `.idcheck-index.json` 伴随索引，本地选择后直接导入，
  不再逐行扫描几亿条循环数据。

## 本地大文件直接读取

用 `start-windows.bat` 启动并从 `http://127.0.0.1:8777` 访问时，页面会显示
“本地文件路径”：

1. 填入例如 `D:\\data\\accounts-10GiB.txt`；
2. 点击“直接读取”；
3. 后端原地读取，不经过 HTTP 上传，不在 `data/uploads` 再复制一份。

浏览器安全模型不允许网页自动取得拖入文件的真实路径，因此需粘贴
完整路径。该入口只在本地启动且客户端与 Host 都是回环地址时开放；
`start-windows-server.bat` 会强制关闭此能力。

`setup-windows.bat` 会创建独立的 `.venv` 并安装 `requirements.txt`，
不会修改系统里其他 Python 项目。

## Windows 兼容层

- 虚拟环境解析：`.venv\\Scripts\\python.exe`
- 任务启动：独立 Windows process group
- 任务停止：`psutil` 递归结束根进程与子进程，超时后强制结束
- CPU 统计：根进程与当前后代进程累计
- PID 复用保护：使用 Windows 进程创建时间作为身份标记
- 日志编码：子进程统一 UTF-8

## 实机验收

首次 Windows 验收先用小文件和 8–32 并发，确认开始、实时状态、停止、
重启 Web 后识别旧任务均正常，再测试 8 进程、2000 并发和 10GB 文件。

## T6 字节分片离线验收

可将 UTF-8 账号 TXT 拖到 `run-t6-byte.bat`。默认执行 8 个互斥字节分片、
总计 2000 个业务工作线程，并把结果写入源文件旁的 `*-t6-results`：

- 不建立全文件行索引；各进程只读取自己的半开字节范围；
- SQLite ledger 是终态真源，JSONL 是可对账投影；
- 停止后按连续安全水位恢复，首次终态不会重复计数；
- `t6-report.json` 记录精确覆盖数、实际读取字节与读取放大；
- 分页和导出直接读取 SQLite，不重新扫描源文件。

该 BAT 使用确定性离线处理器，目的是先验收文件、分片、内存信用、结果和
恢复路径，不会请求 Apple 或代理。`process` 档已覆盖进程强杀恢复；只有在
目标 Windows 机器完成强制关机/断电实验后，才能把 `power_loss` 标记为该机器
已验收，普通进程 kill 不能代替 F2。
