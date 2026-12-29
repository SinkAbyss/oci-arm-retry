# OCI 大阪 A1 单实例申请

给会中途重启的 Linux 云电脑使用，也能在 Windows 上运行。**默认仅离线预览**，无需密钥。建议先读下方的[费用和权限](#费用和权限)。

| 项目 | 当前设置 |
| --- | --- |
| 地区 | 主区域必须是大阪 `ap-osaka-1`，自动读取 AD-1 全名，不指定故障域 |
| 目标 | 只申请一台 `osaka-arm-01`，使用 `VM.Standard.A1.Flex` |
| 规格 | 先试 2 OCPU / 12 GB，明确缺货后等 5 分钟切换到 1 OCPU / 6 GB，之后交替，拿到任一规格即停止申请 |
| 系统 | 最新匹配的 Canonical Ubuntu 24.04 ARM64 平台镜像，包含 Minimal 版本 |
| 存储与网络 | 50 GB Balanced 启动卷，复用已有公有子网，申请公网 IPv4 |
| 边界 | 不创建 VCN，不改路由、防火墙或安全列表，不删除资源，不自动扩容 |
| 期限 | 首次启动后最多 72 小时，关机和暂停期间照常计时。到期只停止申请，已有实例会继续运行 |

## 1. 先离线验证

让 Muse 在一个**私有、持久化**的工作目录里操作。已经克隆过就复用原有目录。不要在两个副本或两台机器上同时运行同一个任务。

```bash
git clone https://github.com/SinkAbyss/oci-arm-retry.git
cd oci-arm-retry
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest -v
.venv/bin/python oci_retry.py plan
.venv/bin/python oci_retry.py status
```

克隆和安装依赖需要网络。测试、`plan` 和 `status` 不访问 OCI。建议 Python 3.12，Windows 改用 `.venv\Scripts\python.exe`。首次运行应看到 `OFFLINE` 和 `No local job.`。为了便于复核，启动真实任务前记下已审阅的 `git rev-parse HEAD`，运行中不要自动拉取新代码。

> 不要在 GitHub Actions 中配置密钥或启用上游工作流。新版 ARM 程序拒绝在 Actions 中执行。保留的 `oci_retry_micro.py` 与旧工作流不属于本流程，可能会改动网络。[上游原版说明](https://github.com/SinkAbyss/oci-arm-retry/blob/2c763006115b84c0e575a60ad093f9f583370630/README.md)仅供对照。

## 2. 费用和权限

**PAYG 可能产生费用。** [Oracle Always Free 文档](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)列出每月 1,500 OCPU 小时、9,000 GB 内存小时，以及 200 GB 合计块存储。按 31 天连续运行一台 2/12 计算，需 1,488 OCPU 小时、8,928 GB 内存小时。还要计入同月先前用量、其他区间的资源以及实际网络、存储等费用。启动前在控制台核实自己的免费额度和使用记录。

- 预检查询租户及目标区间的 A1 OCPU、内存和块存储可用量。已有 A1 用量、目标区间存在未终止的启动卷、合计存储会超过 200 GB、用量不可查或配额不足都会暂停。建议使用单独的空区间。
- 这些查询只反映当前用量和服务限制，无法验证整月账单或保证零费用。`--confirm-free-budget` 表示操作者已核对并授权，无法设置账单硬上限。
- 使用专用身份。预检需要读取区域订阅、可用域、实例、镜像、子网、路由表、卷与挂载、VNIC 和服务限额。`check` 还会请求容量报告。真实启动另需在目标区间创建实例、启动卷及网卡，并使用指定子网和公网 IP。按实际区间授权，避免将管理员私钥交给自动化环境。参见 [核心服务权限](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/corepolicyreference.htm)和[服务限额](https://docs.oracle.com/en-us/iaas/Content/General/service-limits/overview.htm)。
- 使用已有公有子网，默认路由应指向 Internet Gateway。自行核对网关已启用和 SSH 入站来源范围。脚本不会为你开放端口，拿到 IP 也不代表已打通 SSH。

## 3. 配置和联网预检

配置放在仓库外的 `~/.oci/config`，或设置 `OCI_CONFIG_FILE` 指向私有配置文件。以下均为占位值。

```ini
[OSAKA]
region=ap-osaka-1
tenancy=<租户 OCID>
user=<专用用户 OCID>
fingerprint=<OCI API 签名公钥指纹>
key_file=/run/secrets/oci_api_key.pem
compartment_id=<目标区间 OCID>
subnet_id=<现有公有子网 OCID>
ssh_public_key_file=/path/to/instance.pub
log_requests=false
```

`key_file` 是 OCI API 签名私钥的路径。示例假定运行环境能安全地向后台进程提供受限的文件挂载，程序没有内置 Muse 密钥库集成。确认重启后仍能安全访问，无法确认时停在离线验证。实例登录只需要上传 SSH **公钥**，支持单行 RSA 或 Ed25519，SSH 私钥留在自己电脑。不要把私钥、配置、状态文件或完整日志发进聊天、仓库或公开工单。

```bash
.venv/bin/python oci_retry.py check
```

这会联网读取资源并请求两种规格的容量报告，不会调用 LaunchInstance。`AVAILABLE` 只反映查询时的容量，不能预留。实际申请以 LaunchInstance 的响应为准。预检报错时先检查 IAM、区域和限额 API 支持情况。

## 4. 仅在明确授权后启动

以下命令会真正申请云资源。**首次启动只执行一次**。在项目目录里运行，Linux 后台示例为

```bash
umask 077
nohup .venv/bin/python -u oci_retry.py start --confirm-free-budget >>worker.log 2>&1 </dev/null &
```

任务数据在程序旁的 `.oci-state/`。程序持有系统文件锁，独立定时器只需要低频巡检。脚本本身不会安装定时任务，也无法保证云电脑持续开机。宿主重启后先执行 `status`。只有原任务仍在活动、进程已退出且原授权有效，才在同一目录执行

```bash
nohup .venv/bin/python -u oci_retry.py watch --confirm-free-budget >>worker.log 2>&1 </dev/null &
```

`watch` 不建新任务，不重置截止时间，不解除暂停。目录丢失就停止并人工核对 OCI。文件锁只在同一个文件系统内有效，避免同时在控制台开机。

## 5. 查看、停止与恢复

```bash
.venv/bin/python oci_retry.py status
.venv/bin/python oci_retry.py stop
```

这两条按需分别运行。`status` 的时间为 Unix 秒，成功后本地显示公网 IP。**`stop` 会写入持久 STOP 标记**，同时取消外部巡检。已发出的请求可能完成，请在控制台核对。停止不会释放或退订任何资源。

| 状态 | 处理 |
| --- | --- |
| READY / WAITING | 等待下次申请。HTTP 429 时退避 10、20、40、60 分钟，若服务要求更长则延后 |
| SUBMITTING / VERIFYING | 已保存提交意图或在查实例。通过任务标签和实例 ID 核对，未经确认不重复提交 |
| PAUSED | 立即停止自动巡检，结合时间和请求 ID 查 OCI 的实例、卷、工作请求和审计日志 |
| DONE | 已核对 RUNNING、规格、镜像、子网、启动卷和公网 IP。停止巡检，在本机验证 SSH |
| EXPIRED / STOPPED | 不再申请，检查是否有在途请求或留存资源 |

只有人工查明暂停原因并确认可以继续，才运行 `.venv/bin/python oci_retry.py resume --confirm-free-budget`。提交前会落盘本次请求标识，SDK 不会自动重试创建。若超时或进程中断后仍查不到对应实例，恢复只会再次核对并暂停。不要删除状态文件来绕过未决请求。退出码 0 表示命令成功或任务完成，2 表示需要检查，3 表示任务已停止或到期。
