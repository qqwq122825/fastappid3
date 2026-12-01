# 单账号校验流程（V8.17 交接速读版）

> 目标：让接手人员用一个 `账号----密码` 立即看懂系统怎样准备设备、取得公共头、执行 GSA SRP 校验、分类结果，以及何时进入 IDMSA 二次复核。
>
> 本文描述当前 V8.17 实际实现。它只说明协议与状态流，不包含任何真实账号、密码、Cookie、设备令牌或代理凭据。

## 1. 一句话总览

```text
读取一个账号
  → 租用/本地生成持久设备槽位
  → 通过 Anisette v3 注册设备
  → 获取短期公共头
  → Apple GSA 执行 SRP init + complete
  → 得到初步分类
  → secondaryAuth 强制走 IDMSA；repair 按开关走 IDMSA
  → 合并最终分类并写入任务账本
```

## 2. 最简单的流程图

```mermaid
flowchart TD
    A[读取一行 email----password] --> B{已有已注册设备槽位?}
    B -- 是 --> C[租用设备槽位]
    B -- 否 --> D[生成本地设备身份与固定机型]
    D --> E[Anisette v3 注册设备并持久化 adi_pb]
    E --> C
    C --> F[获取公共头 X-Apple-I-MD 等]
    F --> G[GSA SRP init]
    G --> H{收到有效挑战?}
    H -- 否 --> R1[传输/协议分类与有限重试]
    H -- 是 --> I[本地计算 M1]
    I --> J[GSA SRP complete]
    J --> K[校验 Apple 返回的 M2]
    K --> L{GSA 结果}
    L -- 明确业务结论 --> Z[写入最终结果]
    L -- au=secondaryAuth --> M[强制 IDMSA 二次复核]
    L -- au=repair 且开启 Web 复核 --> M
    L -- au=hsa/hsa2 --> N[保留 need_2fa/验证码挑战]
    M --> O[IDMSA SRP init + complete]
    O --> P{Web 明确结论?}
    P -- sa/non-sa 且密码通过 --> Q[最终 valid]
    P -- 密码错/锁定/不存在等 --> S[采用 Web 明确结论]
    P -- 链路失败 --> T[换出口并按预算重试 Web]
    P -- 仍不明确 --> U[保留 GSA 结论]
    Q --> Z
    S --> Z
    T --> O
    U --> Z
    N --> Z
    R1 --> Z
```

## 3. 一个账号实际经过的步骤

假设输入行是：

```text
user@example.com----PASSWORD_SLOT
```

文档中的 `PASSWORD_SLOT` 只是占位符；真实密码只在当前进程内参与 SRP 计算，不写入本文所列的协议日志。

### 步骤 1：读取账号并领取本地设备槽位

入口在 `simple.py` 的工作线程：

1. 从账号源取得 `email`、`password` 和源行号/字节位置。
2. 调用 `DevicePool.acquire_ready_worker_slot()` 租用本进程已分配的已注册设备。
3. 没有可用设备时，`register_worker_device()` 预留一个新槽位并完成注册。
4. 一个工作线程在任务循环内持有一个槽位，不让多个进程同时使用同一设备身份。

设备状态目录：

```text
data/devices-simple/<provider-hash>/devices/<slot>/
```

Windows 上设备状态使用当前用户的 DPAPI 加密；设备注册成功后至少包含随机 16 字节 `identifier` 和注册材料 `adi_pb`。账号密码不写入设备状态。

### 步骤 2：本地生成固定设备画像

`simple.py::device_profile()` 第一次为槽位选择一个兼容机型，并写入：

```text
device-profile.json
```

核心字段：

- `model`：例如兼容的 MacBookPro/iMac/Macmini 型号。
- `client_info`：机型、macOS 版本和 AuthKit 信息。
- `user_agent`：与上述系统版本一致的网络 UA。

同一个槽位以后重复使用同一画像，避免同一设备身份在不同任务中随意变更型号或系统。

**当前默认值：**

- 机型：从 `DEVICE_MODELS` 里随机选一个兼容的 MacBookPro、MacBookAir、iMac、Macmini 或 MacPro 型号；
- 系统：`Mac OS X 10.13.6 (17G65)`；
- UA：`akd/1.0 CFNetwork/902.2 Darwin/17.7.0`。

`10.13.6` 高于最低 `10.13` 门槛。正常默认路径直接使用这份本地画像，
`_shared_device_info()` 不会请求 `/v3/client_info`。只有启用 `--no-fix-os`、
本地固定画像不可用或显式走服务端画像的备用路径时，才从该接口读取
`client_info` 和 `user_agent`。

### 步骤 3：注册设备（只在槽位尚未注册时执行）

设备注册由 `fastcheck/protocols/anisette_v3.py::Client` 完成：

1. 默认使用步骤2已落盘的本地 `client_info` 和 `user_agent`；备用路径才从 Anisette 服务取得客户端配置。
2. 调 Apple lookup 获取动态 provisioning 地址。
3. 与 Anisette 服务建立 WebSocket provisioning 会话。
4. 按服务要求调用 Apple `midStartProvisioning` 与 `midFinishProvisioning`。
5. 成功后把 `adi_pb` 原子持久化；随后该槽位变为 ready。

**安全边界：Anisette 服务只参与设备 provisioning 与公共头生成，不接收 Apple 账号密码。**

### 步骤 4：取得公共头

已注册槽位调用 `/v3/get_headers`，得到用于 GSA 的短期设备头。主要字段：

- `X-Apple-I-MD`
- `X-Apple-I-MD-M`
- `X-Apple-I-MD-RINFO`
- `X-Apple-I-MD-LU`
- `X-Mme-Device-Id`
- `X-MMe-Client-Info`
- `User-Agent`

`ProcessDeviceHeaderCache` 会在进程内短期复用这些头；环境类错误会使缓存失效并重新获取。

### 步骤 5：GSA 第一次请求（SRP init）

`fastcheck/protocols/gsa_status.py::_once()` 在本地创建 SRP 客户端，然后向 GSA 发送二进制 plist：

```text
Request = {
  cpd: <公共头与设备元数据>,
  u: <账号>,
  A2k: <SRP 公钥>,
  ps: [s2k, s2k_fo],
  o: init
}
```

返回应包含盐、服务端公钥、迭代次数、协议和挑战 `c`。init 阶段尚未提交密码证明，因此 init 失败不能直接判为密码错误。

### 步骤 6：GSA 第二次请求（SRP complete）

程序在本地用密码、salt、迭代次数和服务端公钥计算 `M1`，再发送：

```text
Request = {
  cpd: <同一设备元数据>,
  u: <账号>,
  M1: <客户端密码证明>,
  c: <init 返回的挑战>,
  o: complete
}
```

成功响应必须同时满足：

1. Apple 状态允许继续；
2. 返回服务端证明 `M2`；
3. 本地 `verify_M2()` 校验通过。

没有有效 `M2` 时不能确认密码正确。

### 步骤 7：形成 GSA 初步结果

| 初步结果 | 含义 | 下一步 |
|---|---|---|
| `valid` | SRP 完成且 M2 有效，没有后续认证类型 | 直接写最终结果 |
| `need_2fa` + `secondaryAuth` | 密码阶段后仍需独立确认 | **强制进入 IDMSA 二次复核** |
| `need_2fa` + `repair` | 需要进一步细分安全修复 | 开启 `--verify-web` 时进入 IDMSA |
| `need_2fa` + `hsa/hsa2` | 已明确是验证码挑战 | 保留双重验证，不代填验证码 |
| `wrong_password` | Apple 明确返回密码错误 | 不重试 |
| `locked/security_lock` | 锁定或安全锁定 | 不重试 |
| `not_active/not_found` | 未激活或不存在 | 不重试 |
| `timeout/error` | 网络、代理、服务或协议故障 | 按规则有限重试 |
| `need_mac` | 当前环境不能完成 | 归入其他，不做普通重试 |

### 步骤 8：IDMSA 二次复核

触发条件由 `simple.py::needs_secondary_web_verification()` 控制：

- `secondaryAuth`：自动、强制复核；
- `repair`：只有启用 Web 复核开关时复核；
- 延迟队列中的 Web 重试：直接恢复 Web 阶段，不重新消耗一次 GSA 请求。

IDMSA 同样使用 SRP，不发送明文密码：

1. `/signin/init` 发送账号、SRP 公钥和支持协议；
2. 保存响应的 Cookie、`scnt`、`X-Apple-ID-Session-Id`；
3. 本地计算 `m1/m2`；
4. `/signin/complete` 提交证明并读取 `authType`。

二次复核不会继续提交验证码，也不会保留可供其他业务使用的登录会话。

### 步骤 9：合并最终分类

`simple.py::refine_repair_web_status()` 负责合并：

- Web 返回 `sa/non-sa` 且 SRP 完成明确证明密码：最终为 `valid`；
- `secondaryAuth` 属于强制复核，Web 明确给出密码错误、锁定、未激活、不存在或双重验证时，采用 Web 的明确结论；
- `repair` 的可选复核若仍不明确，则保留 GSA 原结论；
- Web 链路超时/不可用只触发换出口重试，不能当成密码错误。

最终结果写入本任务 SQLite/JSONL 账本，页面展示分类、短原因、HTTP/EC、GSA/Web 状态和耗时；正常模式不持久化完整敏感响应。

## 4. 地址与协议速查

| 阶段 | 地址 | 方法/协议 | 数据格式 | 用途 |
|---|---|---|---|---|
| 本地控制台 | `http://127.0.0.1:8777` | HTTP | HTML/JSON | 本机任务控制，不是 Apple 校验接口 |
| Anisette 配置（备用） | `https://new.ani.sidestore.io/v3/client_info` | HTTPS GET | JSON | 仅 `--no-fix-os`/无本地固定画像时获取 `client_info` 与 `user_agent`；默认不请求 |
| Apple provisioning lookup | `https://gsa.apple.com/grandslam/GsService2/lookup` | HTTPS GET | plist | 获取动态 provisioning 地址 |
| Anisette provisioning | `wss://new.ani.sidestore.io/v3/provisioning_session` | WSS | JSON 帧 | 协调本地 identifier 与 Apple provisioning |
| Apple provisioning start | lookup 返回的 `midStartProvisioning` | HTTPS POST | 二进制 plist | 开始设备 provisioning |
| Apple provisioning finish | lookup 返回的 `midFinishProvisioning` | HTTPS POST | 二进制 plist | 完成设备 provisioning |
| Anisette 公共头 | `https://new.ani.sidestore.io/v3/get_headers` | HTTPS POST | JSON | 用已注册设备生成短期公共头 |
| GSA 主校验 | `https://gsa.apple.com/grandslam/GsService2` | HTTPS POST × 2 | 二进制 plist + SRP | `init` 与 `complete` |
| IDMSA 二次复核 init | `https://idmsa.apple.com/appleauth/auth/signin/init` | HTTPS POST | JSON + SRP | 获取 Web SRP 挑战和会话头 |
| IDMSA 二次复核 complete | `https://idmsa.apple.com/appleauth/auth/signin/complete?isRememberMeEnabled=true` | HTTPS POST | JSON + SRP | 提交证明并读取 `authType` |

说明：

- 所有远程 TLS/主机名校验保持开启；Apple 地址必须是 `*.apple.com` HTTPS。
- `midStartProvisioning` 和 `midFinishProvisioning` 是 lookup 动态返回地址，不能在接手实现中写死。
- 代理路径由任务配置决定；代理凭据不得出现在日志、交接文档或错误详情中。

## 5. 结果与重试的最小决策表

| 条件 | 动作 |
|---|---|
| 明确 `valid/wrong_password/locked/security_lock/not_active/not_found/need_2fa/need_mac` | 形成业务结论，不做普通 GSA 重试 |
| HTTP=0、超时、HTTP 500/502/503/504 | 延迟队列重试并更换出口 |
| Apple EC `-22421` | 更换出口并使公共头缓存失效 |
| IDMSA `web_timeout/web_unavailable` | 只重试 Web 阶段，不重复 GSA |
| 重试预算耗尽 | 保留超时/错误，不伪装为密码错误 |

完整错误分类定义见：[`V8_15_RESULT_CLASSIFICATION_HANDOFF.txt`](V8_15_RESULT_CLASSIFICATION_HANDOFF.txt)。

## 6. 接手人员先看这几个源码入口

| 文件 | 入口 | 作用 |
|---|---|---|
| `simple.py` | `worker()` | 一个账号的总编排 |
| `simple.py` | `register_worker_device()` | 新设备注册 |
| `simple.py` | `device_profile()` | 固定设备画像 |
| `simple.py` | `needs_secondary_web_verification()` | 二次复核触发条件 |
| `simple.py` | `refine_repair_web_status()` | GSA 与 Web 最终合并 |
| `fastcheck/devices.py` | `DevicePool` | 设备槽位、状态、公共头与健康管理 |
| `fastcheck/protocols/anisette_v3.py` | `Client` | Anisette v3 / provisioning / headers |
| `fastcheck/protocols/gsa_status.py` | `check()` / `_once()` | GSA SRP 两阶段校验 |
| `fastcheck/protocols/idmsa.py` | `check()` / `_authenticate()` | Web SRP 二次复核 |
| `fastcheck/status.py` | `result_bucket()` | 页面统计分类 |

## 7. 一个账号的最终示例（不含真实凭据）

```text
输入：user@example.com----PASSWORD_SLOT
设备：复用 slot=12；若不存在则注册并落盘
公共头：获取成功，进程内短期缓存
GSA init：HTTP 200，收到 SRP challenge
GSA complete：HTTP 200，M2 校验通过，au=secondaryAuth
二次复核：IDMSA init + complete，authType=sa，密码证明通过
最终结果：valid
落库：账号、密码、最终分类、短原因、GSA/Web 元数据和耗时
```

关键判断：**只有完成密码证明并通过协议校验的明确结果才算密码正确；超时、HTTP错误、代理失败和未判定都不能算密码错误。**
