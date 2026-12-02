# 网络诊断共享契约（T00 冻结，后续 AI 不得各自发明接口）

## 范围与结果

“scokt”在本任务包按 **SOCKS5 代理**理解，另支持 HTTP CONNECT；不是另建通用公网 socket 服务器。客户端优先复用 .NET 的 SOCKS 支持，自己编写的最小代理仅用于 loopback 测试夹具。

```csharp
public enum ProbeMode { Direct, Socks5, HttpConnect }
public sealed record ProbeRequest(string RequestId, ProbeMode Mode, Uri TargetUrl,
    string? ProxyHost, int? ProxyPort, string? ProxyUsername,
    string? ProxySecretRef, int TimeoutMs = 15000);
public interface IProbeRunner
{
    Task<ProbeResult> RunAsync(ProbeRequest request, CancellationToken cancellationToken);
}
```

`ProxySecretRef` 是 Host 可解析的一次性/会话秘密引用，不是密码本身；GUI 通过认证 loopback 的临时秘密接口传递秘密，Host 仅内存保存并按探测终结/短 TTL 清理。接口与授权由 T00/T01 冻结，不得把临时秘密引用做成可跨用户读取的全局 ID。持久保存需用户明确选择并使用 Windows 凭据保护；测试只用一次性假凭据。

ProbeResult 至少含 schemaVersion、requestId、probeId、mode、targetHost、redactedProxy、startedAt、durationMs、outcome、httpStatus、tlsValidated、bytesSampled、sampleTruncated、errorCode、safeMessage、evidenceId；TCP/SOCKS/TLS 各阶段耗时只能在有可信观测时填写，否则 null。`tlsValidated` 未进入 TLS 时为 null，不是 true。禁止返回密码、认证头、Cookie、完整响应页面或敏感 URL 参数。

outcome：HttpsReachable / HttpRedirect / HttpStatusError / Failed / Cancelled；errorCode 至少覆盖 InvalidConfig、ProxyConnectFailed、ProxyAuthFailed、ProxyProtocolError、TargetConnectFailed、TlsValidationFailed、Timeout、Cancelled、NetworkError。无可靠异常/夹具证据时保留 NetworkError，不能从一次连接失败猜出“目标 DNS 被封锁”。

Probe 状态：Created→Running→Succeeded/Failed/Cancelled；cancel 幂等且只允许拥有者操作。重复 RequestId+相同请求返回原 probeId，内容不同则409；同一用户默认最多1个活跃探测；历史最多500条元数据，日志最多1000条，过期按策略删除。

## API

- POST /v1/probes：认证、参数校验，异步返回202+probeId；秘密不回显。
- GET /v1/probes/{id}：认证、拥有者校验，返回状态/结果。
- POST /v1/probes/{id}/cancel：取消幂等，不能取消别人任务。
- GET /health：版本与状态；默认也需本地授权，外部健康暴露必须单独决策。

## 路由 / 超时 / TLS

Direct 必须 `UseProxy=false`，不继承环境变量或系统代理；SOCKS5 为 `socks5://HOST:PORT`；HTTP CONNECT 的代理 URL 为 `http://HOST:PORT`，目标仍为 HTTPS。用户名/密码通过 WebProxy.Credentials 设置，禁止 user:password@URL。初版只支持 SOCKS5 的无认证/用户名密码及 HTTP 代理 Basic 凭据夹具，不暗示支持所有企业代理认证。

默认总预算15秒、连接预算5秒（不超过总预算），取消/超时后2秒内返回，连接与响应释放可观察。读取使用 ResponseHeadersRead，响应最多采样64KiB（解压后），超出标 sampleTruncated 后关闭，不把 Google 正常大页面误判连通失败。默认不跟随重定向；3xx 明确展示目的地并脱敏，不静默转到任意第三方。用户发起新的目的请求须再次校验 HTTPS 与授权范围。

TLS 默认严格验证证书链和主机名。夹具 CA 仅以 fixtureId+指定目标的专用验证配置加载，保留主机名校验，不能全局返回 true、安装全局根证书或影响 Google Live 客户端。SOCKS 用户密码子协商不自带链路加密，只使用可信代理网络/隧道，不声称 SOCKS5 等于加密 VPN。

## 强制用例矩阵

| 编号 | 模式/条件 | 预期 Probe 结果 | 用例通过证据 |
|---|---|---|---|
| N01 | 本地 HTTPS 直连 | HttpsReachable/200 | 目标请求记录；未触发代理 |
| N02 | SOCKS5 无认证 | HttpsReachable/200 | 代理握手+目标关联记录 |
| N03 | SOCKS5 正确密码 | HttpsReachable/200 | 认证成功标志（不记密码） |
| N04 | SOCKS5 错误密码 | Failed/ProxyAuthFailed（有协议证据） | 未向目标建立隧道 |
| N05 | HTTP CONNECT | HttpsReachable/200 | CONNECT 与目标关联记录 |
| N06 | 代理未监听 | Failed/ProxyConnectFailed | 目标计数不变，绝不直连回退 |
| N07 | 夹具挂起 | Failed/Timeout | <=总预算+2秒 |
| N08 | 用户取消 | Cancelled | <=2秒返回；资源释放 |
| N09 | 坏证书/错主机名 | Failed/TlsValidationFailed | 未禁验证 |
| N10 | 目标302/403/500 | Redirect/HttpStatusError | UI 不亮“访问成功” |
| N11 | SOCKS目标域名 | 正常200 | 夹具收到 ATYP=DOMAIN；目标由代理映射 |
| N12 | 畸形/分段/截断握手 | 明确失败或正常解析 | 不挂死、不越界、不虚假成功 |
| N13 | 错端口/不支持scheme | InvalidConfig，未发请求 | API校验+目标计数不变 |
| N14 | 连续100次本地探测 | 资源回落至可解释稳态 | 句柄/连接/内存原始记录 |
| L01 | 用户真实SOCKS5访问Google | 只有TLS通过且HTTP200才Reachable | 同一程序结果+代理日志/等价路由证据 |
| L02 | 同代理关闭后再测 | Failed，不fallback | 同一配置、目标、时间及反证 |
| L03 | Google直连对照 | 记录真实成功或失败 | 不替代L01，只作环境对照 |

N01–N14 为必选离线验收，L01–L03 需显式 Live、用户提供授权代理与网络。没有输入时只签 CODE_PASS，Live=BLOCKED_ENV/NOT_RUN；若用户要求“实际谷歌访问通过”，L01/L02必须真实执行并有证据，不准跳过。

## 官方依据（2026-11-30 核对）

- [.NET SOCKS 支持与 WebProxy 配置示例](https://devblogs.microsoft.com/dotnet/dotnet-6-networking-improvements/)
- [RFC1928：SOCKS5 CONNECT 与地址类型](https://www.rfc-editor.org/rfc/rfc1928)
- [RFC1929：用户名密码子协商](https://www.rfc-editor.org/rfc/rfc1929)
- [WPF 应用与服务边界](https://learn.microsoft.com/dotnet/desktop/wpf/app-development/)
- [独立 Windows Service 托管](https://learn.microsoft.com/dotnet/core/extensions/windows-service)
