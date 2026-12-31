# home 身份与本机管理授权

旧协议已退役，历史记录见[只读历史](upgrade.md#只读历史)。独立 HTTPS 服务提供身份核验、[设备配对与撤销](../docs/archive/pairing.md)和[连接管理与能力目录](../docs/archive/catalog.md)。管理员在主机本地初始化。配对后可[原样收件](../docs/archive/inbox.md)并[领取原件、确认交付](../docs/archive/delivery.md)。批准受限语音实例后可[提交文件转写](../docs/archive/transcription.md)。管理员从 `/manage/runs` 查看[转写交付与通知](../docs/archive/delivery.md)。

## 主机操作

1. **安装前**，用服务账号在仓库外创建权限 700 的私有目录，设置 `umask 077`。新安装选择尚不存在的 SQLite 文件，不能预先创建空文件。已有库先[停写和备份](upgrade.md#停写和备份)。控制该数据库就能重置管理员。首次执行下述初始化命令时创建 `home_identity`、`home_devices` 和 `home_resource_owners`。不复制、重新分配或清理旧任务。首次生成的 `home_id` 随库保存，不要将副本作为第二套独立实例上线。已有管理员的部署复用原库和凭据，跳过第 2 步。
2. 在 home 主机的私人终端中，以服务账号进入仓库根目录。确保终端没有录屏、日志或共享。将下面的示例路径换成实际 `HOME_DB_PATH`，不要把访问密钥放在命令里。

   ```sh
   uv run --frozen python -m home_service.admin init /path/to/home.sqlite3
   ```

   初始化只能成功一次。程序拒绝重定向输出，管理凭据只显示这一次。直接存入管理员的密码管理器，清除终端回滚内容。禁止写入普通配置、日志或 URL，禁止给业务应用使用。后台只保存随机凭据的摘要。
3. 遗失或疑似泄露时，在同一主机执行 `uv run --frozen python -m home_service.admin rotate /path/to/home.sqlite3`。旧管理凭据对后续请求立即失效。轮换不会撤销已批准设备。恢复数据库备份可能恢复旧授权，恢复后先隔离服务，轮换管理员并核对设备。

## 独立 HTTPS 入口

确认旧 HTTP 8787 已停用。**禁止向任何明文入口发送新凭据。** 不得将 HTTPS 转发到旧服务。

1. 核对 [Tailscale HTTPS](https://tailscale.com/docs/how-to/set-up-https-certificates) 和 MagicDNS 已启用，接受证书透明度日志会公开完整设备域名。核对 tailnet 访问规则只允许预期客户端访问 443。检查 `tailscale serve status`、`tailscale funnel status` 和本机监听，确认 443 与回环 8788 没有冲突。禁止启用 Funnel 或其他公网映射。
2. 确认能访问或占用回环端口的本机进程都可信。[Serve](https://github.com/tailscale/tailscale/blob/main/ipn/ipnlocal/serve.go) 必须按实际连接覆盖 `X-Forwarded-Proto`。[Uvicorn](https://uvicorn.dev/settings/) 只信任来自 `127.0.0.1` 的转发头，无法区分同机进程。home 忽略代理身份头。配对申请和管理页面外壳可在 HTTPS 下匿名访问。读取管理数据和执行管理动作必须出示独立管理员凭据。
3. 以服务账号登录图形会话，在独立部署的仓库根目录执行 `uv sync --frozen --no-dev`。macOS 按可执行文件分别授予局域网访问权限，升级时用 `--python` 沿用原来的 Python，否则连接局域网内的 NAS 会失败。将[用户级 LaunchAgent 模板](org.example.home-identity.plist)复制到该账号的 `~/Library/LaunchAgents/`，仅允许本人修改。分别替换 Uvicorn 可执行文件和已升级 SQLite 文件的绝对路径。模板关闭访问日志，只需 `HOME_DB_PATH`，不加载旧配置。独立工厂 `home_service.identity:create_managed_app` 要求已有完成身份升级的数据库，启动时会增建配对、目录、收件、转写、通知和交付所需的表。托管入口只运行一个进程，启动收件清理和独立的转写调度，不挂载旧业务路由，也不启动旧任务调度或旧健康轮询。模板不含节点配置，转写另按[节点预设](../docs/archive/catalog.md)在受保护环境中配置。
4. 在私人终端加载并检查监听。只有确认监听进程是本次启动的 Uvicorn，且仅绑定 `127.0.0.1:8788`，才继续。

   ```sh
   agent="$HOME/Library/LaunchAgents/org.example.home-identity.plist"
   plutil -lint "$agent" && launchctl bootstrap "gui/$(id -u)" "$agent"
   lsof -nP -iTCP:8788 -sTCP:LISTEN
   ```

5. 仅在 tailnet 内启用 [Serve](https://tailscale.com/docs/reference/tailscale-cli/serve)。确认 HTTPS 443 的根路径 `/` 未被占用，且没有其他路径截走身份请求。启用后复核只有 `/` 新增了到 `http://127.0.0.1:8788` 的转发，其他路径保持原样。用户退出登录后 LaunchAgent 不保证运行，Serve 的后台配置会保留。计划退出登录或释放端口前先关闭此转发。

   ```sh
   tailscale serve --bg --https=443 --set-path=/ http://127.0.0.1:8788
   tailscale serve status
   ```

## 身份核验

以下两条身份接口仅接受一个 `Authorization: Bearer <凭据>` 请求头。凭据缺失、无效或过期返回 `401`，有效凭据角色不匹配或未使用 HTTPS 返回 `403`。错误体分别为 `{"code":"UNAUTHORIZED","retryable":false}` 和 `{"code":"FORBIDDEN","retryable":false}`。

| 请求 | 允许的凭据 | 成功返回 |
|---|---|---|
| `GET /admin/v1/identity` | 本机初始化的管理员 | `home_id`、`role: "admin"` |
| `GET /v1/identity` | 已批准设备的独立会话 | `home_id`、`role: "device"`、`device_id`、`app`、`targets` |

旧共享密钥不授予任何身份，访问身份接口时返回 `401`。

路由从 `request.state.principal` 获取服务端核验过的身份。管理员在 `/manage/pairings` 核对设备、应用、核对码和目标。批准后仅原申请者能领取一次设备凭证，管理页面不接收设备凭据。凭证一直有效，直到管理员撤销。管理员在 `/manage` 管理节点连接，设备用会话访问 `GET /v1/capabilities`。配对批准后，设备即可使用全部操作，并把材料交给目录里列出的去向。

运行受理和原件交付在写事务内登记服务端分配的编号及归属。每次访问复核当前会话、设备、应用和目标，禁止从请求正文获取身份。原件交付另按接收设备、目标和清单版本校验。管理员可批准原件或转写成果再交付，不能用管理会话下载、提交业务运行或替设备确认。

## 验证与回退

在仓库根目录运行 `uv run --frozen pytest tests/test_managed_app.py tests/test_identities.py tests/test_history.py`，完整回归运行 `uv run --frozen pytest`。模拟测试不能代替下列部署验收。

1. 从获准的 tailnet 客户端核对网关主机的完整 DNS 名、解析地址、证书链及主机名。禁止跳过证书检查或跟随重定向。检查两条 HTTPS 身份接口匿名和旧密钥均返回 `401`，旧路由 `/health`、`/recordings` 返回 `404`。确认其他机器无法直接访问 8788。
2. 从私人终端通过 HTTPS 核验管理员，确认管理接口返回 `200`、角色为 `admin`，`home_id` 与主机本地 `IdentityStore` 读取的值一致，设备接口返回 `403`。按[只读历史](upgrade.md#只读历史)核对读取和拒绝场景。仅记录状态码和脱敏结论，勿保存域名、证书、路径或凭据。全部通过才标记启用。

按[设备配对](../docs/archive/pairing.md)和[能力目录](../docs/archive/catalog.md)分别验收。正常停用前先[核对原样收件](../docs/archive/inbox.md#存储验证和回退)。若入口不再可信，优先隔离它。关闭转发前先用 `tailscale serve status` 确认 HTTPS 443 的 `/` 仍指向 `http://127.0.0.1:8788`。目标不符就停止操作。[`off` 按路径删除配置](https://github.com/tailscale/tailscale/blob/main/cmd/tailscale/cli/serve_v2.go#L1484-L1515)，省略 `--set-path=/` 可能删除同端口的所有路径。如提示批量删除，明确回答 `n` 并停止，不要直接回车或使用 `--yes`。

```sh
tailscale serve --bg --https=443 --set-path=/ http://127.0.0.1:8788 off
tailscale serve status
```

确认仅撤销了根路径，其他路径保持原样，且没有转发仍指向该后端，才能执行 `launchctl bootout "gui/$(id -u)/org.example.home-identity"`。将对应 plist 移出 LaunchAgents 以免下次登录自动启动。保留原库和原件，按[升级回退说明](upgrade.md#回退)处理。勿用旧备份覆盖新增任务。

实现参考 [Python secrets](https://docs.python.org/3/library/secrets.html)、[OWASP 授权检查](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html) 和 [RFC 6750 的凭据传输要求](https://www.rfc-editor.org/rfc/rfc6750.html#section-5.3)。
