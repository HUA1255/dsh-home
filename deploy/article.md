# 托管图文保存

`article.save@1` 只需一个原生 Brew。支持公众号单篇文章、X 单帖和长文、小红书图文及其分享短链。解析后如有视频或混合内容，本操作以 `unsupported_kind` 结束，不提交转写或旧任务。实况图只承诺静态原图。应用不接触上游下载地址、密钥、节点或模型接口。

## 部署与授权

1. 在[独立 HTTPS 入口](identity.md)确认设备已[配对](pairing.md)，核对主机、版本、目标和访问模式。备份数据库和收件目录，运行单个托管进程。按[节点访问模式](node-access.md)与[连接登记](catalog.md)核准原生 Brew。默认仅用独立业务令牌。免令牌需另行显式启用并完成来源与管理隔离验收。
2. 批准同一实例的 `link.resolve` 与 `content.collect`。实际支持的平台取两份原生声明的交集。只接受内置站点及单篇链接，不支持带端口、用户信息、分享文案或嵌套网址的输入。页面参数中的非 ASCII 字符需按 URL 规则编码。
3. 读图可选。只有同一采集实例还批准并就绪的 `image.read`，同时清单具备合规的 `X-Brew-Vision-Model`，才展示该选项。旧节点或未声明型号时仅可保存图文。业务写入前重新探测实例、模式、能力与批准代次。模型任务建单和重试均指定原型号。仅视觉就绪状态变为不可用时，仍按原有完整授权开放纯采集，目录修订变化且隐藏读图。未选读图的已受理任务可继续。已选读图的任务在下一次派发前停派，不自动降级。节点身份、静态声明、型号或审核代次不符时不能沿用完整授权。
4. 管理员通过操作授权页或 `GET /admin/v1/operations` 核实 `article.save` 的平台、目的地与型号。向 `POST /admin/v1/operations/grant` 提交 `revision`、`operation`、`app`、`target` 和对应 `offer_digest`。每个应用、操作、目标独立授权。撤销调用同组 `/revoke`，可省摘要。改模或能力、权限变更后，需重新核准能力和操作，旧批准不能继续派单。

## 设备调用

使用设备会话与[收件协议](inbox.md)的鉴权、JSON 限制和幂等规则。请求正文最多 4096 字节。首选从 `GET /v1/capabilities` 读取本设备获准的目标、操作版本和 `input.platforms`。试算调用 `POST /v1/plans`，例如下列合成请求。

```json
{
  "operation": "article.save",
  "major": 1,
  "offer_revision": "<本设备当前操作修订>",
  "delivery_target": "work",
  "input": {"kind": "link.url", "url": "https://mp.weixin.qq.com/s/example"},
  "options": {}
}
```

默认不读图。目录提供 `read_images` 时可选择 `{"read_images":true}`，只接受布尔值。试算的 `disclosures` 包含 `link.url` 和批准站点，选中读图时另外列出 `images` 和 `OpenCode Go / 型号`。展示实际材料、目的地、保留期、目标与输出。固定必需文件为 `article.md`，全部原图按采集结果逐张交付。读图可能缺项。

按[会议说明](minutes.md)核对计划后，通过 `POST /v1/plans/{plan_id}/confirm` 提交 `{"approved":true,"plan_digest":"<计划摘要>"}`。无需上传。在原试算请求中加入 `plan_id` 和持久化的 `request_id`，调用 `POST /v1/runs`。响应不明时仅按原号查询 `GET /v1/runs?request_id=…`，勿另建请求或切换旧协议。按 `poll_after_seconds` 查询 `GET /v1/runs/{run_id}`，使用最新的 `step`、`attempt`、`status`、`reason` 和 `retryable`。

## 来源、产物和回执

`succeeded` 后按[交付协议](delivery.md)读取清单、下载、复读校验并回执。领取窗口从封存起 7 天，确认和到期不删除原件。按角色匹配，勿依赖清单顺序。原设备和管理员明确再交付的设备按各自目标验收。

- `source` 含 `kind=link.url`、原提交 `url`、`platform`、解析的 `canonical_url`、`work_id`、`title`、`author` 和整数 `image_count`。X 和小红书按作品编号关联，只有指定小红书短链允许提交页缺编号。公众号 `work_id` 为 null，原链接用于采集，核对解析与采集的规范页、正文和图片列表。不要把展示地址当实际提交地址。
- `article.md` 是 UTF-8 的 `text/markdown`。同目录配图引用形如 `![](image-0001.jpg)`。从 1 到 `image_count` 连续编号，四位补零。扩展名 jpg、png、webp、gif 分别对应 `image/jpeg`、`image/png`、`image/webp`、`image/gif`。每张原图必须存在且核验通过，禁止从原站补图。按 [Brew 的采集顺序和文件记录](https://github.com/HUA1255/brew/blob/a9f744f/brew/collect.py)核对文件编号、顺序、节点相对路径、媒体类型、长度、文件标识字节及 SHA-256。只按固定业务路径读取已绑定任务内的文件，不跟随跳转。当前单图最多 32 MiB、合计 128 MiB、最多 256 张，其他格式或核验不通过时不作完整交付。文件标识检查不代替完整图片解码。
- 若选择读图且有图片，按原任务号和图片编号列表发给同一实例。每项核对原图编号和顺序。成功项汇总在 `ocr.txt`（`text/plain`），标题沿用原图序号。失败项用 `missing` 中的 `ocr-0002.txt` 等标出，全部失败另列 `ocr.txt`。这些逐图名称仅表示缺项。运行原因 `images_unread` 表示部分或全部未读出。没有图片时跳过，缺项为空。

## 故障处理与回退

- 步骤依次为 `resolve`、`collect`、`images`，按需进入 `read_images`。只有 `failed` 且 `retryable=true` 时，才可由原设备向 `POST /v1/runs/{run_id}/retry` 提交当前 `{"attempt":3}` 等尝试号。过时尝试返回 409。已知任务先按原号确认可重试，重试不会重跑成功步骤。只读临时错误按 1、2、4、8 秒退避，图片仅补缺项。
- [Brew 解析](https://github.com/HUA1255/brew/blob/aa3af37/brew/xposts.py)明确返回 403、阶段为 `resolve` 且错误码为 `X_PROTECTED`、`X_SUSPENDED` 或 [`WECHAT_BLOCKED`](https://github.com/HUA1255/brew/blob/aa3af37/brew/wechat.py) 时，标记 `failed/site_restricted`，不重试，保留节点授权。其他 403 和 401 按业务身份拒绝处理。
- 下载前和落盘前分别按单张图片字节数核算，封存前按正文、全部原图和读图结果的实际字节总数核算。沿用[收件预留](inbox.md#存储验证和回退)。空间不足为 `insufficient_storage`，其他存储故障为 `storage_unavailable`。保留已核验副本，5 秒后重查，间隔逐次加倍，最长 5 分钟。恢复后只补缺图或按原号取回结果再封存。若连状态都无法写入，可能只看到上次进度，按日志核对存储。不要删除唯一副本或换号重提。
- 缺少必要原图且节点明确报告任务或文件已失效时，返回 `collection_expired`。明确重试将使用已核对的采集依据新建采集任务，整组图片从新任务复制。旧副本按采集编号隔离。若已完成复制、仅在读图阶段发现过期，使用本地副本交付并注明读图缺项。[Brew 可能仅清理文件](https://github.com/HUA1255/brew/blob/aa3af37/brew/retention.py)，采集记录仍然成功。首次读图建单若收到 [422、`validation`、`INVALID_REQUEST`](https://github.com/HUA1255/brew/blob/aa3af37/brew/api/jobs.py)，先向原实例查询 `GET /v1/jobs/{采集编号}/files`，仅在明确过期或文件清单为空时交付本地副本。不重发模型请求，清单不符则暂停核对。
- 收到 412 或 `DESTINATION_MISMATCH` 时，原视觉审批回到待核准，运行进入 `waiting/approval_required`。来源、实例或内容不符进入 `waiting/node_unverified`。建单或重试已发但受理不明进入 `waiting/submission_unknown`。以上均不得自动重发。取消调用 `POST /v1/runs/{run_id}/cancel`，无正文。若远程仍可能在处理，包括原任务轮询多次超时进入 `failed/read_interrupted` 后取消，将记录 `waiting/remote_cancel_unavailable`，后续不发布成果。业务身份不能撤回已发请求或删除节点文件。
- 在仓库根目录执行 `uv sync --frozen --offline`、`uv run --frozen --offline pytest -q tests/test_article.py` 与 `uv run --frozen --offline pytest -q`。部署后仍须用批准的公开输入按以上调用顺序验证无模型图文、无图、可选读图、实际离线开图、回执重放和撤权。故障注入仅用隔离环境。
- 回退前暂停提交、核对未完成运行和回执、撤销该操作授权，保留数据库与副本备份。新增表为 `home_article_runs`、`home_article_steps`、`home_article_images`。已发布成果沿用统一交付存储，未发布副本需保留待核对。旧版不识别新操作，隔离新运行后再切换，不删表、不恢复过时备份、不向旧任务队列重投。
