# home 到节点的业务访问

下列选项只控制 home 向节点发出的请求。两个进程分开配置。Beer 的旧访问密钥、设备配对、收件、外发审批、模板授权、通知和交付权限都保持原边界。未验证免密来源和管理隔离时继续使用 Token。

## 每条连接单独选择

在受保护的进程环境中设置一个前缀下的参数。语音使用 `HOME_BEEBOX`，内容使用 `HOME_BREW`，托管语音只读排空使用 `HOME_BEEBOX_DRAIN`。例如可将 `HOME_BEEBOX_ACCESS_MODE` 设为 `token`，同时将 `HOME_BREW_ACCESS_MODE` 设为 `trusted_network`。值区分大小写，不在管理请求中提交地址、模式或令牌。

| `*_ACCESS_MODE` | home 侧要求 | 节点侧对应选择 |
|---|---|---|
| `token` | 仅使用对应 `*_BUSINESS_TOKEN` 的 Bearer，须与其他节点、旧服务、设备、管理和通知凭据独立 | 默认 Token，配置独立业务令牌 |
| `local` | 仅按字面 IP 访问回环地址，不配置业务令牌 | 同机运行、仅回环监听并启用 Local |
| `trusted_network` | 仅按字面 IP 访问 RFC 1918 私网、100.64.0.0/10 或 IPv6 ULA，不配置业务令牌 | BeeBox 使用 `--access-mode trusted-network --trusted-source <单个来源IP>`，Brew 使用 `BREW_ACCESS_MODE=trusted_network` 和 `BREW_TRUSTED_IP` |

- 三种显式模式均需 `*_BASE_URL` 和单独核实的 `*_INSTANCE_ID`。基址只写协议、字面 IP 和可选端口，显式 Token 也限上表的回环或私网范围。禁止重定向、系统代理、URL 凭据、查询参数、链路本地、通配和 IPv4 映射地址。采用 HTTPS 或已核实的加密专网，回环以外勿明文传输敏感材料。固定目的地址，禁用反代转发头和负载均衡。来源授权不加密请求。
- 保留原环境且未设模式时，托管原生预设沿用 Token 和原审批摘要，旧只读预设仅能检查健康与预览。独立旧进程沿用原 `*_TOKEN` 和旧调用范围，历史 Token 可能拥有管理权，仅用于原先已批准的兼容部署。未显式切换的 Token 地址保留原主机名支持，必须独立保护 DNS。切勿把旧进程的配置直接拷贝给托管进程。
- 显式模式从不借用 `*_TOKEN`。免密模式不带 Authorization，存在非空业务令牌即拒绝。Token 缺业务令牌、模式为空或未知、实例无效等情况，托管连接不可添加，旧进程显式配置错误则启动失败。认证被拒后不换身份重试。旧进程选显式模式时，每次业务请求前核对权限和实例。其原有 Brew 健康检查仍可能调用付费模型。
- 启用显式模式前先升级节点。BeeBox 和 Brew 的 `GET /v1/capabilities` 成功响应必须只含一个 `X-Node-Access-Mode` 响应头，值为节点实际启用的 `token`、`local` 或 `trusted_network`。即使本次请求带了有效业务令牌，也要核对节点模式。缺失、重复、合并值、大小写或模式不符均拒绝。未设置 `*_ACCESS_MODE` 的原生 Token 连接仅允许旧节点省略此头，若有则仍必须唯一且为 `token`。核对模式后仍需通过原权限、产品、实例和清单检查。排空连接同样适用。
- 托管预设、排空预设和旧进程的显式业务令牌在首个请求前检查。除管理员和设备身份外，禁止复用本进程配置中的旧节点令牌、其他业务令牌、`HOME_ACCESS_KEY`、`HOME_WEBDAV_PASSWORD`、`HOME_NOTIFY_TOKEN` 以及停用后残留的 ASR、SMTP 或 OpenCode 凭据。进程间未共享的凭据无法自动比对，配置时须另行核实。
- [BeeBox 的授权实现](https://github.com/HUA1255/beebox/blob/f1502ce/backend/app.py)对业务令牌访问 `GET /v1/models` 返回 403 和 `AUTH_ADMIN_REQUIRED`，对免密访问返回 401、`AUTH_REQUIRED` 和 `stage=auth`。两者均须再通过实例清单校验。公开的健康页不证明身份。[Brew 的中间件](https://github.com/HUA1255/brew/blob/a9f744f/brew/auth.py)对三种受限身份访问 `GET /v1/permissions` 均须返回 403、`AUTH_FORBIDDEN` 和 `stage=auth`。托管登记只再读清单，不调用 Brew 健康页。
- 新模板仅使用 `node_access.connect(slot, on_denied=catalog.business_denied)`，沿用[原生登记](catalog.md)和[转写](transcription.md)的身份、声明、范围及提交前授权检查。客户端限制产品、目标地址、方法和路径，不决定应用授权。禁止用旧客户端或直接构造任意 URL 代替。只读排空槽不能上传、派单或重试。业务请求不执行取消、删除、Cookie 更新或模型管理。

## 切换演练与回退

1. 在隔离安装逐一核实产品版本、安装和任务库、业务白名单、来源及独立管理认证。Windows 防火墙仅放行指定来源和业务端口，核对所有接口、IPv4、IPv6、网络配置文件及已有放行规则。可信来源主机上的所有进程共享业务权限，不能隔离非受信进程时使用 Token。禁止为获准来源提供通用代理。
2. 先停新派单并核对未知受理和在途任务。原任务须在原模式下读完。更换实例时按[排空步骤](catalog.md)同时迁移原地址、原实例号、原访问模式和适用的业务令牌。旧协议记录没有可靠实例绑定，更换节点前须先排空旧队列，勿将旧编号交给另一实例。
3. 每次只切一个节点。先用合成输入验证允许来源可提交、轮询和取回，另一来源被拒，允许来源没有管理员身份也不能删除任务、变更凭据或管理模型。记录模式、来源、版本、时间、拒绝码和剩余风险，勿记录令牌或业务正文。建议先验证 Brew 采集，再验证 BeeBox 短音频。免密不作为自动升级步骤。
4. 重启相应进程。托管模式、地址、实例或凭据变化取消旧审批和授权。管理接口返回 `access_mode`，`home_connection_audit` 的新 `preset` 事件在 `scope` 记录该值。重新添加、测试、核对差异、批准及授权，旧写入计划不得沿用。核对原编号、未清理记录和领取回执。来源变化、验证失败或网络边界失效立即停用免密。
5. 回退时暂停新请求，保留数据库及原件和结果的匹配备份。恢复节点侧 Token 和原地址，在 home 显式选择 `token` 并恢复对应业务凭据，重新登记、批准和授权。复验正常流程、无凭据拒绝及无管理权限。回退旧版本前关闭新派单并排空，保留新增表和未决记录，禁止恢复旧库覆盖新任务。

## 核对节点副本

`/stored` 只确认本地入库，旧记录的 DELETE 只确认 home 已删除记录。节点任务可能继续执行。显式模式不发删除请求。兼容部署保留原删除尝试，只有节点返回 204 才确认。旧进程在 SQLite 表 `home_node_cleanup` 按每次清理记录时间、产品、任务号、状态和策略，删除本地记录或重启后仍保留。仅在受信主机只读核对。

录音和混合笔记在确认入库或删除本地记录时，同一事务登记所有关联节点的清理记录。提交后先移除 WebDAV 原件的本地暂存，再逐个尝试兼容删除。中断时其余编号仍可核对，重启不自动补发删除。

Brew 临时摘要和读图任务收到编号后、首次轮询前就登记，确认时更新同一条记录。短文任务在成功、失败或运行中被删除时，同一事务登记清理记录。手动删除已结束的短文或七天到期清理时，只给缺少清理记录的旧编号补记 `unconfirmed`，保留已有状态，不再请求节点删除。

BeeBox 查询旧任务返回 404，或 Brew 读图报告 `JOB_NOT_FOUND`、`FILE_NOT_FOUND` 时，在更换或清空原编号前登记 `unconfirmed`，不因此向原任务追加删除请求。

```sql
SELECT recorded_at, node, job_id, status, policy
FROM home_node_cleanup WHERE status <> 'deleted' ORDER BY event_id;
```

`not_authorized` 表示业务连接无删除权限，`unconfigured` 表示缺少节点，`unconfirmed` 表示删除尚无可靠确认。三者均按 `node_retention` 处理，禁止自动补发管理员请求。只有 `deleted / confirmed` 表示收到删除确认。托管转写从不主动删除节点副本，按 `home_transcription_runs` 与 `home_transcription_attempts` 的原实例、尝试、文件和任务号独立核对，受理未知时也要检查是否有上传残留。

[BeeBox](https://github.com/HUA1255/beebox/blob/f1502ce/README.md) 的成功任务结果默认保留 30 天。[Brew](https://github.com/HUA1255/brew/blob/a9f744f/brew/retention.py) 的定期清理只覆盖采集文件，默认 30 天。以实际配置和清理结果为准，不据此推断所有失败任务、任务元数据或正文已删除。超出策略覆盖范围的副本由管理员在节点侧单独核对和处理。

在仓库根目录运行 `uv run --frozen --offline pytest -q tests/test_access_modes.py tests/test_registry.py` 和 `uv run --frozen --offline pytest -q`。本地测试只使用临时库和模拟节点，不能替代部署后的来源正反例、完整业务链路和回退演练。
