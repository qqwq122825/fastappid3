# Windows：Apple Root CA 未受信任处理

## 适用情况

Windows、Windows Server、.NET 或独立 Python 程序访问 Apple HTTPS 服务时出现：

```text
CERTIFICATE_VERIFY_FAILED
Apple Root CA 未受信任
The certificate chain was issued by an authority that is not trusted
```

本方案不会关闭 TLS、证书链或主机名校验。

## 先确认是不是 Apple 证书链

如果证书签发者显示为公司代理、杀毒软件、Clash、抓包软件或其他 HTTPS 中间人，
应处理对应代理的信任配置，不能把未知证书当作 Apple 根证书安装。

Apple 官方 PKI 页面：

- https://www.apple.com/certificateauthority/
- Apple Root CA：https://www.apple.com/appleca/AppleIncRootCertificate.cer

本项目固定校验的 Apple Root CA SHA-256 指纹：

```text
B0B1730ECBC7FF4505142C49F1295E6EDA6BCAED7E2C68C5BE91B5A11001F024
```

证书主题应为：

```text
C=US, O=Apple Inc., OU=Apple Certification Authority, CN=Apple Root CA
```

## 推荐：运行安装脚本

当前用户安装，不需要管理员权限：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-apple-root-ca.ps1
```

本机安装，需要管理员 PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-apple-root-ca.ps1 -Scope LocalMachine
```

脚本会：

1. 默认读取仓库内置的 `fastcheck/assets/certificates/apple-root-ca.pem`，不依赖联网；
2. 对证书的 DER 原始内容校验固定 SHA-256 指纹；
3. 校验证书主题包含 `Apple Root CA`；
4. 指纹不一致时立即终止，绝不导入；
5. 导入 Windows `Trusted Root Certification Authorities`；
6. 安装后再次读取证书库确认。

如用于其他项目，请把脚本和 `apple-root-ca.pem` 一起复制，或者通过
`-CertificatePath C:\path\AppleIncRootCertificate.cer` 显式指定证书。

导入完成后重启对应桌面程序或 Windows 服务。

## 手工处理

```powershell
New-Item -ItemType Directory -Force C:\temp | Out-Null
Invoke-WebRequest `
  'https://www.apple.com/appleca/AppleIncRootCertificate.cer' `
  -OutFile 'C:\temp\AppleIncRootCertificate.cer'
certutil -hashfile 'C:\temp\AppleIncRootCertificate.cer' SHA256
```

确认指纹完全一致后，以管理员身份导入本机证书库：

```powershell
certutil -addstore -f Root 'C:\temp\AppleIncRootCertificate.cer'
```

或只导入当前用户：

```powershell
certutil -user -addstore -f Root 'C:\temp\AppleIncRootCertificate.cer'
```

## Python 独立运行时

部分嵌入式 Python/OpenSSL 不读取 Windows 根证书库。本项目的处理方式是：

- 使用 `truststore.SSLContext` 接入 Windows 原生证书库；
- 加载随程序内置、指纹固定的 `apple-root-ca.pem` 作为最小系统兜底；
- 始终保持 `check_hostname=True` 和 `verify_mode=ssl.CERT_REQUIRED`。

实现位于：

```text
fastcheck/protocols/apple_trust.py
fastcheck/assets/certificates/apple-root-ca.pem
```

严禁使用 `verify=False`、全局接受任意证书或跳过主机名校验来掩盖问题。
