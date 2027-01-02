<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.png">
  <img src="docs/assets/banner-light.png" width="100%" alt="Home：自己的任务网关，一处提交，处处接力">
</picture>

# Home

Home 是一个自己部署的任务网关。客户端把录音、视频和链接交给它，它分派给处理节点，保管原件和成果，再完整地交付回来。

Home 自己不转写、不抓网页，也不调用模型。转写由 [BeeBox](https://github.com/HUA1255/beebox) 完成，采集、摘要和写作由 [Brew](https://github.com/HUA1255/brew) 完成。目前的客户端是写作工作台 [Beer](https://github.com/HUA1255/beer-platform)。

[试运行](#本机试运行) · [部署](#部署) · [架构](#架构) · [接口](#http-接口) · [开发](#开发)

[![DSH 系统全景：Beer 把录音和链接交给 Home，Home 分派给 BeeBox 和 Brew，再把成果交回 Beer](docs/assets/system.png)](docs/assets/system.svg)

## 能做什么

| 功能 | 交进来 | 拿回去 | 需要的节点 |
| --- | --- | --- | --- |
| 录音转写 | 录音、视频文件 | 文字稿、字幕、原件 | BeeBox |
| 会议纪要 | 会议录音 | 文字稿、纪要、原件 | BeeBox、Brew |
| 视频转写 | B 站、YouTube、知乎视频链接 | 文字稿、字幕 | BeeBox |
| 图文保存 | 公众号、小红书、X 链接 | 正文、原图 | Brew |
| 链接整理 | 图文或带视频的链接 | 正文、原图，有视频时加文字稿 | Brew、BeeBox |
| 摘要 | 文字稿或正文 | 按类型整理的摘要 | Brew |
| 研究短文 | 写作方向，可以不填 | 带参考文献的短文 | Brew |
| 原样收件 | 任意文件 | 原件 | 不需要 |

- **配对一次，长期有效。** 管理员批准设备后，全部功能和历史记录直接可用。撤销后立即失效。
- **断线后接着做。** 每个任务有固定编号。节点恢复后，Home 先查原任务有没有受理，没有才重新派出。
- **交付可核对。** 客户端核对文件完整后再确认收到，每个收件目标分别记录。
- **节点凭据不外传。** 客户端只认识 Home，拿不到节点的地址和密钥。

## 架构

[![Home 架构：已配对的设备经身份核对进入任务编排，由 BeeBox 和 Brew 处理，成果保管后交付；管理员使用独立入口](docs/assets/architecture.png)](docs/assets/architecture.svg)

服务由 FastAPI 和 SQLite 组成，一个进程就能运行。虚线部分默认关闭：录音原件可以归档到 NAS，任务完成后可以发邮件通知。

一段会议录音从提交到入库的完整过程：

[![一段会议录音依次经过 Beer、Home、BeeBox 和 Brew，最后存进素材库并确认收到](docs/assets/flow.png)](docs/assets/flow.svg)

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

## 部署

已有部署请先读[升级和回退](deploy/upgrade.md)。Home 只提供 HTTPS 入口，只给自己的私有网络使用，**不要对公网开放**。

1. 用服务账号在仓库根目录运行 `uv sync --locked --no-dev`。在仓库外创建权限 700 的数据目录，按[环境模板](deploy/home-service.env.example)填写绝对路径。配置文件仅允许服务账号读取。新库由[本机管理员命令](deploy/identity.md)创建。已初始化的实例复用原库和凭据。
2. 按[身份入口文档](deploy/identity.md)设置 HTTPS 转发和[用户级 LaunchAgent](deploy/org.example.home-identity.plist)。仅运行一个托管进程，禁用访问日志。服务账号须能写入数据库和收件目录。网关不对公网开放。
3. [配置节点访问模式](docs/archive/node-access.md)和[录音原件归档](docs/archive/nas.md)。节点可分别启用，均未启用时仍可原样收件。旧节点只读预设不能执行模板。
4. [升级和回退](deploy/upgrade.md)涉及暂停提交、核对在途任务、停用旧启动项、一致备份和验证。不要覆盖新资料或把任务重投到旧队列。

启动后，管理员在 `/manage` 添加并批准节点，在 `/manage/pairings` 批准设备，在 `/manage/runs` 查看任务和交付。

## HTTP 接口

设备用配对得到的凭证访问，管理员使用另一套凭据。

| 接口 | 用途 |
| --- | --- |
| `GET /v1/identity` | 核对当前设备的身份 |
| `GET /v1/capabilities` | 当前设备可用的功能、上限和内容去向 |
| `/v1/runs` | 试算、提交、查询、重试和取消任务 |
| `/v1/daily-essay` | 打开、关闭和查看每日短文。打开后每天当地时间 4 点自动写一篇 |
| `GET /v1/history` | 查看迁移前的录音、视频和图文记录 |

请求和响应的完整样例见[接口样例](contracts/v1/README.md)，准确行为以 `src/home_service/` 和测试为准。各功能上线时的说明放在[归档](docs/archive/README.md)里，不再更新。

## 开发

```sh
uv sync --locked
uv run --locked --offline pytest -q
uv build
```

第一次安装需要下载依赖。测试使用临时文件和模拟节点，不连接真实服务。

提交 PR 前请读[维护说明](AGENTS.md)。遇到问题请[提 issue](https://github.com/HUA1255/dsh-home/issues)，附上脱敏的复现步骤。

## 许可

[MIT](LICENSE)
