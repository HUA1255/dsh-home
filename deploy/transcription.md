# 独立托管的单文件转写

仅供[独立 HTTPS 入口](identity.md)的单进程服务使用。旧入口已退役，原录音只接受[历史读取](upgrade.md#只读历史)。新录音归档见[配置和验收](nas.md)。首个模板为 `audio.transcribe@1`，不依赖 Brew，不生成摘要。成功表示 home 已封存文字稿与交付清单。按[交付说明](delivery.md)下载、核验、确认和查看通知结果。转写不会交付音频原件。请保留发送端原件。

## 配置和审批

以下为默认 Token 流程。显式 Local 或 Trusted Network 通过[节点访问模式](node-access.md)单独启用，省略业务令牌。`GET /v1/models` 此时须返回 401、`AUTH_REQUIRED` 和 `stage=auth`，其余实例核验与范围审批照常执行。

1. 先备份数据库和收件目录。核对目标主机、服务身份、加密传输与访问范围。使用支持[独立业务令牌](https://github.com/HUA1255/beebox/blob/ac4b983/docs/access-control.md)和[实例清单](https://github.com/HUA1255/beebox/blob/ac4b983/backend/v1/health.py)的 BeeBox。节点侧由管理员另行配置不同的管理令牌和高熵业务令牌。业务令牌仍可访问该实例的全部业务数据，只交给可信的 home。不要给托管进程提供节点管理员凭据。
2. 在受保护的托管进程环境中指定固定的 `HOME_BEEBOX_BASE_URL`、经独立核对的 `HOME_BEEBOX_INSTANCE_ID`（节点清单的 `instance_id`）和 `HOME_BEEBOX_BUSINESS_TOKEN`（仅节点的 `BEEBOX_BUSINESS_TOKEN`）。勿将令牌写进参数、普通配置、日志、地址或应用。不能把节点自报的编号作为唯一信任依据。实例号只允许字母、数字、下划线和连字符，最长 128。保持地址和凭据一一对应，不使用会在不同实例间切换的负载均衡或代理。优先 HTTPS，HTTP 限已核实的加密专网或回环。
3. 任一新变量存在即要求两者齐备，`HOME_BEEBOX_BUSINESS_TOKEN`、可选的[只读排空](catalog.md)凭据 `HOME_BEEBOX_DRAIN_BUSINESS_TOKEN`、`HOME_BEEBOX_TOKEN`、`HOME_BREW_TOKEN`、`HOME_BREW_BUSINESS_TOKEN` 必须各不相同。独立入口在首次探测前禁用令牌重复的预设，即使另一项没有配置地址。独立入口不借用旧 `HOME_BEEBOX_TOKEN` 派单。只有旧配置时仍为只读预设。改地址、实例或令牌后重启会重置连接授权。旧配置的批准不能自动开启派单。
4. 按[连接管理](catalog.md)添加、测试、批准，给应用和目标授权。测试要求健康、队列未暂停，`GET /v1/models` 必须返回 403 和 `AUTH_ADMIN_REQUIRED`，`GET /v1/capabilities` 必须匹配实例和协议。授权和派单还须核对转写绑定、文件输入、产物、节点本地处理、容量和就绪状态。新请求要求最近 90 秒内通过复核，原生连接会自动测试。静态声明按项审批，撤回、异常和排空按[原生登记](catalog.md)处理。网络请求直连，不跟随重定向。节点或应用暂停时不允许新派单，已受理且已知编号的任务仍可在原实例核对。
5. 只启动一个托管进程和一个调度器。不要启动第二个托管副本。启动时给 `home_inbox_plans` 增加 `operation`、`format`、`subtitles`，旧记录默认原样收件。新增 `home_transcription_runs`、`home_transcription_attempts`、`home_transcription_outputs`。受理时在 `home_transcription_runs.grant_epoch` 记录原应用和目标的授权代次。升级前缺少代次的记录不倒填当前授权，可按原任务号继续读取，禁止发起新写入。原件和转写不主动删除，定期检查容量。

## 设备调用

通过同一设备的有效会话调用。使用[原样收件说明](inbox.md)的 JSON 限制、确认、原始流上传、摘要校验、请求号规则及查询方式。转写授权与原样收件授权独立。

1. `GET /v1/capabilities` 选取当前可用的 `audio.transcribe@1`、目标和 `offer_revision`。向 `POST /v1/plans` 提交以下结构，编号及摘要替换成实际值。

   ```json
   {
     "operation": "audio.transcribe", "major": 1, "offer_revision": "<操作版本>",
     "input": {"kind": "audio.file", "format": "wav", "bytes": 12345, "sha256": "<原件摘要>"},
     "options": {"subtitles": true}, "delivery_target": "work"
   }
   ```

   格式以目录的 `input.formats` 为准，当前为 wav、m4a、mp3、flac、ogg、webm、mp4、mov、mkv，与节点按扩展名接收的格式一致。上限取节点声明和 `HOME_MAX_RECORDING_BYTES`（默认 4 GiB）中较小者。格式不符返回 400 `UNSUPPORTED_FORMAT`，超限返回 400 `TOO_LARGE`。仅传类型，不接受路径、文件名、节点或凭据。字幕默认不请求。由节点实际解码，试算不解码或保证音频有效。
2. 核对原件、home、目标、保留政策、外发目的地和输出。明确批准后调用 `POST /v1/plans/{plan_id}/confirm`，上传 `POST /v1/files`。断线先用上传请求号调用 `GET /v1/files?request_id=…` 核对。暂停派单或仅撤销转写提交权限后，原设备和应用仍可在有效会话下查询原目标的上传状态。设备或目标撤权后禁止读取。试算须在 300 秒内确认。上传时限另计，见[原样收件](inbox.md#调用顺序)。上传和新建运行仍要检查当前授权及连接测试有效性。
3. `POST /v1/runs` 把计划输入换成 `{"file_id":"…"}`，加上 `plan_id` 和独立的 `request_id`，其他字段不变。202 返回 `run_id`、`status_url`、`status`、`attempt`、`retryable`。按 `poll_after_seconds` 建议间隔查 `GET /v1/runs/{run_id}`。丢响应先查 `GET /v1/runs?request_id=…`。同设备同号同参数可重放，参数变化返回 409。暂停或只撤销提交授权后，原设备保有原目标时仍能查历史，撤销设备则访问失效。
4. `queued` 和 `running` 由后台接续。派单前写入独立尝试号、稳定步骤请求号和派单意图。在上传、建单或重试前实测原实例并复核当前授权。已受理的运行不受人工测试过期或其他目标变动影响。暂停连接、撤销设备或原目标授权会阻止后续派单，重授原目标也不会恢复原授权代次。上传返回的长度、摘要，任务及结果的来源文件编号都须一致。按原编号获取非空文字稿和按需字幕，产物与成功状态在同一事务提交。按 [BeeBox 的任务结果与导出类型](https://github.com/HUA1255/beebox/blob/ac4b983/backend/v1/jobs.py#L437-L510) 与[导出格式](https://github.com/HUA1255/beebox/blob/ac4b983/backend/services/exports.py#L124-L188) 核验 UTF-8 产物。任务全文、段落和分段都须非空，按顺序拼接后忽略空白须一致。`text/markdown` 还须逐段匹配时间、说话人及完整正文，只有标题、缺段或错稿时进入 `waiting`，原因为 `node_unverified`。可选的 `application/x-subrip` 按分段逐条核对时间轴、说话人和正文，缺失或不符记入 `missing`。已知任务遇到暂时传输错误，或必需的只读请求返回 408、429、500、502、503、504 时，按 1、2、4、8 秒退避重查，仍失败则进入 `waiting`，由[自动续查](delivery.md#自动续查和重新核对)按原任务号恢复，绝不因此重复上传或建单。
5. 仅 `failed` 且 `retryable=true` 时，使用当前尝试号向 `POST /v1/runs/{run_id}/retry` 提交 `{"attempt":1}`。重新核对设备、当前转写授权和原目标，仅在原任务确认可重试后向原编号发一次重试。派单前探测或读取原任务超时仍保留待重试意图，发出重试后超时只查原号。过期尝试号或状态不符返回 409。
6. `POST /v1/runs/{run_id}/cancel` 不带正文，记录 `cancel_requested_at` 并停止本地后续处理。已完成返回 409。上传途中取消可能已有节点副本（`upload_may_have_completed`）。已开始建单或已知任务号时显示 `waiting / remote_cancel_unavailable`，业务令牌无远端取消权，原任务可能继续。禁止用管理令牌补发或删除。
7. `waiting/node_unverified` 会自动续查，也可由设备重新核对，持续出现时再人工检查。没有可靠受理编号时显示 `submission_unknown`，不自动重传、不接受步骤重试。出现 `approval_required` 时核对设备与授权，`node_unverified` 时核对实例、声明、权限、可用性和返回证据。先按原运行及尝试号在受信主机核对，不通过新请求号、旧接口或其他节点补发。不要修改库中运行状态或手工删行。

## 验证和回退

在仓库根目录执行 `uv sync --frozen --offline`，再执行 `uv run --frozen --offline pytest -q tests/test_managed_transcription.py` 和 `uv run --frozen --offline pytest -q`。测试仅用隔离节点和临时数据。部署后仍须以明确批准的短录音验证上述顺序，包括无 Brew、跨设备拒绝、同号重放、重启续查、暂停、撤权、取消和单步重试，保留脱敏证据。不得在生产制造故障或用真实旧任务测试。

回退时先暂停新派单，等待已提交任务核对完毕。保留所有未知受理与取消记录，备份数据库和收件目录。停托管进程，隔离转写数据，移除新预设后按[独立入口说明](identity.md)回退。旧版本不理解转写记录，禁止用旧版托管接口读取含新运行的库或将其当成原样收件。勿以旧备份覆盖新资料。
