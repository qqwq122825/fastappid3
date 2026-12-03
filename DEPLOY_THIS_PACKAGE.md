# v2026.12.03.8.30 部署说明

## Windows x64 完整离线包

文件：

/Users/xxx/Documents/离线部署包/id-checker-windows-x64-offline-20261203-v8.30-complete.zip

SHA256：

275ec43ea0a04447a449e044f8c505af6d062f2a3e5a859d5d1e93f58bcc350f

解压到新的本地目录，不要在 ZIP 预览窗口内直接运行。

1. 双击 self-check.bat。
2. 本机运行双击 start-windows.bat。
3. Windows Server 运行双击 start-windows-server.bat，设置强口令并按需选择本机账号文件。
4. 浏览器访问 http://127.0.0.1:8777；远程访问前配置防火墙和访问控制。

离线表示运行依赖已内置；真实业务请求仍需要目标网络、代理和公共头服务。

## Linux

Linux 使用仓库中的同一套源码和锁定依赖。保留 platform_runtime.py、gsanode/ 以及大文件字节分片实现，不使用 Windows 内嵌运行时。

    python3 -m venv .venv
    ./.venv/bin/pip install -r requirements.lock
    ./.venv/bin/python web.py --host 127.0.0.1 --port 8777

升级前必须停止旧任务并备份 data/ 与 secrets.json。不要删除原始账号文件。
