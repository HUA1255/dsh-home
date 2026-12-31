# Home

Home 是基于 FastAPI 和 SQLite 的自托管网关。它接收已配对设备的文件与链接，把转写交给 [BeeBox](https://github.com/HUA1255/beebox)，把采集和摘要交给 [Brew](https://github.com/HUA1255/brew)，记录各步进度，再把结果交付给客户端。网关本身不抓取网页或调用模型。

**只部署托管 HTTPS 入口。** 已有部署请先读[升级和回退](deploy/upgrade.md)。旧 HTTP 工厂、共享密钥鉴权、业务路由和旧任务调度均已移除。原始记录留在原库，指定安装可[只读查阅历史](deploy/upgrade.md#只读历史)。

## 本机试运行

安装 Git 和 [uv](https://docs.astral.sh/uv/)，在未配置 Home 环境变量的 macOS 或 Linux 私人终端执行。项目使用 Python 3.12。示例只绑定回环，不连接外部节点。管理员初始化命令仅在终端显示一次随机凭据，务必保密。

```sh
git clone https://github.com/HUA1255/dsh-home.git
cd dsh-home
uv sync --locked
(
  set -eu
  umask 077
  state=$(mktemp -d)
  export HOME_DB_PATH="$state/home.sqlite3"
  uv run --locked python -m home_service.admin init "$HOME_DB_PATH"
  uv run --locked uvicorn home_service.identity:create_managed_app --factory \
    --host 127.0.0.1 --port 8788 --no-access-log --no-proxy-headers
)
```

另开终端执行 `curl -i http://127.0.0.1:8788/v1/identity`，匿名请求应返回 401 和 `UNAUTHORIZED`。旧路径 `/health` 应返回 404。不要给明文入口发送凭据。按 Ctrl+C 停止试运行。正式部署请使用独立私有数据目录。

## 部署与回退

1. 用服务账号在仓库根目录运行 `uv sync --locked --no-dev`。在仓库外创建权限 700 的数据目录，按[环境模板](deploy/home-service.env.example)填写绝对路径。配置文件仅允许服务账号读取。新库由[本机管理员命令](deploy/identity.md)创建。已初始化的实例复用原库和凭据。
2. 按[身份入口文档](deploy/identity.md)设置 HTTPS 转发和[用户级 LaunchAgent](deploy/org.example.home-identity.plist)。仅运行一个托管进程，禁用访问日志。服务账号须能写入数据库和收件目录。网关不对公网开放。
3. [配置节点访问模式](docs/archive/node-access.md)和[录音原件归档](docs/archive/nas.md)。节点可分别启用，均未启用时仍可原样收件。旧节点只读预设不能执行模板。
4. [升级和回退](deploy/upgrade.md)涉及暂停提交、核对在途任务、停用旧启动项、一致备份和验证。不要覆盖新资料或把任务重投到旧队列。

## HTTP 接口

接口和行为以代码及测试为准，下面链接的功能说明已[归档](docs/archive/README.md)，不再更新。

- 管理员通过 `/manage/pairings` [批准、拒绝或撤销设备](docs/archive/pairing.md)。申请者凭申请证明领取一次设备凭证，撤销前一直有效。
- 管理员在 `/manage` [管理节点连接](docs/archive/catalog.md)。设备通过 `GET /v1/capabilities` 获取自己的目录。
- 已配对的设备可以直接提交[原样收件](docs/archive/inbox.md)、[录音转写](docs/archive/transcription.md)、[会议纪要](docs/archive/minutes.md)、[图文保存](docs/archive/article.md)、[链接整理](docs/archive/mixed.md)、[视频链接转写](docs/archive/video.md)、[摘要](docs/archive/summary.md)和[研究短文](docs/archive/essay.md)。
- 设备按[交付说明](docs/archive/delivery.md)下载、核验和确认。管理员从 `/manage/runs` 查看运行、待确认交付与通知结果。
- 已配对的设备可通过 [`GET /v1/history`](deploy/upgrade.md#只读历史) 查阅历史录音、视频和图文，读取已有文字或下载录音原件。配对批准后即可访问，撤销后立即失效。

## 开发与贡献

在仓库根目录执行以下检查，无需相邻项目。第一次安装和构建需要下载依赖。测试使用临时文件、模拟节点和回环连接。

```sh
uv sync --locked
uv run --locked --offline python -m unittest tests.test_managed_contract
uv run --locked --offline pytest -q
uv build
```

[离线契约](contracts/v1/README.md)供客户端和节点开发者对照。请在 [GitHub Issues](https://github.com/HUA1255/dsh-home/issues) 提交脱敏的复现步骤和预期结果。提交 PR 前阅读[维护说明](AGENTS.md)。代码采用 [MIT 许可](LICENSE)。
