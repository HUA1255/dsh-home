# 设备配对、续期与撤销

本文接续[独立 HTTPS 入口和本机管理员初始化](identity.md)。仅 `home_service.identity:create_managed_app` 提供配对接口。旧服务和旧密钥不增加权限。先完成身份升级并备份 SQLite，托管进程启动时在同一库中幂等增建 `home_pairings`、`home_installations`、`home_spent_refresh`、`home_revocations` 和 `home_pairing_audit`，不改旧业务表。按[SQLite 写事务](https://sqlite.org/lang_transaction.html)在核验和变更状态前取得写锁。管理批准、拒绝、撤销在事务内再次核验管理员。高熵凭据仅存摘要。

## 管理员操作

1. 在受信网络中，核实目标主机、证书、受信代理来源及本机读取的 `home_id`。只用 HTTPS，不跟随重定向。保持访问日志关闭，不把凭据放进 URL、普通配置、截屏、模型上下文或调试输出。
2. 设备发起配对并显示核对码。管理员另行打开该 home 的 `/manage/pairings`，输入本机初始化的管理员凭据。页面只在本页内存中使用凭据，退出或离开后重新输入。不要允许浏览器保存凭据。刷新列表，核对来源、设备、应用、核对码和目标。来源来自服务端观察到的客户端地址，代理链可能影响显示，不能充当授权证据。
3. 设备和应用名称均由申请者填写。只批准本人刚发起且可在原设备核对的请求。填写应用标识、核对码及授权目标，没有目标填“无”。请求中的目标仅供参考。配对建立设备身份，读取目录仍受应用授权约束。不会自动授予业务操作、外发或写库权限。业务授权另见 [连接与目录](catalog.md)。
4. 发现异常或遗失设备时按设备编号撤销。旧会话和续期均立即失效。查看“撤销后待核对的运行”，按原目标核实已外发工作的结果。已下载的副本无法收回。配对服务只按已绑定的运行归属和撤销记录列出待核对项，不接管旧任务，也不派单、取消远端工作或自动重新交付。后续调度必须在外发前复核设备授权，重新交付需另行授权。

## 本机核对审批记录

管理员在主机上只读查询 `home_pairing_audit`。按 `pairing_id` 串联管理员批准或拒绝、申请人领取、首次撤销。领取事件关联 `device_id`。管理员撤销记作 `admin / revoke`，系统因续期凭据重放撤销记作 `system / refresh_replay`。当前只有一个管理员身份，记录角色，无法区分使用同一管理凭据的不同人员。升级前的历史不补写，缺少领取事件的旧设备仍可撤销，其撤销事件的申请编号为空。

```sql
SELECT event_id, occurred_at, actor, action, result, pairing_id, device_id
FROM home_pairing_audit ORDER BY event_id DESC LIMIT 100;
```

`occurred_at` 为 Unix 秒。事件仅记录已提交的变更。重复决定、领取或撤销不追加事件。事件和变更同事务提交，事件写入失败会回滚变更，包括撤销。此时先隔离入口，修复存储并复查撤销结果。事件不随一小时的申请清理而删除，备份和回退时保留此表。按 [OWASP 日志脱敏建议](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html#data-to-exclude)，表中不保存核对码、设备名称、凭据、来源、请求正文或目标名称。

## 接口与兼容

[离线样例](../contracts/v1/pairing.json)的 `as` 表示身份代号。实际调用用单个 `Authorization: Bearer <凭据>` 头，申请时不带凭据。申请和批准只接受单个 `Content-Type: application/json` 请求头，重复时返回 415，正文上限 4096 字节。应用和目标标识符合 `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`，目标最多 16 个且不能重复。设备名为 1 至 80 个可打印字符，不允许全空白或包含保留串 `home~`。

申请中的应用、设备名、请求目标，审批中的应用、授权目标以及目录授权和撤销中的应用、目标，都禁止包含凭据。误填返回 400，不写入公开字段，不指明命中项。检查覆盖当前管理员、启动时配置的节点、任一设备的申请证明、会话和续期凭据。新签发的 `proof`、`session`、`refresh` 使用 [Bearer 语法允许的字符](https://www.rfc-editor.org/rfc/rfc6750.html#section-2.1)加上 `home~` 前缀，轮换后同样拦截。客户端应把凭据作为不透明字符串原样传递。

旧版凭据按原摘要继续认证和续期。服务在写事务内按索引检查字段中长度为 43 或 48 的片段，覆盖库中仍保留的旧版摘要，包括轮换后保留用于重放检测的续期摘要。已删除或被覆盖的旧摘要无法用于检测。升级不会清除历史误填，怀疑泄露时应隔离服务并核对、撤销受影响的授权。不要在这些字段粘贴任何密钥，页面只识别本次登录的管理员凭据。

| 请求 | 身份与语义 |
|---|---|
| `POST /v1/pairings` | 仅受保护入口，正文包含 `app`、`device`，可选 `requested_targets`。201 返回 `home_id`、`pairing_id`、`check_code`、`proof`、`expires_in_seconds=300`、`interval_seconds=5`。每来源每分钟最多 5 次，同时未决最多 10 个，全局分别为 20 和 30 个。待领取也计入未决。超过一小时的申请记录在新申请时清理。 |
| `GET /admin/v1/pairings` | 同一读事务内复核管理员并读取概览，已轮换的旧凭据返回 401。管理员查看 `home_id`、有效申请 `requests`、设备 `devices` 和待核对运行 `dispositions`。每条撤销记录仅保存一次，关联的运行标为 `review_required`，保留目标、设备、运行编号、时间及原因。时间为 Unix 秒。 |
| `POST /admin/v1/pairings/{id}/approve` | 仅管理员。相对早期草案，除 `check_code` 外必须显式提交 `app`、`targets`。漏填返回 400，应用或核对码不符返回 403，空数组表示不授予任何目标。只返回 `approved` 状态。 |
| `POST /admin/v1/pairings/{id}/deny` | 仅管理员。无正文，返回 `denied` 状态。批准与拒绝只有首次决定有效，重复决定返回 409。 |
| `POST /v1/pairings/{id}/exchange` | 仅用申请时的 `proof`，无正文。未决时 409 `PENDING`，太快时 429 `SLOW_DOWN`，后续间隔增加 5 秒。按 `Retry-After` 秒数等待。核对码或其他申请证明返回 403。拒绝、过期、重复领取分别为 403 `DENIED`、410 `EXPIRED`、409 `ALREADY_CLAIMED`，均应停止。 |
| `POST /v1/sessions/refresh` | 仅用上一次成功取得的 `refresh`，无正文。原设备、应用和目标不变。单设备每分钟最多 5 次，最多保留 8192 个仍在原有效期内的旧续期摘要，达到限制时返回 429 且不消费凭据。过期摘要在下次有效续期时清理。 |
| `POST /admin/v1/devices/{id}/revoke` | 仅管理员。无正文，幂等返回 `revoked` 状态。设备被撤销后身份读取、目录访问与续期均返回 401。 |

领取、续期成功返回 `home_id`、`device_id`、`app`、`session`、`refresh`、`expires_in_seconds=900` 和 `refresh_expires_in_seconds=2592000`。核验实例、应用和安装绑定后原子替换系统安全存储。设备用 `session` 访问 `GET /v1/identity` 查看实际批准的目标。服务端不从续期正文、查询参数或申请者身份声明获取权限。

[OAuthLib 的 BearerToken.create_token](https://oauthlib.readthedocs.io/en/latest/_modules/oauthlib/oauth2/rfc6749/tokens.html) 在领取与续期的写事务里签发两种凭据，采用库的随机生成器，每份在保留前缀后独立生成 48 个字母或数字。库按配置给出会话寿命，续期时执行默认轮换策略。30 天续期寿命是 home 提供的扩展字段。home 按签发结果写入摘要和截止时间，负责核对申请证明、授权范围、一次领取、重放检测和整组撤销。仅传入服务端构造的签发上下文，对外仍使用自定义 v1 接口。

**续期必须串行**。成功后旧会话和旧续期立即失效。30 天内未续期需要重新配对。重复使用仍在原有效期内的已轮换凭据会撤销该安装的整组会话和续期，原因记录为 `refresh_replay`。超时或丢响应后不要盲目重试已提交的领取或续期，先核实本地安全存储和管理台，必要时撤销并重新配对。断网时暂停远程功能，不回退到明文或旧凭据。设计依据见 [RFC 8628 §3.5](https://www.rfc-editor.org/rfc/rfc8628.html#section-3.5) 和 [RFC 9700 §4.14](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.14)，实际接口以本项目 v1 为准。

## 验证与回退

在仓库根目录执行 `uv run --frozen pytest -q tests/test_pairing.py tests/test_managed_contract.py tests/test_identities.py tests/test_managed_app.py` 和 `uv run --frozen pytest`。本地模拟和离线样例不证明部署有效。

上线前核验[身份入口的部署与回退条件](identity.md)。用临时设备按申请、等待、批准、领取、身份读取、续期、撤销、旧会话和续期均被拒绝的顺序实测。另测拒绝、过期、重复领取、旧端口不可配对、旧客户端仍可读取原记录。只留状态码和脱敏结论。

**紧急回退**时若入口不可信或无法撤销，先隔离托管入口。只在可信环境下复核待领取申请、设备和续期授权。恢复对外访问前完成下述核对和撤销。始终保留数据库、运行归属和原件，不用旧备份覆盖。

**正常回退**按以下顺序处理。

1. 所有管理员停止批准配对，确认在途审批都已结束。没有单独停止申请的开关，新申请保持待审或拒绝即可。
2. 刷新配对列表，等所有已批准申请被领取或到期。有效期从申请时算起共 300 秒。无法判断时从最后一次审批结束起等满 300 秒并重新核对。
3. 再次读取设备列表，逐一撤销本批全部设备，包含等待期间新领取的设备。刷新确认均已撤销、没有已批准待领取项，核对待处理运行。若仍有待领取项，返回上一步。
4. 完成[连接与授权回退](catalog.md)后，按[身份文档](identity.md)核对并关闭托管转发、停用独立进程，再切回原版本。
