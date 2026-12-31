# 节点连接和能力目录

目录可显示[录音转写](transcription.md)及暂不可用原因。无节点时仍可使用[原样收件](inbox.md)和[原件交付](delivery.md)。暂停托管连接不影响[历史读取](../../deploy/upgrade.md#只读历史)。

## 配置与操作

本节默认按 Token 配置。显式选择 `*_ACCESS_MODE` 时，按[节点业务访问](node-access.md)配置固定实例和权限，核对当前模式、管理拒绝码、重登记、清理策略及回退。免密不配置业务令牌。

先按[独立入口说明](../../deploy/identity.md)核对主机与 TLS、升级旧库、初始化管理员。仅在受保护的独立进程里配置下列可选环境变量。使用独立高熵节点凭据，由服务器安全注入，勿写入受版本管理的模板、命令参数或日志。未提供节点时保留原模板中的 `HOME_DB_PATH` 即可。

| 服务器预设 | 地址 | 对应节点凭据 | 管理范围 |
|---|---|---|---|
| `beebox` 托管转写 | `HOME_BEEBOX_BASE_URL` 和 `HOME_BEEBOX_INSTANCE_ID` | `HOME_BEEBOX_BUSINESS_TOKEN` | 仅固定实例和业务权限，须重新批准 |
| `beebox` 旧只读预设 | `HOME_BEEBOX_BASE_URL` | `HOME_BEEBOX_TOKEN` | 只测试连接并预览目录，不能派单 |
| `brew` 原生 | `HOME_BREW_BASE_URL` 和 `HOME_BREW_INSTANCE_ID` | `HOME_BREW_BUSINESS_TOKEN` | 核准声明及型号后，另行授予[会议纪要](minutes.md)等操作 |
| `brew` 旧只读预设 | `HOME_BREW_BASE_URL` | `HOME_BREW_TOKEN` | 只测试和批准连接 |

每种产品各有一个默认位置，可分别使用原生或旧预设。BeeBox 可另设一个只读排空位置。只要设置托管实例号、业务令牌或访问模式中的任一项，就不回落到旧预设。全部新旧节点凭据必须各不相同。原生预设须独立核对实例号和业务权限，禁止传入节点管理令牌。详见[转写配置](transcription.md)和下文的原生登记。

地址只写协议、主机和可选端口。优先 HTTPS，现有 HTTP 节点仅可经已核验的加密专网或本机回环访问。两组配置独立，缺项时该项不可添加。管理接口不接受自填地址、令牌或变量名。服务端使用已有客户端直连，不使用系统代理，不跟随重定向。上线前核实目的主机、网络边界和节点身份，参照 [OWASP 的固定目的地防护建议](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html)。

独立进程启动后在已升级的库中新增连接表 `home_connections` 和独立的审计表 `home_connection_audit`。连接表保存预设代号、配置摘要、管理状态、版本、测试结果和节点代次。库内不保存节点地址或令牌原文。变更或移除预设后重启独立进程，原审批立即失效，恢复旧配置也需重新登记。旧节点无法可靠识别同址重装，迁移前须暂停、轮换节点凭据并重新核实。勿让使用不同预设的进程同时管理同一数据库。

1. 仅通过核验过的 HTTPS 打开 `/manage`。输入管理员凭据查看连接。页面只在当前页内存使用凭据，退出或离开时中止当前页面请求，重新验证后可立即刷新。已到达服务器的操作可能已执行，先刷新核对结果再决定是否重试。页面使用[每个响应独立的 CSP nonce](https://cheatsheetseries.owasp.org/cheatsheets/Content_Security_Policy_Cheat_Sheet.html#nonce-based-strict-policy)。设备审批入口为 `/manage/pairings`。
2. 添加预设，点击测试。显式访问模式还要核对[节点返回的唯一模式头](node-access.md)，仅未指定模式的旧 Token 连接可缺省。BeeBox 的连接测试访问节点 `GET /v1/health`。托管转写还校验 `GET /v1/models` 明确拒绝业务身份和 `GET /v1/capabilities` 的固定实例及声明，派单前再次核验。健康响应须明确在线、就绪且队列未报告暂停。测试成功有效 90 秒，旧预设过期后需手动重测。原生预设自动复核。BeeBox 健康页免鉴权。Brew 原生登记不访问健康页。旧 Brew 预设仅在管理员明确同意可能外发测试请求并计费后，才用 Token 手动访问健康页。健康通过不能证明实例身份、模型配置或任务权限。
3. 核对节点后批准连接。批准后，所有已配对设备都能在自己的收件目标内使用，不再按应用或操作单独授权。
4. 暂停保留历史任务。重测不会自动恢复，需在测试有效期内手动恢复。要停用某台设备，在配对页撤销。刷新管理页仅重读本地状态。

## 原生登记与复核

只在受保护的独立托管进程启用。保持单进程，固定地址直连，不经过可能切换实例的代理或负载均衡。先由管理员在节点侧确认安装身份、地址和访问边界，再分别配置受限业务凭据和固定实例编号。编号允许 1 到 128 个字母、数字、连字符和下划线。新装、克隆或更换任务库时逐台核实编号，数据库副本可能沿用原编号。

- [BeeBox](https://github.com/HUA1255/beebox/blob/ac4b983/backend/v1/health.py) 要求健康、队列未暂停、管理探测明确被拒、原生清单身份相符。仅 `speech.transcribe@1` 的固定业务绑定、本机处理、文件输入、明确的上传上限和文字稿及字幕输出可用于托管转写。[简化样例](../../contracts/v1/nodes.json)未列上传上限，不能据此派单。
- [Brew](https://github.com/HUA1255/brew/blob/f391ad4d42f47e56fe420df4deadb48069e94529/brew/auth.py) 的受限中间件在匹配路由前拒绝白名单之外的请求。home 先用同一业务身份探测未定义的只读路径 `GET /v1/permissions`，必须收到 403、`error_code=AUTH_FORBIDDEN` 和 `stage=auth`。再读取 [`GET /v1/capabilities`](https://github.com/HUA1255/brew/blob/a9f744f/brew/api/capabilities.py) 并匹配预设。该版本清单只读配置。[健康页](https://github.com/HUA1255/brew/blob/a9f744f/brew/api/health.py)可能外发模型请求并产生费用，原生连接的自动和手动测试均不调用。此时测试通过只证明连接、权限边界和清单可核对，未实测模型或队列。未定义路径收到 404、代理通用拒绝或业务请求本身被拒时，都不通过。此探测依赖该版本中间件，升级或引入反代时须重新验证。全程不请求取消、删除或上传凭据。解析、采集、读图、摘要和短文须符合已知绑定、执行方式、输入、产物和外发类别。短文还须声明内部搜索输入、输出及就绪状态。读图须携带同实例采集约束，且同一份清单中的采集声明须兼容。组合操作按[会议纪要](minutes.md)说明单独授予。
- 原生连接添加后可手动测试。服务启动时先复核已添加的原生连接，随后每轮结束 30 秒后再次探测。每次按产品核验连接和清单，单连接限时 20 秒。失败即停止新派单，连续两次自动成功或一次管理员主动测试成功可恢复健康。90 秒无新证据即过期，客户端查询只读本地缓存。设备按原周期刷新。上传、建单和重试前还会实时检查，读取旧任务时也会记录声明撤回，但不会用读回请求延长健康有效期。
- 单进程按连接串行探测。探测期间管理员可以继续操作，发现的撤回会合并到最新状态，过期管理请求仍返回 409。真实上传、建单、重试、查单、结果和导出返回 401 或 403 时，该连接标记 `problem=business_denied` 并立即停派。即便只有可选字幕被拒，保留已经核验的文字稿，记缺失并停派。自动复核不能解除此状态，修复业务权限后由管理员主动测试一次，成功后在途任务自动继续。
- 清单只接受 `node.manifest` 协议 1、匹配的产品与实例、正整数版本和唯一的能力标识。目录只发布已映射操作。身份不符、协议错误、鉴权失败或缺清单均不尝试静态预设或匿名连接。相同编号已登记时隔离候选，先处理实际安装冲突，再修改预设并重启。
- 连接的 `revision` 控制并发编辑，节点的 `manifest_revision` 控制静态声明。首次批准连接时勾选允许的兼容项。之后节点升级、换模型、新增或改动能力都自动沿用批准，不需要再审。撤回的能力保持撤回，直到重新批准。打开详情核对输入、产物、上限、外发类别和绑定。未支持的能力或主版本不能批准。单项就绪变化不重置审批，转写未就绪时停止派单。只增加无关能力不改变设备的转写版本。
- 暂停和排空均保留历史，恢复后在途步骤自动继续。已有远端编号的步骤仍从原地址、原实例、原凭据配置读取。
- 升级保留原数据库。已批准连接的待审项在首次复核后自动批准。更换配置前先排空，不能将旧编号交给新实例。

### 更换默认语音实例时继续排空

1. 原实例 A 已核实且任务仍在途时，在管理页选择“开始排空”，核对状态为 `draining`。先核对未知受理和待派任务。仅已取得远端编号的在途任务可在切换后自动续查。
2. 停止独立进程后在受保护环境中将 A 的原地址、实例号、访问模式和适用的业务令牌分别移到 `HOME_BEEBOX_DRAIN_BASE_URL`、`HOME_BEEBOX_DRAIN_INSTANCE_ID`、`HOME_BEEBOX_DRAIN_ACCESS_MODE` 和 `HOME_BEEBOX_DRAIN_BUSINESS_TOKEN`。在默认预设填入新实例 B 的独立配置，勿复用令牌。首次切换须同时设置完整的 A 排空配置，切勿先覆盖默认配置再补旧值。
3. 重启后检查只读项 `beebox_drain`，其配置摘要须与库中已排空的 A 完全匹配。只按原号向 A 核验实例、查询和取回产物，不对其上传、建单或重试。预设不匹配或身份异常时停在待核对，绝不把编号转给 B。B 须独立添加、测试和批准。核对 A 的任务及产物全部完成后再移除排空预设并重启。

## 接口

数据接口仅接受 [HTTPS 和对应角色的 Bearer](../../deploy/identity.md)。管理员读取 `GET /admin/v1/connections`，返回 `connections` 数组。每项包含 `node`、`revision`、`state`、`health`，测试后另有 Unix 秒数 `tested_at`。原生测试后还可见 `instance_id`、`product_version`、`manifest_revision`、`capabilities`（含单项就绪、兼容性、审批和变更前摘要）、`removed`，冲突时有 `problem` 或 `conflict` 和可用的 `candidate`。BeeBox 的 `bound_jobs` 统计本实例待派、派发中和已派未完成的步骤，`waiting` 为待核对数量。健康值为 `unknown`、`healthy`、`failed` 或 `stale`。

连接概览和设备目录都在[同一 SQLite 读事务](https://sqlite.org/lang_transaction.html#read_transactions_versus_write_transactions)中复核身份。若开始读取时管理员凭据已轮换，或设备会话已撤销或过期，旧凭据返回 401。此时即使目录请求带有 `If-None-Match` 也不返回 304 或 ETag。

管理员以 `POST /admin/v1/connections/{node}/{action}` 写入，正文为不超过 4096 字节的 `application/json`。只接受该项当前整数 `revision`，如 `{"revision":0}`。成功返回更新后的单项和递增版本。并发写入、状态不允许或版本不符返回 409，重新读取后核对。未知节点返回 404，字段错误返回 400，过大返回 413，媒体类型错误或重复的 `Content-Type` 返回 415。手动测试在取得连接探测锁后复核管理凭据，已轮换的旧请求返回 401，不向节点发起探测。网络探测在写事务外进行。取得 [SQLite 写锁](https://sqlite.org/lang_transaction.html#deferred_immediate_and_exclusive_transactions)后再次核验管理员、版本和状态。若外发后才轮换凭据，旧请求也返回 401，不能续期或恢复健康。原生节点返回的撤回、版本异常或核验失败仍由系统记录并停派。已移除的能力再次出现须重新审批。首次批准和恢复都要求此时距最近一次成功测试不足 90 秒。等锁期间测试过期返回 409，需重测。应用或目标含管理员、节点或设备凭据时返回 400，覆盖范围和旧版兼容见[配对说明](pairing.md)。

| action | 条件和结果 |
|---|---|
| `add` | 已配置的 `available` 变为 `pending`。缺少配置的 `unconfigured` 不可添加 |
| `test` | 旧 Brew 预设另需 `"confirm_model_probe":true`，仅同意本次可能计费的探测。已添加的连接更新健康记录，保持审批状态。200 只表示测试已记录，须检查 `health` |
| `approve` | 测试有效的 `pending`、`paused` 或 `draining` 变为 `approved`。首次原生批准可传 `"capabilities":["content.collect"]` 等兼容标识数组，空数组只批准连接。省略该字段时 Brew 只批准连接，BeeBox 沿用单项兼容转写审批。恢复时不传此字段 |
| `accept`、`withdraw` | 另带 `capability`，如 `{"revision":5,"capability":"speech.transcribe"}`。批准指定的当前兼容声明或撤回。批准要求连接已批准且测试有效 |
| `resolve` | 仅对 90 秒内复核的版本冲突候选有效，清除原审批并回到 `pending` |
| `drain` | 已批准或暂停的原生连接变为 `draining`，立即停止新派单。排空完仍保持此状态 |
| `pause` | `approved` 变为 `paused` |

设备读取 `GET /v1/capabilities`，响应格式见 [v1 目录](../../contracts/v1/catalog.json)。每次先认证，再列出设备收件目标内的全部可用操作。设备没有收件目标时 `operations` 为空。以下规则针对 `audio.transcribe@1`。已批准、测试有效且受限预设核验通过时，`state` 为 `ready`，返回文件大小限制、目标、字幕选项、数据去向和逐次审批要求。其他已批准情况为 `unavailable`，`reason` 按以下顺序决定。

- `paused` 表示管理员已暂停或正在排空。
- `node_unavailable` 表示健康检查失败、已过期、声明异常、未就绪或已撤回。
- `template_pending` 表示旧只读预设已批准且测试有效，不能用于托管转写。

设备按 `refresh_after_seconds` 建议的 30 秒刷新。按 home、设备、应用和收件目标隔离版本。响应提供 `ETag`、`Vary: Authorization` 和 `Cache-Control: private, no-cache`。按 [RFC 9110 §13.1.2](https://www.rfc-editor.org/rfc/rfc9110.html#section-13.1.2) 对 `If-None-Match` 弱比较，命中返回空正文 304。重复健康成功不影响当前目录。暂停、恢复、撤权后须重新核对目录，禁止改用旧入口提交。

## 连接变更审计

服务在写入连接的同一事务内追加审计记录。审计写入失败时连接变更一同回滚。只有已提交的变更才生成记录，包括结果为 `failed` 的连接测试。被拒绝的管理操作和复核结果未变的重启不会产生管理变更。并发冲突期间另行发现的新声明或拒绝证据按系统事件记录。

受信主机的管理员可只读查询 `home_connection_audit`，按 `event_id` 查看顺序。记录包含 Unix 秒、操作者、节点、动作、变更前后版本和结果。单管理员操作记为 `admin`。自动复核导致状态变化时记为 `system`，相同状态只更新测试时间。首次发现有效预设及之后的预设更换或移除记为 `startup` 的 `preset` 操作，首次登记无前一版本。原生首次批准及单项批准、撤回的 `scope` 保存清单版本、能力标识、主版本和声明摘要。新预设变更的 `scope` 记录 `access_mode`，旧记录保持空值。旧记录里的 `grant_digest` 是以前单项授权的摘要，不再写入。该摘要可能通过枚举猜出，请限制数据库及备份的访问。按 [OWASP 日志脱敏建议](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html#data-to-exclude)，审计不保存正文、地址、凭据、配置指纹和授权标识原文。

## 复跑、部署验收和回退

在仓库根目录运行 `uv run --frozen pytest tests/test_catalog.py tests/test_registry.py tests/test_managed_transcription.py -q`，再运行 `uv run --frozen pytest -q`。本地测试使用临时数据库、回环模拟节点和 HTTPS TestClient。

部署后另用两应用和不同目标的设备执行上述顺序。检查节点未批准时隐藏、批准后已配对设备可见、同身份 304、跨身份 200、暂停后重新获取 200 且不可提交、撤销设备后返回 401。核对 200/304 的缓存头以及旧入口已停用。核对审计版本顺序和影响范围。另在页面刷新未完成时退出，立即重新验证，确认旧响应未替换新会话状态。按转写说明验证暂停和原任务续查，按交付说明验证原样收件的领取。另验暂停后仍可领取已完成的转写稿。

部署后对两个节点分别验证受限与全权凭据的拒绝边界，再逐个切换原生预设。用隔离安装验证声明增加、同版本变化、回退、移除和重现，确认原实例的任务可排空、另一实例不能接收原编号。按设备实际请求顺序核对旧版本拒绝、目录变更和原产物取回。

回退时先排空并核对所有未决任务，保留数据库、原件和结果的一致备份。旧版本不能解释逐项审批和排空状态，回退时移除原生预设，关闭新派单。不要用旧库覆盖新任务。若同时停用整个托管入口，须先完成[配对回退](pairing.md)中的停止审批、等待领取或过期、撤销和复核，再按[独立入口回退](../../deploy/identity.md)核对和停用转发、停止独立进程，保留数据库和原件。勿覆盖已有任务或手工删表。
