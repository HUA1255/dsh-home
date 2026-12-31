# 节点配置和旧任务恢复

以下使用未切换的旧 Token 配置。按节点显式选择模式、迁移与核对未清理记录见[节点业务访问](deploy/node-access.md)。

`HOME_ACCESS_KEY`、`HOME_ORIGINALS_DIR` 和 `HOME_DB_PATH` 仍必填。参照[配置模板](deploy/home-service.env.example)，为每个启用的节点同时填写基址与 Token。关闭节点时同时清空两项。只填一项会拒绝启动。更改配置后重启 home。

| 启用的节点 | 旧接口的行为 |
|---|---|
| 无 | 可以查历史记录，下载已保存在 home 的文字稿并确认入库。没有接收新录音的能力。 |
| BeeBox | 可以提交录音和直接转写的视频。旧五步进度中的摘要步骤结束后，`summary`、`summary_type` 都为 `null`，只交付文字稿和字幕。 |
| Brew | 可以提交图文和短文。解析后发现需要转写的视频或混合内容会暂停。 |
| BeeBox、Brew | 沿用原转写、采集、摘要流程。 |

## 调用方如何判断

- `GET /health` 对未配置的节点返回 `{"configured":false,"online":false}`，语音对应 `machines.windows`，内容对应 `machines.brew`。保留已配置时的原字段。未配置 BeeBox 时也不启动 B 站登录检查。
- 缺 BeeBox 时，`POST /recordings`、直达视频的 `POST /links` 和别名 `POST /videos` 返回 `503 BEEBOX_NOT_CONFIGURED`。需要先解析的链接缺 Brew 时仍返回 `503 BREW_NOT_CONFIGURED`。新请求不会保存原件或占用请求编号。已受理的同号同参请求仍可取得原任务。
- 已受理的录音或链接缺少未完成步骤所需节点时，查询和请求重放返回 `processing` 与原步骤，`error_code` 和 `error` 说明缺少的节点。暂停时不能确认入库。恢复原节点配置并重启后自动继续。原来已经失败的任务需要手动重试，缺节点时 `/retry` 返回对应的 503，保留原失败原因。仅剩摘要时无需重新启用 BeeBox。
- 已完成的记录仍可确认入库。缺席节点的任务记录为未清理，按节点保留范围另行核对。尚未复制的图文原图仍需原 Brew 在线。

## 升级与回退

新建录音或链接时，home 在同一事务中记录 `recordings.requires_summary`。之后增加 Brew 不会自动外发纯转写任务的文字稿，移除 Brew 也不会把已要求摘要的任务标为完成。旧协议中的纯转写完成不能作为会议纪要成功的依据。

升级前的数据库没有这列。首次打开时，带解析步骤的任务按启用摘要恢复，摘要步骤为 `failed` 的任务保留手动重试摘要的能力。旧版纯转写也会把摘要步骤从 `pending` 改为 `running`，断电可能让它停在任一状态。没有解析步骤的旧录音或直达视频处于这两种状态时，只继续转写，即使现已配置 Brew 也不会自动发送文字稿。确需摘要时，可在准备好后显式调用 `POST /recordings/{id}/resummarize`。已有的结果保持可读。旧协议无法校验节点实例，恢复前应核实原节点身份和存储，避免将旧任务号交给其他实例。

回退前先暂停提交，记录待办任务和未确认的交付。确认旧任务已排空，尤其要避免旧版本将纯转写文字稿交给新配置的 Brew。恢复原版本及原节点配置，旧版必须同时配置 BeeBox 基址和 Token。新增列允许为空，无需删列或覆盖数据库。用 `GET /health`、原任务查询和文字稿下载核对后再恢复提交。

在仓库根目录运行 `uv run --frozen pytest tests/test_optional_nodes.py` 验证配置、拒绝、重启和迁移，运行 `uv run --frozen pytest` 完整回归。测试使用临时库和 HTTP 替身。部署验收另需使用真实输入，依次提交、查询、下载并确认入库。
