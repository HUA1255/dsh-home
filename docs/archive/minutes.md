# 会议纪要

`meeting.minutes@1` 在[独立托管入口](../../deploy/identity.md)接收单个音频文件，复用[单文件转写](transcription.md)，随后将完整的 `transcript.md` 交给 Brew 生成会议摘要。摘要必需，字幕按需。无 Brew、未配置模型、旧节点缺少型号证据或未获外发许可时，设备仍可使用 `audio.transcribe@1`。录音归档见[配置和验收](nas.md)。

## 服务端接入

1. 备份数据库和收件目录，保持单实例运行。按[业务访问模式](node-access.md)和[原生节点登记](catalog.md)独立核实两个节点的受限身份、访问范围和实例编号。禁止使用节点管理凭据，禁止将业务凭据送给应用。审批不覆盖节点之外的其他网关或模型。
2. 管理员在 HTTPS 的 `/manage` 添加、测试并批准原生连接。BeeBox 要求已批准且就绪的 `speech.transcribe@1`。Brew 要求已批准且就绪的 `text.summarize@1`，使用 `brew.summary.v1`，允许文字稿输入、生成 `summary.md`、声明外部文字模型。原生复核只用受限探测和清单，绝不调用可能计费的 Brew 健康页。
3. 升级 Brew 后再开启会议。需要 `GET /v1/capabilities` 成功响应提供唯一的 `X-Brew-Summary-Model` 型号头，且节点在建单和重试时核对该同名请求头。型号仅接受受限 ASCII 标识，最长 128 字符。地址、纯数字端口、常见凭据前缀及重复头均不用于展示和授权。可使用 `deepseek-v4.1-flash` 或 `Org/A:3.0_v1` 形式的型号。视觉型号采用同样的核对规则，搜索写作另需唯一的 `X-Brew-Search-Provider: tavily`。管理员先核实实际提供方为 **OpenCode Go**、出口与型号相符，再批准当前声明。不要在会改写模型头、目的地或身份的代理后使用此操作。[早期清单实现](https://github.com/HUA1255/brew/blob/e1a7b54/brew/api/capabilities.py)没有型号头，不能开启会议。旧版 home 无法替代节点侧对型号和出口的核验。
4. 节点和能力批准后，已配对设备的目录里会出现 `meeting.minutes`，列出材料、目的地及交付，不需要单独授权。

运行受理时记录模板版本、数据去向和型号。节点升级或换模型后自动沿用批准，尚未派发的步骤使用当前型号。

## 设备端顺序

调用参数和错误处理参照[转写调用顺序](transcription.md#设备调用)。使用同一设备当前 Bearer 和同一 HTTPS 入口。不要把管理员凭据写入设备。

1. 在 `GET /v1/capabilities` 找 `meeting.minutes`，核对主版本 1、目标、大小限制、`offer_revision` 和 `data_use`。未授权或不满足前提时该项隐藏。
2. `POST /v1/plans` 的 `input` 为音频的 `kind`、`format`、`bytes`、`sha256`。按转写示例传 `options.subtitles`，将操作改为 `meeting.minutes` 并使用它自己的版本。展示本次文件、完整的 `disclosures`、`outputs`、目标和保留策略。音频送家庭语音服务，整份文字稿（含时间、正文及可能的说话人标记）经 Brew 送 `OpenCode Go / <已审核型号>`，摘要请求不含音频、原文件路径或字幕。若用户不同意，停止本次提交。仅希望转写时另选相应操作，重新试算。
3. 明确确认后在 300 秒内向 `POST /v1/plans/{plan_id}/confirm` 发送 `{"approved":true,"plan_digest":"<原值>"}`。按[原样收件上传](inbox.md)调用 `POST /v1/files`，再将输入替换为返回的 `{"file_id":"…"}`，加原计划号及独立的提交请求号，调用 `POST /v1/runs`。同号同参数恢复原运行，变化返回 409。响应丢失先用原号查 `GET /v1/files?request_id=…` 或 `GET /v1/runs?request_id=…`。
4. 按 `poll_after_seconds` 查 `GET /v1/runs/{run_id}`。进度增加 `step`，取值 `transcription` 或 `summary`。进入摘要步骤时递增 `attempt`。只有 `failed` 且 `retryable=true` 时，向 `POST /v1/runs/{run_id}/retry` 发送当前 `{"attempt":2}`（示例值）。只重试失败步骤，复核原任务可重试后才发出请求。取消沿用转写入口，仅阻止后续处理，状态为 `cancelled`。迟到的编号只留作记录，重启不补发。
5. 摘要未完成时，原应用的原安装保有原目标权限即可通过 `GET /v1/runs/{run_id}/transcript` 独立取回已核验的文字稿，类型 `text/markdown`，校验 `Content-Length` 和 `X-Content-SHA256`（小写十六进制）。此下载不生成完整清单或回执。应保留本地手改，存在差异先展示并由用户决定。
6. `succeeded` 后按[交付说明](delivery.md)获取清单、下载、校验、保存并复读，再向各自目标确认。必需的 `transcript.md` 和 `summary.md` 均为 UTF-8 的 `text/markdown`。可选 `subtitles.srt` 为 `application/x-subrip`，仅请求而未取到时列入 `missing`。来源为 `{"kind":"audio.file","file_id":"<原上传编号>"}`。与[离线样例](../../contracts/v1/run.json)的区别是本模板不承诺交付音频原件，发送端须保留原文件，home 沿用手动移除及现有保留政策。结果没有领取期限。通知失败不改变计算、交付或入库状态。管理员再交付时，原目标和新目标均需具备此应用当前的会议授权。

## 服务端恢复与回退

- home 先持久化运行与原快照，再在每次写入节点前落盘派发意图。保留转写号与摘要号。按 [Brew 任务格式](https://github.com/HUA1255/brew/blob/e1a7b54/brew/api/jobs.py)向 `POST /v1/jobs` 传 `{"kind":"summary","type":"会议","materials":[{"kind":"transcript","content":"…"}]}`，成功受理要求 201。按原号查询 `GET /v1/jobs/{id}` 和 `GET /v1/jobs/{id}/result`，失败重试为 `POST /v1/jobs/{id}/retry`。两种写请求均附节点当前声明的型号头。
- 已有摘要号时，只读恢复核对原实例、访问模式、业务身份和任务号。权限或清单复核遇到 408、429、500、502、503、504 时，按 1、2、4、8 秒退避，重新核实后仅查询原号。持续失败、身份异常或业务访问被拒时停在 `waiting / node_unverified`，恢复后自动继续，不转投其他节点。
- 断线、型号被拒和结果不可用见[出错后的处理](delivery.md#出错后的处理)。摘要失败时可先取回文字稿。不要向旧队列投递或手改数据库。
- 启动时为 `home_transcription_attempts` 增加默认值为 `transcription` 的 `step`，为 `home_inbox_plans` 增加可空 `payload`。保留旧转写与交付。新增 `home_operation_grants`、`home_operation_audit`、`home_operation_runs`、`home_minutes_transcripts` 和 `home_publications`。旧记录不会补派摘要。按原设备和目标领取已有成果。
- 在仓库根目录运行 `uv sync --frozen --offline`、`uv run --frozen --offline pytest -q tests/test_minutes.py tests/test_operations.py tests/test_transcript_delivery.py` 和 `uv run --frozen --offline pytest -q`。使用合成数据验证失败、重启、撤权和不明受理。部署后还须核实真实 Brew 的出口、型号头和拒绝行为，通过明确批准的短录音完成上述调用，核对原号、文件与目标回执，仅保留脱敏证据。
- 回退时先暂停新派单，核对全部已发和待核对记录，保留一致备份。优先保留可读新表的版本，继续使用独立转写。旧版无法分辨摘要步骤，不得让旧版调度器处理含新运行的数据库。
