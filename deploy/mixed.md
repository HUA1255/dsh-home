# 托管链接整理

`link.organize@1` 接受一条公众号、X 或小红书链接。先由 Brew 解析，纯图文只采集，纯视频只交给 BeeBox 转写，混合内容并行执行两路。只有选定分支的必需文件都已在 home 核验，收件目标才能领取一份完整结果。不会启动读图、摘要、外发模型或旧队列任务。只配了内容节点时仍可独立启用[图文保存](article.md)。

## 开启和批准

1. 备份数据库和收件目录。使用单进程[独立 HTTPS 入口](identity.md)、[设备配对](pairing.md)及[原生节点登记](catalog.md)，只用受限业务身份。按[节点访问模式](node-access.md)单独验收实例、访问范围和管理隔离。
2. 核准同一个 Brew 上的 `link.resolve` 和 `content.collect`，以及指定 BeeBox 的 `speech.transcribe`。后者必须接受 `media.direct`，仅能处理文件的节点不提供该操作。确认家庭语音服务可以按来源下载媒体、在本地转写，管理员已核对站点和节点出口。只接受 X 的 `video.twimg.com` 和小红书的 `*.xhscdn.com` 媒体地址。其他来源暂停核对。媒体重定向及目标限制由 [BeeBox 直接媒体下载器](https://github.com/HUA1255/beebox/blob/b9229af/backend/services/direct_media.py)执行。
3. 按[操作审批接口](minutes.md#服务端接入与授权)读取 `GET /admin/v1/operations`。核对本站可用平台、材料和目的地，使用 `link.organize` 自己的 `offer_digest` 向 `POST /admin/v1/operations/grant` 提交应用和目标授权。此授权不继承、不授予独立图文或单文件转写操作。连接、身份、能力、应用授权或方案改变时重新核准。

小红书视频或混合笔记要求 Brew 的 `/v1/resolve` 在响应顶层提供实际选中笔记的 `note_id`。首次解析、临时媒体刷新、图文派单前（含重启续派、原号重试和原图过期重采）均核对该值、展开页作品号和提交页作品号。短链以展开页为准，刷新不能变更作品。缺少该证据的旧版响应及旧记录停止新派发和封存，显示 `waiting/node_unverified`。

## 试算、提交与查询

按[图文保存的设备调用](article.md#设备调用)读取 `GET /v1/capabilities`，核对目标和 `input.platforms`。向 `POST /v1/plans` 提交如下结构，使用实际批准的链接、目标和修订。

```json
{
  "operation":"link.organize", "major":1, "offer_revision":"<本操作修订>",
  "delivery_target":"work",
  "input":{"kind":"link.url","url":"https://x.com/example/status/20"},
  "options":{}
}
```

- 展示计划原始链接、目标、保留期、按内容类型交付的文件和两项 `disclosures`。第一项为 `link.url` 与已批准站点。第二项为 `media.direct` 与“家庭语音服务（媒体下载与本地转写）”，有视频时将使用临时媒体地址、作品页、平台及可用的标题和作者。若用户未同意完整范围，停止提交。
- 确认时 `POST /v1/plans/{plan_id}/confirm` 传 `{"plan_digest":"<原摘要>","approved":true}`。无需上传文件。将原试算请求加上 `plan_id` 和持久化的独立 `request_id` 后提交 `POST /v1/runs`。响应丢失按原号查询 `GET /v1/runs?request_id=…`。
- 按 `poll_after_seconds` 续查 `GET /v1/runs/{run_id}`。解析时 `step=resolve`、`branches={}`。解析成功后 `branches.article` 和 `branches.video` 分别有 `status`、`step`、`attempt`、`retryable` 和可选 `reason`。图文依次为 `collect`、`images`，视频为 `transcription`，媒体重解析时为 `refresh`。无需执行的一支为 `skipped`，原因为 `no_video` 或 `no_article`。另一分支仍在执行时继续轮询，即使已看到某一支失败。整单成功时 `step=complete`。
- 仅当顶层 `status=failed` 且 `retryable=true`，向 `POST /v1/runs/{run_id}/retry` 提交当前**顶层**尝试号，例如 `{"attempt":4}`。只重试失败步骤，旧尝试号返回 409。任一分支被取消后，即使另一支失败且可重试，整单也不能重试。临时读取故障按 1、2、4、8 秒退避后可手动续查。原图过期处理沿用[图文恢复规则](article.md#故障处理与回退)。视频任务明确返回可重试的下载网络错误或超时后，自动重解析一次原提交，平台、作品编号和类型一致才用新媒体发起新任务。再次失败需显式重试。旧任务保留，不删除或跨实例续查。
- 受理不明进入 `waiting/submission_unknown`，来源或节点不符进入 `waiting/node_unverified`，授权失效进入 `waiting/approval_required`。核对原任务，不换号重发。取消用无正文的 `POST /v1/runs/{run_id}/cancel`。已发任务仍可能在远端运行，即使多次轮询超时已进入 `failed/read_interrupted`，取消时也会记录 `waiting/remote_cancel_unavailable` 并停止封存。
- 若语音任务及结果的来源、编号和成功状态吻合，但全文为空串、片段和段落均为空数组，且 Markdown 只有标题、字幕为空，显示 `failed/no_speech` 和 `retryable=false`。提示“未识别到语音，请另选来源”。保留已核验的图文，不交付残缺版本，不自动重试。来源或导出矛盾仍按 `waiting/node_unverified` 核对。
- 重新解析媒体时，已知原站访问限制为 `failed/site_restricted`，不会撤销 Brew 业务授权。其他 401 或 403 进入 `waiting/approval_required`，核对节点授权后再使用。
- 写入语音副本和封存完整成果前分别检查容量。写满或存储不可用时显示 `insufficient_storage` 或 `storage_unavailable`，从 5 秒开始退避，最长 300 秒。检查收件目录及数据库所在磁盘，勿删除唯一副本。封存失败后重启会用已保存的图文和语音副本继续，不重新派单。

语音状态、结果、文字稿和字幕每次读取前都核对实例及分支状态，实例变化时停止后续读取。更换默认语音节点请按[切换排空步骤](catalog.md#更换默认语音实例时继续排空)操作。在途和待核对数量包含每个视频分支的当前尝试。只有已获编号且仍在运行的任务才可通过匹配原实例与原配置的排空槽续查。排空槽禁止建单和重试。

## B11 领取核对

按[交付协议](delivery.md)在七天内读 `GET /v1/runs/{run_id}/result`，核对运行、目标和版本，再按产物编号下载、复读并比对类型、字节数和 SHA-256。固定的计划 `outputs` 只有 `source.json`。实际角色还取决于来源。

| 来源字段 `content_kind` | 必需文件 | 缺项规则 |
|---|---|---|
| `article`、`post`、`image` | `source.json`、`article.md` 及全部原图 | 无 |
| `video` | `source.json`、`transcript.md` | 无合格字幕时 `missing=["subtitles.srt"]` |
| `mixed` | `source.json`、`article.md`、全部原图、`transcript.md` | 同视频 |

1. `source.json` 是 UTF-8 的 `application/json`，解析后应与清单 `source` 完全一致。沿用[图文来源及文件名规范](article.md#来源产物和回执)，核对 `kind=link.url`、原提交 `url`、`platform`、首次解析 `canonical_url`、`work_id`、`title`、`author`、`image_count`，另要求 `verified=true`。只有小红书分享短链可从展开后的页面确定作品编号。公众号 `work_id` 为 null。
2. `collection_url` 为实际采集依据。公众号用原提交，其他图文用首次解析页，纯视频为 null。图片角色从 `image-0001.jpg` 等连续编号，逐一核对引用及类型。混合内容至少一张，纯视频为零。不得按上游路径写文件。
3. 视频与混合的 `media_work_id` 等于非空 `work_id`，其他类型为 null。home 核对每次 [BeeBox 任务与结果](https://github.com/HUA1255/beebox/blob/b9229af/backend/v1/jobs.py)的编号、直链、平台和作品页。媒体直链和内部任务号仅在 home 留证。文字稿和可选字幕类型、内容核验同[文件转写](transcription.md)。有字幕必须提供 `subtitles.srt`，不得同时列缺项。
4. 按一条素材导入。任何必需文件缺失、身份矛盾或手改冲突都应停止确认。成功复读后按原 `delivery_id`、`target`、`manifest_version` 回执，丢响应仅补发同一回执。

## 验证和回退

在仓库根目录执行 `uv sync --frozen --offline` 和 `uv run --offline --frozen pytest -q tests/test_mixed.py`，再跑 `uv run --offline --frozen pytest -q`。部署后仍需用批准的公开链接按上述顺序核对三类输入、短链、原图、任务恢复、同一版本领取与回执。故障注入只用隔离环境。

暂停提交并撤销本操作授权，核对未完成分支和回执，备份数据库及未领成果。保留 `home_article_*`、`home_link_video`、审批、交付和原始副本。库含受限临时地址，禁止直接导出到日志或客户端。旧版图文调度器不识别混合运行，切换前须排空或隔离全部新运行，禁止让旧进程直接接管该库或把任务重投到旧队列。
