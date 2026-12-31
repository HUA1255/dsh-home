# Home

Home 是基于 FastAPI 和 SQLite 的自托管网关。它接收文件与链接，按授权把转写交给 [BeeBox](https://github.com/HUA1255/beebox)，把采集和摘要交给 [Brew](https://github.com/HUA1255/brew)，记录各步进度，再把结果交付给客户端。网关本身不抓取网页或调用模型。

## 本机试运行

如果已配置 Home，先隔离已有环境变量，避免使用真实节点。安装 Git 和 [uv](https://docs.astral.sh/uv/)，在 macOS 或 Linux 的新终端里执行以下命令。项目固定使用 Python 3.12。这个例子创建临时数据库，未配置外部节点或通知，仅用于检查旧 HTTP 服务。

```sh
git clone https://github.com/HUA1255/dsh-home.git
cd dsh-home
uv sync --locked
(
  set -eu
  umask 077
  state=$(mktemp -d)
  mkdir "$state/originals"
  export HOME_DB_PATH="$state/home.sqlite3" HOME_ORIGINALS_DIR="$state/originals"
  HOME_ACCESS_KEY=$(uv run --locked python -c 'import secrets; print(secrets.token_urlsafe(32))')
  export HOME_ACCESS_KEY
  uv run --locked uvicorn home_service.app:create_app --factory --host 127.0.0.1 --port 8787
)
```

在另一终端执行 `curl -i http://127.0.0.1:8787/health`，匿名请求应返回 401 和 `UNAUTHORIZED`。按 Ctrl+C 停止服务。退出后请清理测试用临时目录。

## 开发与贡献

在仓库根目录执行以下检查，无需相邻项目。第一次安装和构建需要下载依赖。测试使用临时文件、模拟节点和回环连接。

```sh
uv sync --locked
uv run --locked --offline python -m unittest tests.test_managed_contract
uv run --locked --offline pytest -q
uv build
```

[离线契约](contracts/v1/README.md)供客户端和节点开发者对照。请在 [GitHub Issues](https://github.com/HUA1255/dsh-home/issues) 提交脱敏的复现步骤和预期结果。提交 PR 前阅读[维护说明](AGENTS.md)。代码采用 [MIT 许可](LICENSE)。

## 部署与回退

1. 将仓库检出至独立目录，在根目录运行 `uv sync --locked --no-dev`。用普通服务账号管理数据，在仓库外创建仅该账号可读写的目录，存放数据库、原件与配置。备份时同时保留收件目录和交付文件。
2. 旧 HTTP 服务使用[环境模板](deploy/home-service.env.example)。另存为权限 600 的配置文件，生成独立随机访问密钥并填入两个绝对数据路径。前台启动命令为 `.venv/bin/uvicorn home_service.app:create_app --factory --host 127.0.0.1 --port 8787 --env-file /path/to/home-service.env`。用旧密钥请求 `GET /health` 应返回 200 和 `status: ok`。跨主机使用时仅绑定受信加密专网的接口并限制来源。
3. macOS 可选用 [LaunchDaemon 模板](deploy/org.example.home-service.plist)。在仓库外替换服务账号、程序和工作目录、配置路径和日志路径，确保日志目录存在并可写。用 `plutil -lint` 核验后，以 root:wheel、644 安装到 `/Library/LaunchDaemons/`。停止前台进程，再用 `sudo launchctl bootstrap system /Library/LaunchDaemons/org.example.home-service.plist` 加载。停用时执行 `sudo launchctl bootout system/org.example.home-service`，并将模板移出启动目录。
4. 新设备通过[独立托管入口](deploy/identity.md)接入。先初始化数据库，再按文档部署 HTTPS 和管理员凭据。托管进程与旧进程共用数据库，各自只运行一个实例，分开配置。需要转写、采集或通知时再单独授权。

**已有部署切换代码目录时**，记录旧版路径和启动参数，暂停提交、排空任务和交付，停写后备份数据库与文件。在独立目录安装新版本，将启动项中的工作目录和程序路径切换到新检出的仓库根目录及其虚拟环境。保留原配置、服务账号、数据库路径和数据目录。旧路径若为相对路径，先换算为绝对路径。不要同时运行两份同入口的调度器。

切换后核对健康、原任务、设备身份、待交付清单及原件读取。若核对失败，保持停止接单，停用新进程，恢复旧启动项、代码及配置，复查原任务后再恢复。不要覆盖已有新增记录的数据库。跨版本升级需先核对各功能文档的回退限制。

BeeBox 和 Brew 可以独立启用，也能全部留空。[节点配置和旧任务恢复](optional-nodes.md)说明四种组合、暂停原因与升级回退。逐节点选择 Token、Local 或 Trusted Network 前，请核对[业务访问、权限演练和未清理记录](deploy/node-access.md)。

## HTTP 接口

### 独立托管入口

单独部署[HTTPS 服务并在主机初始化管理员](deploy/identity.md)。Tailscale Serve 将 HTTPS 443 转发到仅监听回环地址的 8788，托管进程使用已升级的同一数据库。禁止向 HTTP 8787 发送管理员、申请者或设备凭据。

- 管理员通过 `/manage/pairings` [批准或拒绝设备配对、撤销安装](deploy/pairing.md)。会话和续期凭据仅由原申请者领取。
- 管理员在 `/manage` [管理连接与应用授权](deploy/catalog.md)。设备通过 `GET /v1/capabilities` 获取自己的只读目录。
- 管理员可通过 API 授予应用和目标[原样收件](deploy/inbox.md)权限。设备逐次确认后上传单文件，无节点也可收件。另行批准语音节点后可[转写单文件](deploy/transcription.md)。另行核准摘要模型和外发范围后可授权[会议纪要](deploy/minutes.md)。
- 按需另行授权[图文保存](deploy/article.md)、[链接整理](deploy/mixed.md)和[研究短文](deploy/essay.md)。
- 设备按[交付说明](deploy/delivery.md)下载、核验和确认。管理员从 `/manage/runs` 查看运行、待确认交付与通知结果。
- 旧任务仍由原服务处理。独立入口不接受旧密钥，不提供旧任务路由。

### 旧协议入口

下表旧协议请求都要带 `Authorization: Bearer <HOME_ACCESS_KEY>`，缺少或错误返回 `401`。错误统一返回 `{"detail": "...", "error_code": "..."}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康和机器在线状态：`machines.mac_mini / windows / brew / nas` 的 `online`；`windows` 另带 BeeBox 的 `ready`、`version`、`bilibili_login`（`valid` / `expired` / `absent`）；`brew` 读 Brew 的 `/v1/health`，带 `configured`（是否配了 `HOME_BREW_*`），在线时另带 `ready`、`version`、`model_reachable`（Brew 的文本模型能否连上；Brew 每 30 秒最多探测一次）。未配置的节点返回 `{"configured": false, "online": false}`，已配置的 Brew 连不上时是 `{"configured": true, "online": false}` |
| POST | `/recordings` | multipart 字段 `file`。未[配置 BeeBox](optional-nodes.md) 时返回 `503 BEEBOX_NOT_CONFIGURED`，不保存原件。原件默认保存在 `HOME_ORIGINALS_DIR/<编号>/<文件名>`。启用 [WebDAV](#录音原件的存放) 后，本地仅作暂存，上传到 NAS 后才算成功。成功时启动转写并返回 `201` 和录音视图（含 `id`）。本地模式下原件目录不存在或 WebDAV 上传失败时返回 `503 ORIGINALS_UNAVAILABLE` |
| GET | `/links/platforms` | 平台清单，**链接规则的唯一出处**：`{platforms: [{key, name, hosts, path}]}`。`key` 是 `bilibili` / `youtube` / `x` / `zhihu` / `xiaohongshu` / `wechat`（公众号），`name` 是中文名；`hosts` 里的域名本身和它的子域名都算命中（主机名转小写、去掉末尾的点）；`path` 为 `null` 时不限路径，否则是从路径开头匹配的正则（Python `re.match` 和 JS `RegExp.test` 写法一致）；按清单顺序取第一个命中的。只认 http / https。Beer 读它并缓存，内置一份离线副本；两边测试用同一份样例 `tests/fixtures/link_platforms.json`。规则写在 `links.py` |
| POST | `/links` | JSON `{url, prefer?, request_id?}`：通用链接入口，只收平台清单里的链接，新建任务成功时返回 `201` 和录音视图（`kind: "video"`），后面和录音走同一条流水线，进度、重试、删除、取回都用 `/recordings/{id}`。B 站、YouTube、知乎 zvideo（`/zvideo/<数字 id>`）直接交给 BeeBox。未配置 BeeBox 时，新提交的这三类链接返回 `503 BEEBOX_NOT_CONFIGURED`。小红书（`xiaohongshu.com`、`rednote.com`、`xhslink.com`、`xhslink.cn`）、X 单条帖子（`/<用户>/status/<id>`）、公众号单篇文章（`mp.weixin.qq.com` 的 `/s/<短 ID>` 和 `/s?__biz=...`）先「解析」，见下文「先解析的链接」。清单以外的链接（包括知乎文章、回答，X 主页，公众号主页、合集）返回 `400 UNSUPPORTED_URL`，缺 url 返回 `400 INVALID_URL`，未配置 Brew 时，新提交的需先解析的链接返回 `503 BREW_NOT_CONFIGURED`。已受理的同号同参请求仍可查询原任务，见[节点配置和旧任务恢复](optional-nodes.md)。`prefer` 是文字来源选择：`"asr"`（默认，省略或 `null` 时）本地转录，提交给 BeeBox 时带 `options.prefer: "asr"`；`"platform"` 优先平台字幕，不带 options（没有字幕 BeeBox 自动改走本地转录；X、知乎、小红书没有平台字幕）；其他值返回 `400 INVALID_PREFER`。选择记在录音记录里，重试、重新提交都沿用。视频的音频不存 NAS。`request_id` 是请求编号，见下文「请求编号」；不带时每次都新建任务 |
| POST | `/videos` | `/links` 的别名，行为完全一样，请求编号也通用 |
| GET | `/links/requests/{request_id}` | 按请求编号核对任务：返回 `200` 和任务的当前录音视图，外加 `request_id`。没收到过返回 `404 REQUEST_NOT_FOUND`，任务已删返回 `410 REQUEST_TASK_DELETED`，编号不合法返回 `400 INVALID_REQUEST_ID` |
| GET | `/recordings?status=ready` | 录音列表；`status` 可选 `processing` / `failed` / `ready`（结果就绪、等 Beer 取回）/ `stored` |
| GET | `/recordings/{id}` | 录音视图：`status`、五步 `steps[{key,name,status}]`（`pending`/`running`/`done`/`failed`）、`progress`（0–100）、`error_code`、`error`、`retryable`（失败能否在 BeeBox 上从断点重试），BeeBox 任务的 `job_status` 和 `stage`，以及 `summary`（摘要正文）、`summary_type`（会议 / 口述灵感 / 课程讲座 / 视频 / 图文）、`mail_error`（发信失败原因，没失败为 `null`）。另有 `kind`（`recording` / `video` / `note`：小红书图文、混合笔记，公众号文章、X 图文帖和长文解析之后是 `note`）、`note_kind`（`image` 小红书图文 / `article` 公众号文章、X 长文 / `post` X 普通帖 / `mixed` 混合，其他记录为 `null`）、`title`（视频是 BeeBox 给的标题，转写完之前是原链接；录音是文件名）、`source_url`；视频还有 `author`、`duration_ms`、`text_source`（实际文字来源：`platform_manual` 平台字幕、`platform_auto` 平台自动字幕、`asr` 本地转录）、`prefer`（提交时的选择 `asr` / `platform`；升级前的旧记录和录音为 `null`，旧视频记录按原来的「字幕优先」重试）、`platform` 和 `platform_name`（平台清单里的 key 和中文名；录音为 `null`），第一步名叫「提交链接」，`original_path` 为 `null`。小红书、X、公众号链接在「提交链接」后面多一步「解析」（`key: "resolve"`），解析之前 `steps` 只有这两步，解析后按类型补上后面的步骤（见下文「先解析的链接」） |
| POST | `/recordings/{id}/retry` | 把失败的步骤改回待做、接着跑，返回 `202`（混合笔记两条分支各自重试，做完的步骤跳过）；没失败返回 `409 NOT_FAILED`；混合笔记的另一条分支还在跑返回 `409 STILL_RUNNING` |
| DELETE | `/recordings/{id}` | 删除失败或已完成（`ready` / `stored`）的录音记录，返回 `204`，节点副本另记清理状态；NAS 上的原件不动，只清 Mac mini 本地暂存。Beer 删掉的素材条目由 Beer 自己移到回收站，home 不碰内容库。不存在 `404 NOT_FOUND`，还在处理 `409 STILL_RUNNING` |
| GET | `/recordings/{id}/transcript` | 取回 `{markdown, srt, summary, summary_type, kind, title, source_url, source, note, image_text}`（`source` 是 BeeBox 结果里的文字来源、标题、作者、时长、原链接）。新解析的直链视频和混合笔记另带 [来源核验字段](#直链来源核验) `source_verified` 和 `source_work_id`；没好返回 `409 NOT_READY`。图文（`kind: "note"`）的 `note` 是 Brew collect 的结果：`{kind, platform, note_id, canonical_url, title, desc, text, author, author_id, account, username, published_at, tags, counts, images, quote, files}`，三个平台的字段不一样，没有的为 `null`：小红书有 `note_id`、`desc`（纯文字正文）、`author_id`、`tags`、`counts`（`liked`、`collected`、`commented`、`shared`）；公众号有 `platform: "wechat"`、`account`（公众号名称）、可空的 `author`、`text`（Markdown 正文，配图是原地址，在原位置）、`images`（配图原地址，按正文顺序）；X有 `platform: "x"`、`author`（显示名）、`username`、`text`、`images`、`quote`（引用的帖子 `{author, username, text}` 或 `null`）、`counts`（`liked`、`shared`、`commented`），普通帖的 `title` 为 `null`（视图的 `title` 取正文第一行）。`files` 只列图片 `[{id, filename, content_type, size_bytes}]`（实况图的短视频不列）；公众号、X 的文件名 `01.jpg`、`02.png`… 的序号是这张图在 `images` 里的位置（从 1 起）。`image_text` 是读图得到的图上文字（Markdown）；图文的 `markdown`、`srt` 为 `null`。其他记录的 `note`、`image_text` 为 `null` |
| GET | `/recordings/{id}/files/{file_id}` | 图文的原图：转发 Brew 的 `GET /v1/jobs/{collect 任务}/files/{file_id}/content`，原样返回图片和 `content-type`。Beer 连不到 Brew，也不拿 Brew 的 token，所以由 home 转发。`file_id` 不在这条记录的 `note.files` 里、或 Brew 上已经没有返回 `404`（`FILE_NOT_FOUND` / `JOB_NOT_FOUND`），连不上 Brew 返回 `502` |
| POST | `/recordings/{id}/resummarize` | JSON `{type}`（`会议` / `口述灵感` / `课程讲座` / `视频` / `图文`）：向 Brew 提交带这个 `type` 的 `summary` 任务，按指定类型重做摘要，覆盖原摘要，文字稿和 srt 不动，返回录音视图。没好返回 `409 NOT_READY`，类型不认识返回 `400 TYPE_INVALID`，没配 Brew 返回 `503 SUMMARY_UNAVAILABLE`，Brew 出错返回 `502` 和 Brew 的错误码（原摘要保留） |
| POST | `/recordings/{id}/stored` | Beer 写进内容库后确认，「入库」一步完成，节点清理状态独立记录 |
| GET | `/recordings/{id}/audio` | 下载录音原件；视频返回 `404 NO_AUDIO` |
| POST | `/essays` | JSON `{prompt?, avoid_titles?}`：写一篇带出处的短文，转交 Brew 的 `essay` 任务，返回 `201 {id, status: "running"}`，在后台等结果。`prompt` 是一句方向（最多 200 字，可省略）；`avoid_titles` 是要避开的标题（最多 100 条）。超限或类型不对返回 `400 INVALID_REQUEST`，没配 Brew 返回 `503 BREW_NOT_CONFIGURED`。见下文「essay」 |
| GET | `/essays/{id}` | `{id, status, error_code?, error?, retryable?, result?}`：`status` 是 `running` / `succeeded` / `failed`；失败时带 `error_code`、`error`、`retryable`；成功时 `result` 原样是 Brew 的结果 `{kind: "essay", title, markdown, references: [{n, title, url, site, author, published_at, accessed_at}]}`。不存在（或已过 7 天保留期）返回 `404 NOT_FOUND` |
| DELETE | `/essays/{id}` | 删掉记录，返回 `204`；停止本地跟进，Brew 任务可能继续。不存在返回 `404 NOT_FOUND` |

调度流程（BeeBox `/v1`，契约见 [HUA1255/beebox](https://github.com/HUA1255/beebox) 的 `openapi.json` 与 ADR-0009）：读 `GET /v1/health` 确认就绪 → `POST /v1/files` 流式上传得到文件 id → `POST /v1/jobs`（`kind=transcription`，`source: {type: "file", file_id}`；视频链接任务用 `source: {type: "url", url}`，小红书视频用 `source: {type: "direct", ...}`）→ 轮询 `GET /v1/jobs/{id}` → 读 `/v1/jobs/{id}/result` 的 `job_id` 和 `source`、导出 `/v1/jobs/{id}/exports/md` 和 `srt` → 摘要（交给 Brew，见下文）。每一步落库，服务重启后接着跑没完成的录音。

任务只看五种状态：`queued`（「排队」一步）、`running`（「转写」一步，`stage` 和 `progress` 显示进度，`progress` 换算成 0–100）、`succeeded`、`failed`、`cancelled`。重试时：
- 任务 `failed` 且 `retryable` → `POST /v1/jobs/{id}/retry`，BeeBox 从断点接着跑，不重新上传；
- 不可重试的失败（如 `MODEL_NOT_DOWNLOADED`）、已取消、或 BeeBox 上已没有这个任务（404，过了 30 天保留期等）→ 登记清理，从原件重新提交一个新任务。

结果入库（`/stored`）或失败记录被删除后，home 按[节点清理策略](deploy/node-access.md)记录远端任务。只有未显式切换的原兼容入口尝试删除，节点未确认前按未清理处理。

BeeBox 的错误码按 `beebox.py` 的 `ERROR_HINTS` 映射成中文提示，原样放在 `error_code`。常见：`WINDOWS_UNREACHABLE`（连不上 BeeBox）、`BEEBOX_NOT_READY`（数据库或存储不可用）、`AUTH_INVALID_TOKEN`（`HOME_BEEBOX_TOKEN` 不对）、`SPEECH_ENGINE_FAILED` / `TASK_INTERRUPTED`（转写失败或被重启打断，可从断点重试）、`MODEL_NOT_DOWNLOADED`（到 BeeBox 控制台下载模型）、视频链接的 `VIDEO_LOGIN_REQUIRED` / `VIDEO_NOT_ACCESSIBLE` / `UNSUPPORTED_URL` 等。「摘要」一步的错误码来自 Brew，见下文「摘要与邮件」。`VIDEO_LOGIN_REQUIRED` 的提示以「需要登录」开头（BeeBox 和 Brew 都是），可以重试。

### 请求编号

Beer 提交链接前生成 `request_id`（1 到 128 位字母、数字、`_`、`-`）。没收到回执时先在原 home 用 `GET /links/requests/{request_id}` 核对。若原样再提交一次，不会重复建任务。

`POST /links` 和别名 `POST /videos` 共用同一组编号。持有 `HOME_ACCESS_KEY` 的客户端都代表同一个旧调用者，正文和请求头中的应用、设备或协议标识不能改变归属。管理员和设备凭据均不能提交或查询这些链接。托管原样收件已使用[独立的编号范围](contracts/v1/README.md#请求编号的归属)。

旧接口带编号时按下表返回。

| 情况 | 返回 |
|---|---|
| 第一次用这个编号 | `201`，录音视图加 `request_id` |
| 编号用过，参数相同（去掉首尾空白的 `url`、补上默认值的 `prefer`） | `200`，原任务的当前视图加 `request_id`；不新建，也不重新启动 |
| 编号用过，参数不同 | `409 REQUEST_CONFLICT` |
| 编号用过，任务已被删除 | `410 REQUEST_TASK_DELETED`，不新建 |
| 编号不合法（包括 `null`） | `400 INVALID_REQUEST_ID` |

- 先查编号，再看平台能不能用：已受理的编号不会因为后来没配 Brew 而报错。提交被拒绝（400、503）时不占用编号。
- 想再处理一次同一个网址，换一个新编号提交。
- 编号记在 SQLite 的 `link_submissions` 表，和录音记录在同一个事务里写入；删除录音不删编号。老库启动时自动建表。
- 旧版 home 没有查询接口，返回的 `404` 不带 `error_code`，Beer 据此区分。

### 先解析的链接：小红书、公众号、X

home 不抓页面、不读图，这三种链接交给 Brew 解析、抓取和读图（契约以 brew 的 `openapi.json` 为准）：

1. 建记录时只有「提交链接」「解析」两步。「解析」调 Brew 的 `POST /v1/resolve`（同步），把结果（`platform`、`kind`、`video_url`、`title`、`author`、`canonical_url`）记在记录的 `resolved` 列，标题和作者先放进 `source`，列表里马上能看到标题。公众号没写作者时作者用公众号名称 `account`；X 普通帖没有标题，用正文第一行（最多 40 字），正文也没有就写「@用户名 的帖子」。
2. 按 `kind` 分流：
   - `video`（小红书视频笔记，X 只有视频或 GIF 的帖子）：补上「排队」「转写」「摘要」「入库」，用 `video_url` 以 `source: {type: "direct", url, title, author, platform, page_url: <canonical_url>}` 交给 BeeBox（BeeBox 原样写进结果的 `source`），后面和别的视频一样，摘要用「视频」类型，写成「视频」条目。
   - `image`（小红书图文笔记，包括实况图）、`article`（公众号文章、X 长文）、`post`（X 普通帖）：补上「抓取」（`key: "collect"`）「读图」（`read_images`）「摘要」「入库」。公众号、X 的解析结果 `images` 为空时不加「读图」：
     1. 抓取：提交 Brew 的 `{kind: "collect", url: <canonical_url>}`（公众号用用户贴的原链接：Brew 拼的 `canonical_url` 里 `sn` 可能取错，拿它抓取会报 `WECHAT_DELETED`），结果（正文、作者、发布时间、互动数、`files` 等，字段见上表 `/transcript` 的 `note`）记在 `collected` 列，任务 id 记在 `brew_job_id`。**这个任务做完不删**，Beer 取原图要用，入库（或删除失败记录）后才登记清理。服务重启时上次的任务还在跑就接着等；失败、取消或已经没了就登记清理后重新提交。
     2. 读图：提交 `{kind: "read_images", source_job_id: <collect 任务>}`（不传 `file_ids`，Brew 只读图片，不读实况视频），结果里的 `material` 记在 `image_text` 列。抓到的文件里没有图片就跳过。Brew 上 collect 任务已经没了（`JOB_NOT_FOUND` / `FILE_NOT_FOUND`）时这一步失败，同时把「抓取」改回待做，重试时先重新抓取。
     3. 摘要：`type: "图文"`，材料是正文 `{"kind": "text"}` 和图上文字 `{"kind": "ocr"}`（空的不交），`background` 带标题和作者。正文：小红书用 `desc`；公众号、X 用 Markdown 的 `text`，X 引用了别的帖子时把它以引用块接在后面。
   - `mixed`（小红书混合笔记；X 既有视频又有配图的帖子）：补上「抓取」「读图」「排队」「转写」「摘要」「入库」。「抓取 → 读图」和「排队 → 转写」（同视频笔记，含直链过期重新解析）两条分支同时跑；一条失败时另一条照样跑完，摘要等着；两条都成功后一次摘要，材料是转写稿 `transcript`、正文 `text`、图上文字 `ocr`，类型「图文」，只生成一个条目。重试只把失败的步骤改回待做，做完的步骤跳过，所以只重跑失败的那条分支。
3. 直链过期：BeeBox 对直链的过期、4xx、5xx 报可重试的 `DOWNLOAD_NETWORK_ERROR`，超时报 `DOWNLOAD_TIMEOUT`。这时让 Brew 重新解析一次，确认平台、作品编号和内容类型不变后，才登记旧任务清理，用新的 `video_url` 再提交一次；第二次还失败就让这一步失败，可以手动重试。

「解析」「抓取」两步的错误码来自 Brew，原样放在 `error_code`：`VIDEO_LOGIN_REQUIRED`（小红书拦下了 Brew 的请求，提示以「需要登录」开头，可重试；cookie 在 Brew 上配置，home 不处理）、`DOWNLOAD_NETWORK_ERROR` / `DOWNLOAD_TIMEOUT`（可重试）、`UNSUPPORTED_URL`（主页、合集、搜索等，不可重试）、`INVALID_URL`，以及公众号的 `WECHAT_DELETED`、`WECHAT_BLOCKED`（不可重试）、`WECHAT_VERIFICATION`、`WECHAT_PARSE_FAILED` 和 X 的 `X_ARTICLE_UNAVAILABLE`（稍后可重试）。「读图」一步沿用 Brew 的 `MODEL_*`（可重试）。完成后的通知标题是「小红书笔记已整理」「公众号文章已整理」或「X 帖子已整理：<标题>」，正文附摘要。

原来给 X 用的退回码 `NO_VIDEO_IN_POST`（X 交给 BeeBox 时没有视频的帖子退回 Beer 抓页面）已移除：X 改由 Brew 解析，没有视频的帖子按图文采集。升级前留下的这种失败记录可以删掉重新提交。

### 直链来源核验

新解析的小红书和 X 视频、混合笔记在 `GET /recordings/{id}/transcript` 增加两个字段。原始提交地址仍在 `source_url`，展开页在 `source.page_url`，临时媒体地址在 `source.url`。

- `source_work_id` 是从展开页提取的作品编号字符串。小红书支持 `/explore/{id}`、`/discovery/item/{id}` 和 `/user/profile/{user}/{id}`，X 按 `/status/{id}` 的编号核对。home 比对提交页与解析结果的平台和编号，只有小红书分享短链可以缺少原始编号。无法确定时返回 `null`。
- `source_verified` 是布尔值。home 从已保存的 `resolved.work_id`、原始提交地址、最终解析结果和 BeeBox 来源重新核对。BeeBox 返回的页面、平台和实际媒体地址必须和送转写的那次解析结果一致。导出文字稿和字幕时，同步保存 `asr_result_id`，必须对应 `asr_task_id`。混合笔记还要核对 `brew_job_id` 对应的采集类型、平台、作品页，以及小红书的 `note_id`。采集页的分享参数可以不同。
- 返回 `false` 时，Beer 留待核实，不发送回执。此时即使直接请求 `POST /recordings/{id}/stored`，home 也会返回 `409 SOURCE_MISMATCH`，保留节点任务。刷新直链不能确认原作品、节点结果任务号错配或读图引用另一采集任务时，流水线会提前以 `SOURCE_MISMATCH` 失败。
- 录音、直接提交原网址的视频、纯图文和未保存作品编号的旧记录不补这两个字段。Beer 沿用旧协议可直接核对的来源。升级只给 SQLite 增加可空列并扩展解析 JSON，无需重建旧任务。回退时可先回退 Beer，再回退 home，保留新增列。旧版组合会再次让短链视频待核对，切勿重提或手工确认清理。

### B 站登录失效提醒

每次读到 BeeBox 的 `/v1/health`（Beer 查 `/health`、提交录音前、以及每 `HOME_BEEBOX_HEALTH_INTERVAL` 秒一次的后台检查，默认 1800，设 0 关闭）都看 `bilibili_login`：变成 `expired` 时通过发信服务发一条「B 站登录已失效」通知，附 BeeBox 控制台地址（`<HOME_BEEBOX_BASE_URL>/console`），提醒扫码登录。同一次失效只发一次（记在 SQLite 的 `meta` 表，重启不重发），恢复后再失效会重新提醒；发信服务没收下时，下次读到再发。没配发信服务时只记日志。

### essay

home 只转交，不调模型、不检索，也不管调用方拿文章做什么。

- `POST /essays` 先落一条记录（SQLite，和录音同一个库文件的 `essays` 表），后台向 Brew 提交 `{kind: "essay", prompt?, avoid_titles}`，记下 Brew 任务 id，再轮询到结束。服务重启后接着等同一个 Brew 任务；提交前就停了的（记录里还没有 Brew 任务 id）重新提交一次。
- 成功：取回结果存下来，登记清理。失败：记下 Brew 的错误码，同样登记清理；重试由调用方重新 `POST`。轮询时连不上 Brew 会等一会儿再试，连续 10 次连不上才算失败。
- 错误码透传 Brew：`SEARCH_NOT_CONFIGURED`（不可重试）、`SEARCH_UNREACHABLE` / `SEARCH_UNAUTHORIZED` / `SEARCH_RATE_LIMITED`、`ESSAY_NOT_ENOUGH_SOURCES`、`ESSAY_NO_CITATIONS`、`MODEL_*`；连不上 Brew 是 `BREW_UNREACHABLE`。`retryable` 以 Brew 给的为准。不发邮件通知。
- 结束（成功或失败）的记录保留 7 天，服务启动和每次 `POST` 时清理。

## 录音原件的存放

默认保存在本地。启用 WebDAV 后，NAS 上的文件是主副本，本地目录用于暂存。以下说明适用于已配置 WebDAV 的部署。

分工：
- 上传：写本地暂存 → `PUT` 到 WebDAV（`HOME_WEBDAV_ROOT/<编号>/<文件名>`）→ 两步都成功才算上传成功；失败清掉本地半成品，返回 `503 ORIGINALS_UNAVAILABLE`。
- 视图里的 `original_path` 是**NAS 上的相对路径**（`录音原件/<编号>/<文件名>`），Beer 直接写进素材条目。
- 入库确认（`POST /recordings/{id}/stored`）后删掉本地暂存，原件只留在 NAS。
- 重试、播放（`GET /recordings/{id}/audio`）时本地没有就自动从 NAS 取回；NAS 取不到返回 `503`。
- `/health` 的 `nas.online` 改成对 WebDAV 做 `PROPFIND`（根目录不存在会先建），不再看本地挂载点。

配置（见 `deploy/home-service.env.example`）：`HOME_WEBDAV_URL`（要带个人空间路径，如 `https://storage.example.org/dav/example`）、`HOME_WEBDAV_USER`、`HOME_WEBDAV_PASSWORD`、`HOME_WEBDAV_ROOT`（默认 `录音原件`）。地址、用户名和密码都留空时退回纯本地目录，和以前一样。

WebDAV 通过 HTTP 客户端直连，不使用系统代理。使用加密连接保护认证信息。

## 摘要与邮件

「摘要」一步向 Windows 上的内容节点 Brew 提交 `kind="summary"` 任务再轮询（契约见 HUA1255/brew 的 `openapi.json` 与 README；客户端是 `brew.py`）。home 里没有提示词，也不调模型：类型判断、各类型的提示词、判断不出时按「会议」整理并在开头注明，都在 Brew 里。

- 请求：`POST /v1/jobs`，`Authorization: Bearer <HOME_BREW_TOKEN>`，转写稿作为一份材料 `{"kind": "transcript", "content": <文字稿 md>}`。
  - 录音：不传 `type`，由 Brew 判断。
  - 视频链接：`type: "视频"`，`background` 带 BeeBox 给的 `title`、`author`。
  - 图文（小红书，公众号、X）：`type: "图文"`，材料按顺序是转写稿 `transcript`（混合笔记）、正文 `text`、图上文字 `ocr`，空的不交；`background` 带标题和作者。
  - 重新总结（`/resummarize`）：带用户选的 `type`，材料不变；视频、笔记照样带 `background`。
- 轮询 `GET /v1/jobs/{id}` 到 `succeeded`，读 `GET /v1/jobs/{id}/result` 的 `{type, markdown}`，写进 `summary_type` 和 `summary`。任务结束后（成功或失败）调 `DELETE /v1/jobs/{id}`；重试时重新提交一个新任务，不用 Brew 的 `/retry`。
- 没有可总结的文字（录音没人说话；笔记没有正文、图上也没字）时跳过摘要，「摘要」一步照样完成，`summary` 为 `null`。
- 建单时没配 `HOME_BREW_BASE_URL` / `HOME_BREW_TOKEN` 的录音和直达视频只转写，按旧协议结束「摘要」一步，`summary` 为 `null`。已经启用摘要的任务缺 Brew 会暂停。

失败时「摘要」一步记 `failed`，转写结果保留，`/retry` 只重做摘要。`error_code` 透传 Brew 的结果：

| `error_code` | 说明 | `retryable` |
|---|---|---|
| `BREW_UNREACHABLE` | 连不上 Brew（网络、Windows 关机、超时） | 是 |
| `MODEL_UNREACHABLE` / `MODEL_UNAUTHORIZED` / `MODEL_UPSTREAM_ERROR` / `MODEL_BAD_RESPONSE` | Brew 调模型失败 | 是 |
| `AUTH_REQUIRED` / `AUTH_INVALID_TOKEN` | `HOME_BREW_TOKEN` 不对 | 否 |
| `INVALID_REQUEST` 等其他 Brew 错误码 | 按 Brew 任务的 `retryable`；HTTP 5xx 可重试 | 看情况 |
| `BREW_HTTP_<状态码>` | Brew 返回了不带 `error_code` 的错误 | 5xx 是 |
| `BREW_BAD_RESULT` | Brew 的结果里没有认得的 `type` 或 `markdown` | 是 |

`retryable` 只是提示；`/retry` 对任何失败的步骤都能用。

通知交给发信服务：配置了 `HOME_NOTIFY_URL` 和 `HOME_NOTIFY_TOKEN`（见 `deploy/home-service.env.example`）时，摘要完成后调 `POST /notifications { subject, markdown, ref }`，`ref` 是记录 id。标题是「录音已转写：<文件名>」「视频已转写：<视频标题>」或「小红书笔记已整理」「公众号文章已整理」「X 帖子已整理：<标题>」（图文）。Markdown 开头是一个信息列表，发信服务把它排成信息小表，后面接摘要正文：

```markdown
- 类型：视频
- 来源：小红书
- 链接：https://…
- 完成时间：2026 年 11 月 28 日（周六）14:32

<摘要 Markdown>
```

「类型」决定邮件的颜色（视频红、录音蓝、图文绿），所以录音写成「录音 · 会议」这样，视频和图文笔记就是摘要类型「视频」「图文」。录音没有来源和链接，这两行不写。

发信服务回 2xx（`sent` 或 `pending`，`pending` 由它自己重试）就算发出，`mail_error` 清空；连不上、超时（30 秒）、非 2xx 时把中文原因记进录音视图的 `mail_error`，不排队、不重试，摘要一步照常算完成。不去重。没配发信服务时跳过并记日志。`POST /recordings/{id}/resummarize` 只重做摘要、不发通知。

> 2026-11-28 起 home 不再用 SMTP；旧的 `HOME_SMTP_*`、`HOME_MAIL_TO` 还留在 env 文件里时启动只记一条警告。

> 2026-11-26 起 home 不再调 opencode go；旧的 `HOME_OPENCODE_*`、`HOME_SUMMARY_MODEL` 没用了，还留在 env 文件里时启动只记一条警告。模型和 key 改在 Brew 上配置（`BREW_OPENCODE_API_KEY`、`BREW_SUMMARY_MODEL`）。

SQLite 老库启动时自动用 `ALTER TABLE` 补 `summary_type`、`mail_error` 两列，已有录音不丢。
