# Home 与客户端的离线契约 v1

这里的 JSON 是合成样例。客户端可以固定到本仓库的具体提交，按同一批请求和响应验证兼容性。样例展示部分场景，实际启用条件和请求格式以[接口文档](../../README.md#http-接口)为准。

在仓库根目录运行[参考测试](../../tests/test_managed_contract.py)，只使用 Python 3.12 标准库。测试重放配对、受理和交付，不能代替实际 HTTP 服务与持久化验证。

```sh
python3 -m unittest tests.test_managed_contract -v
```

## 读样例

`request.as` 表示传输层已验证的身份或出示的证明代号，不能由业务正文指定。所有代号仅用于比对。同一场景中的 `beer` 指已配对的应用安装，`other` 是另一应用。配对场景间重置状态，`elapsed_seconds` 是相对申请时间。上传与下载用 `bytes_utf8` 表达合成字节，便于逐字节复算长度和 SHA-256。真实上传应传流，样例不测试音频解码。

| 文件 | 调用与预期 |
|---|---|
| [nodes.json](nodes.json) | 两个节点各自的 `GET /v1/capabilities` 响应节选。home 只取本例会议模板需要且兼容、就绪的语音和摘要候选项。读图未就绪不阻断摘要。节点维护自己的完整样例，版本值不代表部署现状。 |
| [catalog.json](catalog.json) | home 同路径返回当前应用目录。Beer 可执行会议纪要，命中同身份缓存返回 304。另一应用带相同 ETag 仍得空目录。暂停后 ETag 改变，旧动作失效。 |
| [pairing.json](pairing.json) | 按 `scenarios` 引用的顺序重放 `exchanges`。核对码不能代替申请证明，普通应用不能批准，拒绝、到期、重复领取均不签发。撤销后拒绝旧凭证访问。 |
| [run.json](run.json) | 从计划、上传到提交、查询、下载和确认。每个对象是一对请求和响应。重放、冲突、受理未知和权限错误按下述分支单独验证。 |
| [nas.json](nas.json) | 启用[录音归档](../../docs/archive/nas.md)后，两种操作的目录 `data_use`、计划 `disclosures` 以及 `POST /v1/files` 归档失败的 503 响应。字段节选由[归档测试](../../tests/test_nas.py)核对。 |
| [operations.json](operations.json) | [视频转写](../../docs/archive/video.md)和[独立摘要](../../docs/archive/summary.md)的目录声明，由对应测试核对。 |
| [history.json](history.json) | [只读历史](../../deploy/upgrade.md#只读历史)的列表和详情响应。访问须持已配对设备的有效会话。使用[历史测试](../../tests/test_history.py)核对合成旧库、本地文件和 WebDAV。 |

## 兼容与恢复

- 文档类型分别为 `node.manifest` 和 `app.catalog`。协议及能力或操作主版本只认 1。互换类型、身份不符、未知主版本、缺必需字段均不得执行。拒绝访问、离线、损坏目录都暂停相应入口，不尝试旧接口或直连节点。
- 节点 `instance_id` 区分安装，`product_version` 表示产品版本。静态声明变化递增 `revision`，单项 `ready` 变化不递增。节点就绪仍需管理员批准，已配对设备即可使用。目录缓存按 home 实例及调用者隔离，操作按 `offer_revision` 固定本次范围。
- `plan` 只送元数据。披露、目标和版本核对并获批后才允许 `upload`，上传和 `submit` 分别有稳定请求号。按调用者和请求号查重，同意图返回原运行，改参数报 409 `REQUEST_CONFLICT`。断线或受理未知先用 `lookup` 核对。明确未受理且可重试的 `busy` 可退避，`expired` 须重新试算。跨应用查询无记录，按运行、结果和产物编号越权访问均被拒绝。
- `progress` 成功后取 `result`。本例额外承诺保留原件，文字稿、纪要、原件均须完整。可选字幕缺失列在 `missing`。缺原件、校验值不符、来源错误或旧清单缺版本均不生成回执。
- 运行状态另有五个可选的展示字段，节点没给或认不出时不返回，不能用来判断任务状态：
  - `stage` 和 `progress`：节点回报的阶段名和 0–1 的进度，只在 `running` 时返回。同一次尝试内进度只增不减，重试后重新计。混合链接的每条分支各有一份。
  - `title`、`part`、`part_title`：链接内容的标题、分集号和分集名。读到后一直保留，包括失败和取消之后。
- `deliveries` 假设原目标之外另经授权向 archive 再交付一次。两个目标各有交付编号，各自确认。回执绑定交付编号、目标和清单版本，重复请求返回同一回执。旧 `/stored` 不能确认新任务。测试将本地写入与复读成功作为发出回执的前提。两个目标都确认且另有可靠副本后，才具备释放当前副本的必要条件，实际清理仍受保留策略约束。

## 每日短文

`/v1/daily-essay` 按设备保存定时设置，由[每日短文测试](../../tests/test_daily_essay.py)核对。

- `POST {"enabled": true, "target": "work", "timezone": "Asia/Shanghai"}` 打开，`POST {"enabled": false}` 关闭，都返回 `{"enabled": …}`。打开即同意以后每天的任务，不再逐次试算和确认。
- 打开后，home 每天在该时区 4 点建一次 `research.essay` 任务，写作方向留空，避重标题取自该设备近 60 天的短文。4 点后打开的从第二天开始。当天已提交过短文就跳过。到点时 home 未运行或内容节点未就绪，当天恢复后补上。
- `GET` 返回 `{"enabled": …, "runs": [{"run_id", "date", "target", "accepted_at"}]}`，只列本设备近 60 天的自动任务，`date` 是该时区的日期。进度、重试和交付与手动提交的任务相同，没有请求号。
- 设备撤销后不再建新任务。

## 请求编号的归属

运行请求号以服务端验证的设备和应用为准。并发同号只受理一次，参数相同返回原运行，参数改变报 409。通过 `GET /v1/runs?request_id=…` 只查该安装自己的运行。旧链接提交表原样保留，不参与托管查询和写入。旧接口不再提供请求号查询，也不能用旧密钥访问托管任务。

实际调用见[原样收件](../../docs/archive/inbox.md)、[录音原件归档](../../docs/archive/nas.md)和[交付](../../docs/archive/delivery.md)。录音归档的数据去向需随部署配置核对。离线运行样例只用于验证协议，不代表当前实例开放的功能。
