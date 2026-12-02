Windows x64 离线包 V8.19（2026-12-02 / Asia/Shanghai）
页面版本：2026.12.02.8.19

1. 完整解压到新目录；不要在 ZIP 预览中运行。
2. 双击 verify-v8.bat：不联网，检查文件完整性、依赖和合成 SPD/Web 规则。
3. 双击 start-windows.bat，打开 http://127.0.0.1:8777。
4. 首次使用配置你自己的代理和公共头服务。本包没有账号、密码、secrets.json、历史data或解密记录。
5. 如迁移旧 data/secrets.json，请先停旧任务并备份。新设备继续用 Mac OS X 14.4.1 画像；不要改写已注册身份。

规则：
- 先验证服务器 M2，再解密 SPD。ut=1/2 且 authmode=1：密码正确。
- ut=4、authmode=1 且 phone.type=2fa：保留现有双重验证规则。
- Web 复选框不勾选：默认 GSA/SPD，不自动复核。
- 勾选：secondaryAuth / au=repair 继续 Web 复核，Web 结果为最终结果。
- 锁定、不存在、密码错误、未激活等保留原原因判断。
- 映射基于当前样本，不声称是 Apple 官方完整枚举。
- 默认不采集 SRP 密钥、明文 SPD 或完整响应。此次本地调试日志不随包发布。

内含 CPython 3.13.17 Windows x64 及原依赖、新增 cryptography/cffi/pycparser。
离线指无须联网安装依赖；实际账号验证仍需访问 Apple、代理与公共头服务。
构建及回放在 macOS 完成，未在 Windows 原生执行；请先运行随包自检。
本机默认端口8777；公网启动使用 start-windows-server.bat 并设置强密码。
