# 研究短文与内置模板管理

独立[托管入口](identity.md)提供 `research.essay@1`。只使用原生 Brew 的一项短文能力，不授权独立搜索、网页采集或摘要。兼容入口的 `/essays`、旧表和结束后七天清理规则保持原样。托管调度器只处理新运行，不导入历史，不重新生成已有引用。

## 管理员接入

1. 备份数据库，按[节点登记](catalog.md)核实受限业务身份、实例与网络边界。在管理端测试 Brew 并批准 `research.essay`。按[原生声明](https://github.com/HUA1255/brew/blob/a9f744f/brew/api/capabilities.py)校验 `brew.essay.v1`、搜索阶段以及两者的就绪状态。该版本的旧清单本身不足以启用短文。
2. 必须使用支持 [Brew #57](https://github.com/HUA1255/brew/issues/57) 的服务端。独立核对模型实际出口是 OpenCode Go，检索走 Tavily。能力响应必须同时带唯一有效的 `X-Brew-Summary-Model` 和 `X-Brew-Search-Provider: tavily`。新增任务和原号重试都必须执行相同的条件检查，包括排队后的复核。清单只说明配置就绪，不能证明真实检索成功。不能依赖会重写这些头的代理。
3. 按[操作授权](minutes.md#服务端接入与授权)调用 `GET /admin/v1/operations`，检查短文的披露和交付文件，使用当前 `revision`、`offer_digest`、`operation=research.essay`、`app`、`target` 授权。每个应用和目标单独授予。只有配对安装也获准访问目标时，目录里才会出现该操作。

## 模板发布与回退

管理员通过同一个 HTTPS 管理入口使用管理员 Bearer。版本指服务端内置实现，客户端协议主版本另算。当前每个内置组合操作只提供版本 1，初始发布与现有授权兼容。只有当前代码支持的内置版本可以发布。不能导入脚本、节点地址或其他流程。

- `GET /admin/v1/templates` 返回全局 `revision`、`templates`（每项含 `operation`、`version`、`published`）和最近 100 条成功变更的 `audit`，按修订号递增。发布只允许管理员审阅和授权，设备仍需单独获得操作授权。
- 向 `POST /admin/v1/templates/preview` 发送下例。动作 `withdraw` 撤回发布，`publish` 批准重新发布，`rollback` 恢复该操作上一次变更前的发布状态。回退同样追加新修订。没有可回退记录、同状态重复操作、未知版本或修订冲突均不执行。

  ```json
  {"revision":0,"operation":"research.essay","version":1,"action":"withdraw"}
  ```

- 核对 `before_version`、`after_version`（未发布为 null）和 `impact`。其中 `grants` 为登记授权数，可能包含已失效授权，`unsubmitted_plans` 为尚未到期的未提交计划数，`accepted_runs` 包含历史终态。预览不改配置。确认后将原请求补上返回的 `preview_digest`，发往 `POST /admin/v1/templates/apply`。修订、授权代次或影响数量变化时返回 409，重新预览。本地 `home_template_audit` 保留所有成功变更，含管理员角色、时间、动作、前后版本、影响数量与摘要，不记录输入、凭据或引用正文。
- 撤回后旧计划失效，尚未派发或待重试的写入停止。重新发布、回退都不会恢复旧授权，重新核对并授予。已获节点编号的运行仍按原实例和原号读取，已封存的历史交付按原目标和保留期领取。变更不撤销已经送出的请求。

## Beer 调用顺序

从当前配对身份的 `GET /v1/capabilities` 核对操作、主版本 1、目标和版本摘要。目录输入为 `{"kind":"essay.prompt","max_chars":200}`，选项为 `{"id":"avoid_titles","type":"string_list","max_items":100}`。向 `POST /v1/plans` 发送以下格式，方向可为空字符串，避重标题可以省略，保留空的 `options`。两次请求正文分别不超过 4096 字节，须为后续编号留出空间。只提交用户同意外发的标题。

```json
{"operation":"research.essay","major":1,"offer_revision":"<当前摘要>","delivery_target":"work","input":{"prompt":"野花"},"options":{"avoid_titles":["旧标题"]}}
```

1. 展示方向、避重标题、`disclosures`、目标、文件和保留策略。[Brew](https://github.com/HUA1255/brew/blob/a9f744f/brew/essay.py) 将方向、标题和网页材料送 OpenCode Go 的已批准型号，生成的检索词送 Tavily，并访问搜索结果的公开网站。未同意则停止。明确同意后在 300 秒内向 `POST /v1/plans/{plan_id}/confirm` 发送 `{"approved":true,"plan_digest":"<原值>"}`。
2. 无文件上传。原请求加 `plan_id` 和唯一 `request_id` 提交到 `POST /v1/runs`。断线先按 `GET /v1/runs?request_id=…` 查原运行。同请求号同意图恢复原运行，改变参数冲突。
3. 按 `poll_after_seconds` 查询 `GET /v1/runs/{run_id}`，步骤为 `essay`。只有 `failed` 且 `retryable=true` 才允许向 `POST /v1/runs/{run_id}/retry` 发送当前 `{"attempt":1}`。只有确认远端任务失败且可重试时才调用原号重跑。取消用空正文 `POST /v1/runs/{run_id}/cancel`。本地停止跟进，`cancel_requested_at` 记录首次取消时间（Unix 秒），有原故障时 `previous_reason` 保留该原因。重复取消返回首次记录。已派发但无法确认远端状态时显示 `waiting / remote_cancel_unavailable`，请在原节点核对。
4. 成功后按[交付协议](delivery.md)取清单、下载、校验、落盘、复读和确认。来源为 `{"kind":"essay.prompt"}`。两个必需文件为 `essay.md`（UTF-8 的 text/markdown 原正文，含数字引用）和 `references.json`（application/json，含 `title` 和 `references`）。引用按正文首次出现顺序从 1 编号，保留 [Brew 原字段](https://github.com/HUA1255/brew/blob/a9f744f/brew/api/jobs.py) `n,title,url,site,author,published_at,accessed_at`，作者和发布日期可空。封存前检查完整 `references.json` 的 UTF-8 长度（最多 256 KiB，含标题和 JSON 结构），标题不得全为空白，网址须可解析为 HTTP 或 HTTPS，端口有效，且不含用户信息、空白、控制字符、尖括号或反斜杠。核验失败进入 `waiting / node_unverified`，不截断引用、不重写网址。仅将正文和引用当数据处理，保护本机手改，不执行其中的代码或自动打开链接。自封存起七天可领取，领取过期不表示删除唯一副本。

## 故障与验证

- 每次向 Brew 写入前复核权限并在事务内持久化派单意图。创建和重试均使用审批快照中的两个头。412 或 `failed / DESTINATION_MISMATCH` 使仍匹配的能力审批失效，进入 `waiting / approval_required`。确认目的地后重新核准，旧运行不自动重发。
- 请求可能送达但未可靠记录回执时，停在 `waiting / submission_unknown`，包括重试中断。先人工核对，不能凭旧失败状态补发。查状态和取结果前各自核对原实例和运行状态。实例或结果不符、无有效引用时停在 `waiting / node_unverified`，不发布部分交付。
- 写入意图前的临时探测错误、原号读取的临时错误分别按 1、2、4、8 秒退避。仍失败时显示 `failed / probe_interrupted` 或 `failed / read_interrupted`。前者可手动重试派发前核验，后者手动重试仅续查原号。若续查发现原任务已失败且可重试，再次确认后才允许原号重跑。
- 封存前核对正文和引用总字节数。空间不足或存储异常显示 `insufficient_storage` 或 `storage_unavailable`，从 5 秒开始退避，最长 300 秒。核对收件目录和数据库磁盘。恢复后重新读取原任务并一起封存正文和引用，不重新提交模型任务。
- 在仓库根目录执行 `uv sync --frozen --offline` 及 `uv run --frozen --offline pytest -q tests/test_managed_essay.py tests/test_essays.py tests/test_operations.py`，再运行全量隔离测试。上线须另用批准材料验证真实检索、正文、引用、目标回执和重复请求。只保留脱敏证据。
- 回退优先撤回模板并检查在途运行。回退服务版本前另行撤销相关操作授权，核对原号并备份一致数据库，保留能识别新运行的读取入口。旧版不理解模板撤回、`home_essay_attempts` 和 `home_essay_cancellations`，不能让它在含新运行的库上继续派发。
