# 独立原样收件

这条流程只在[独立托管入口](identity.md)提供。home 在本机保存单个文件，按原设备、应用和目标登记收件。无需配置节点或 NAS。原样收件的 `succeeded` 表示文件已保存，后续按[原件交付说明](delivery.md)下载、核验并确认，不自动写库。[单文件转写](transcription.md)另行授权，共用计划、上传和运行入口，转写输入不进入原件交付清单。**保留发送端原件。**

## 启用与授权

使用原来的 `HOME_DB_PATH`，不加环境变量。启动时在已升级的 SQLite 库中增建 `home_inbox_grants`、`home_inbox_audit`、`home_inbox_plans`，不改旧业务表。数据库和父目录只能由服务账号和受信管理员写入。使用同一本机文件系统，勿在共享盘、可被替换的目录或 Web 根目录部署。

所有请求使用核验过服务身份的 HTTPS 和单个对应角色的 Bearer。关闭访问日志，凭据不能进 URL、请求号或正文。JSON 正文只接受一个 `Content-Type: application/json`，上限 4096 字节。未知字段、路径、文件名、节点地址和调用者自报的身份均不接受。

1. 按[配对说明](pairing.md)给设备批准应用和目标。默认没有原样收件权限，节点连接授权也不授予收件权限。
2. 管理员通过 `GET /admin/v1/inbox` 查看 `{"revision":0,"grants":[]}`。使用当前版本向 `POST /admin/v1/inbox/grant` 提交 `{"revision":0,"app":"beer","target":"work"}`。撤销使用 `POST /admin/v1/inbox/revoke` 和最新版本。成功返回递增版本和完整列表，409 时先重新读取。管理变更与审计同事务提交，审计记录角色、动作、时间、版本和范围摘要。入口目前只提供 API。
3. 授权覆盖该应用所有已获该目标的安装，包括未来配对的设备。每个安装只可核对自己的上传和运行。设备用 `GET /v1/capabilities` 查找 `inbox.store@1` 和可选目标。看不到操作时停止。撤权或改变可用目的地后重新读取目录。已收件的记录按原安装及当前目标权限查询，撤销设备后管理员可在配对管理页核对运行。

## 调用顺序

下面的编号、版本均为占位符，实际取自响应。用 `original` 的 8 个 UTF-8 字节举例。可运行的合成调用见[测试](../tests/test_inbox.py)。

1. `POST /v1/plans` 只发元数据。输入 1 至 524288000 字节，SHA-256 为 64 位小写十六进制。每设备最多 64 份有效未收件计划。

   ```json
   {
     "operation": "inbox.store",
     "major": 1,
     "offer_revision": "<目录返回的版本>",
     "input": {"kind":"file","bytes":8,"sha256":"0682c5f2076f099c34cfdd15a9e063849ed437a49677e6fcc5b4198c76575be5"},
     "options": {},
     "delivery_target": "work"
   }
   ```

2. 200 返回以上字段和 `plan_id`、`plan_digest`、`outputs: ["original"]`、`disclosures: [{"material":"file","destination":"home 本机收件箱"}]`、`expires_in_seconds: 300`、`retention: "until_manual_removal"`。向用户展示所选原件、核对过的 home 实例、目的地、目标、期限与保存策略。**只有获得用户或宿主本次明确批准后**，才可向 `POST /v1/plans/{plan_id}/confirm` 提交 `{"approved":true,"plan_digest":"<原样返回计划摘要>"}`。确认成功返回 `{"state":"confirmed"}`。此确认是设备对审批结果的声明，服务端无法代替宿主验证用户操作。单有计划编号无法上传。确认不延长有效期。

   响应中的 `upload_seconds` 是开始上传后的时限，为 300 秒加上按每秒 1 MiB 计算的时间，不占用确认有效期。收件完成后重新留出 300 秒用于提交。传输期间会话到期不影响本次上传，但设备撤销、目标或操作撤权会立即中断。
3. `POST /v1/files` 用单个 `Content-Type: application/octet-stream`、`X-Plan-Id`、`X-Request-Id`，正文为原始字节流。上传与运行分别生成稳定的随机请求号，格式均为 `[A-Za-z0-9_-]{1,128}`。201 返回 `{"file_id":"…"}`。断线后先 `GET /v1/files?request_id=…`。返回 `files` 数组，空数组表示当前未查到，`{"status":"uploading"}` 等待核对，`{"status":"expired"}` 重新试算，`{"file_id":"…"}` 可在有效期内提交。上传开始后，断线或写入失败会释放暂存空间，原请求号仍绑定原计划。无结果且计划仍有效时，按原计划、原号重传整份文件。首次上传超出计划大小返回 413。上传成功后，在有效期内按原计划、原号重传相同内容会返回原 `file_id`。重传内容或长度改变、换计划复用原号或同一计划换号均返回 409 `REQUEST_CONFLICT`。重新试算后使用新号。进程异常终止可能一直显示上传中，直到计划过期。
4. `POST /v1/runs` 使用试算的操作、主版本、授权版本、目标和空选项。把 `input` 换为 `{"file_id":"…"}`，再加 `plan_id` 和单独的 `request_id`。计划必须在提交时仍有效。202 返回 `{"run_id":"…","status":"succeeded","status_url":"/v1/runs/…"}`。丢回执先用 `GET /v1/runs?request_id=…` 查 `runs` 数组，或按 `status_url` 查询。已受理的相同请求在计划过期后仍可恢复原回执。同一计划只能绑定一次上传和一次收件。

401 或 403 时核对会话、目标、业务授权和本次批准。无收件授权时提交入口隐藏，返回 404。409 `OFFER_CHANGED`、`PLAN_EXPIRED` 需重新试算并确认，`REQUEST_CONFLICT` 不可换参数重发，`UPLOAD_IN_PROGRESS` 先核对。413 或 422 时核对实际大小和内容，409 `FILE_CHANGED` 时先查存储异常。429 等待有效计划释放。507 表示空间不足，503 表示暂不可用，出现存储错误先按原号核对，禁止切回旧协议重复提交。

## 存储、验证和回退

在解析后的库文件名后追加 `.inbox` 作为同级私有目录（0700），文件名为服务端生成的 `file_id`（文件 0600）。[按块读取](https://www.starlette.io/requests/#body)，逐块复核权限，按实际字节和摘要校验。参考 [OWASP 上传建议](https://cheatsheetseries.owasp.org/cheatsheets/File_Upload_Cheat_Sheet.html)，不解析或公开用户内容，不信任文件路径。使用 [Python 文件描述符与 fsync](https://docs.python.org/3/library/os.html#os.fsync) 刷新文件和目录。提交前读回，随后在同一 [SQLite 写事务](https://www.sqlite.org/atomiccommit.html)复核计划、授权、可用空间和文件身份，写入运行与归属。文件系统与数据库没有跨介质原子提交，保留先登记的待上传记录以便清理中断写入。

试算只检查空间。上传开始时在写锁内保守计入其他在途上传的整份大小，额外保留 64 MiB。落盘和收件前再查，不能阻止其他进程占用磁盘。未绑定文件按计划到期失效，启动时及运行中每分钟清理，失败保留记录并重试。过期计划元数据保留一天供核对。已收件的文件和记录不自动过期，未提供删除接口。定期核实容量并一致备份数据库与整个收件目录，禁止单独删除文件。

在仓库根目录执行 `uv run --frozen pytest -q tests/test_inbox.py` 和 `uv run --frozen pytest -q`。部署后还须按上面的真实调用顺序验收，核对未授权拒绝、断线和重启、同号去重、跨设备拒绝、撤权、原件完整性与旧凭据拒绝。只记录脱敏证据。

回退时先停新提交，按原号核对在途记录，撤销收件授权。确认未绑定暂存已清理，备份数据库与文件，如已接入转写或交付，先核对[转写回退](transcription.md)与[交付回退](delivery.md)限制，再按[独立入口回退](identity.md)停用对应入口。旧版不处理新增收件记录，保留原库和收件目录，不覆盖新增资料，不把新运行重投旧队列。
