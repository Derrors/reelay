# 部署与运维

[文档首页](README.md) · [快速开始](quickstart.md) · [常见问题](faq.md)

首次部署的步骤见 [快速开始](quickstart.md)。这里说明 Docker 部署长期运行时需要知道的事：怎么访问、怎么升级、怎么备份、出了问题怎么看。

## 运行方式

`compose.yaml` 启动两个容器，共用同一个数据卷 `/app/data`：

| 服务 | 进程 | 作用 |
| --- | --- | --- |
| `worker` | `python -m reelay.main` | 监听 Telegram、执行识别 / 转存 / 整理、控制 Bot、发送通知 |
| `web` | `python -m reelay.web` | 管理台与 API、Agent 用的 `/mcp`；只读写任务状态，不执行转存 |

数据库、配置、密钥、Telegram 会话、115 凭证与日志全部在数据卷里。镜像以 UID 10001 运行，全新的命名卷会沿用镜像里的属主，不用手动授权；想把数据放在宿主机目录里，见 [用宿主机目录存放数据](#用宿主机目录存放数据)。同一个数据库只能有一个 `worker`（启动时用文件锁保证），也不要把数据卷放在网络文件系统上：SQLite 的 WAL 与文件锁在 NFS / SMB 上不可靠。

镜像默认发布在 `ghcr.io/derrors/reelay`，支持 linux/amd64 与 linux/arm64，标签有版本号（如 `1.6.1`）、次版本号（如 `1.6`）和 `latest`（最新正式版）。若仓库配置了 Docker Hub 同步凭据，对应版本也会同时推送到 Docker Hub，并在 [Releases](https://github.com/Derrors/reelay/releases) 中列出拉取地址。如果网络拉取 GHCR 不稳定，可改用 Releases 给出的镜像地址，或按 [从源码构建](#从源码构建) 在本机构建。

### 单进程合设运行（可选）

默认仍推荐 `worker` + `web` 双容器分离部署（职责隔离、重启管理台不影响后台监听与转存）。在低内存 NAS 或轻量主机上，也可以选用**单进程 / 单容器合设模式**，在同一进程事件循环内共驻 Telegram 监听、Worker、控制 Bot 与 Web 管理服务（含管理台、API、SSE 进程内即时唤醒与 `/mcp`），共享单一 `ManagementService` 与 SQLite 连接，显著降低内存占用。

有两种启用方式：

- **命令行启动**（源码或本机运行，需安装 Web 依赖 `pip install -e ".[web]"` 或 `".[all]"`）：

  ```bash
  python -m reelay.main --with-web --host 127.0.0.1 --port 28080
  ```

  `--host` 与 `--port` 可省略；未传参时依次读取 `REELAY_WEB_HOST` / `REELAY_WEB_PORT`、兜底 `REELAY_HOST` / `REELAY_PORT`，最后回退到默认 `127.0.0.1:28080`。

- **环境变量启动**（单容器 Docker Compose 示例）：在 `.env` 或容器 `environment` 中设置 `REELAY_WITH_WEB=1`（支持 `1` / `true` / `yes` / `on`），即可只运行一个容器：

  ```yaml
  services:
    reelay:
      image: ghcr.io/derrors/reelay:${REELAY_VERSION:-latest}
      init: true
      restart: unless-stopped
      env_file:
        - path: .env
          required: false
      environment:
        REELAY_WITH_WEB: "1"
        REELAY_WEB_HOST: 0.0.0.0
        REELAY_WEB_PORT: "28080"
      volumes:
        - reelay-data:/app/data
        - ./deploy/plugins:/app/data/plugins:ro
      ports:
        - "127.0.0.1:28080:28080"
      stop_grace_period: 120s

  volumes:
    reelay-data:
  ```

镜像内置的默认健康检查（默认间隔 `30s`）会自动识别 `--with-web` 与 `REELAY_WITH_WEB=1`，无需额外覆写 `healthcheck` 即可同时检查 Worker 与 Web 状态；同样必须确保同一数据库只有一个主进程运行，不要把合设容器与额外的 `worker` 指向同一数据卷。

### 用宿主机目录存放数据

NAS 上常把数据放在宿主机目录里（如 compose 文件旁的 `./data`），方便直接备份和查看。有两种做法：

**以宿主机用户运行（推荐）**：文件归你自己的用户，宿主机上可以直接读写。`worker` 与 `web` 两个服务都要加上 `user`、`HOME` 与挂载：

```yaml
services:
  worker:
    user: "1000:1000"      # 你的 UID:GID，用 id 命令查看
    environment:
      HOME: /app/data      # 必须，见下
    volumes:
      - ./data:/app/data
  web:
    user: "1000:1000"
    environment:
      HOME: /app/data      # 加在 web 原有的 environment 里
    volumes:
      - ./data:/app/data
```

- `HOME` 必须设：镜像里没有这个用户的家目录，115 客户端启动时要在家目录下建缓存；不设时它无法加载，转存与整理都不可用。指到数据目录，缓存也随数据一起保存。
- 先用这个用户建好目录（`mkdir data`），否则 Docker 会以 root 身份创建，容器写不进去。
- 这种做法把整个数据目录挂进容器，外部插件直接放进宿主机的 `./data/plugins/` 即可；不需要像默认的 `compose.yaml` 那样再单独挂载 `deploy/plugins`（二者不要同时使用）。

**沿用镜像的 UID 10001**：只把挂载改为 `./data:/app/data`，并先执行 `sudo chown -R 10001:10001 data`。之后在宿主机上要用 root 才能读这些文件。

### 挂载本地影视库目录（可选）

如果启用了内置插件「本地影视库索引」（配合 MoviePilot 等工具生成的 STRM + NFO 库或本地实体盘），在 `compose.yaml` 中把宿主机影视库目录以只读方式（`:ro`）同时挂载给 `worker` 与 `web`：

```yaml
volumes:
  - /path/to/media:/media:ro
```

- **切勿直接挂载网盘 FUSE 目录**（如 CloudDrive2 / rclone 挂载的 115）：请指向本地实体盘或本地 STRM 目录，扫描仅读取本地目录元信息与 NFO，不会触发网盘风控。
- **注意目录权限**：镜像默认以 UID `10001` 运行。如果宿主机影视库目录权限为 `0700`（如部分 NAS 默认目录），容器内读取会报无权限——按上文「以宿主机用户运行」为 `worker` 和 `web` 配置匹配的 `user`（及 `HOME: /app/data`），或为目录授予读权限后再启用扫描。
- 若仅挂载了 `worker` 而未挂载 `web`：管理台「媒体库」页仍能展示共享索引，点击「立即扫描」时会自动委托 `worker` 在后台执行，但本地刮削海报需 `web` 也能读取该目录。

## 访问与安全

Compose 默认只把管理台开放在宿主机的 `127.0.0.1:28080`。要从局域网或公网访问，把 `compose.yaml` 里 `web` 的端口改为 `"28080:28080"`，或者经反向代理访问（建议配 HTTPS），然后 `docker compose up -d web`。

**第一次打开管理台时先设置登录密码**（至少 8 个字符），设好后直接进入控制台。NAS 上通常没有浏览器，所以局域网里的设备也能做这一步，但只在请求来自局域网或本机、地址栏是 IP 或 localhost 时可用：公网来的请求不行；用域名打开也不行，这样借 DNS 重绑定伪装成本机的网页抢不到首次设置。经反向代理用域名访问的，先用 IP 地址打开一次设好密码。设好密码之前，除首次设置外的接口只接受本机地址（回环地址，或 Docker 端口映射下宿主机本机经容器网关发来的请求；局域网里的其他设备即使伪造 Host 也不行）。首次设置谁先提交谁生效，所以只要端口对局域网开放，部署后请立即设置密码。

设置密码后，只有登录、退出、登录状态、首次设置和健康检查（`/api/health`，只回答服务是否在线）可以匿名访问；其余 `/api/*` 接口，包括实时推送和接口文档（`/api/docs`、`/api/openapi.json`），都要求登录。登录会话有效期 7 天，Web 重启不影响；修改密码后其他会话全部失效；经 HTTPS 访问时会话 Cookie 带 `Secure`（反向代理需转发 `X-Forwarded-Proto`，并按下文信任代理）。写操作只接受管理台自己页面发出的请求，同一台机器上其他端口或其他网站的页面发起的写请求一律拒绝。

登录失败按客户端 IP 计数：同一 IP 5 分钟内连续 5 次密码错误会被暂时拒绝。经反向代理访问时，Reelay 看到的都是代理的地址，要在 `.env` 里用 `REELAY_FORWARDED_ALLOW_IPS` 写上代理的地址（Docker 网络里一般是网关，如 `172.18.0.1`），按代理转发的真实客户端地址计数；否则所有人共用一个计数，别人输错几次你也会被暂时挡在外面。

Agent 经 `/mcp` 接入时用的是独立的 MCP 访问令牌，与登录密码无关，见 [Agent 接入](agents.md)。

## 版本、升级与回滚

升级到 `.env` 里 `REELAY_VERSION` 指定的版本（不写时为 `latest`）：

```bash
docker compose pull
docker compose up -d
```

有新版本时，管理台右上角提示一次（每个版本只提示一次，几秒后自动消失），桌面端顶栏也会一直显示新版本号、「更多」菜单上有小圆点，在「更多 → 版本更新」页可以看更新说明与升级方法；控制 Bot 也会提醒一次（插件「版本更新检查」，可在「更多 → 扩展插件」页关闭）。Docker 部署只提示，升级要在服务器上执行上面的命令。

不用 Docker、直接用 git 克隆的源码运行时，可以在「版本更新」页点「立即升级」并确认：后台拉取新版本的标签并快进代码，`pyproject.toml` 或 `constraints.txt` 有变化时执行 `pip install -c constraints.txt -e ".[all]"`，管理台有变化时重新构建，然后主进程与管理服务原地重启，页面自动刷新。命令输出在 `data/upgrade.log`。需要满足：管理服务用 `python -m reelay.web`（或 `reelay-web`）启动，已跟踪的文件没有本地改动，当前提交在新版本之前（没有自己的提交）；依赖有变化时当前 Python 环境需可用 `pip`（如用 `uv venv` 创建时需带 `--seed`），管理台有变化时还需要 npm。依赖或构建失败时代码退回原来的版本，进程不重启。

升级前先看 [GitHub Release](https://github.com/Derrors/reelay/releases) 或 [CHANGELOG](../CHANGELOG.md)。数据库结构会随版本升级，结构升级后旧版本程序会拒绝打开它，所以：

- 升级前先 [备份](#备份与迁移) 数据卷；
- 要回滚时，把 `REELAY_VERSION` 改回原来的版本，并连同数据卷一起 [恢复](#备份与迁移) 到升级前的备份。

源码部署回滚时，先停止主进程与管理服务，恢复升级前备份的 `data/`，再切回原来的标签并重启：

```bash
git checkout v<版本号>
pip install -c constraints.txt -e ".[all]"
cd web && npm ci && npm run build
```

## 从源码构建

需要改代码，或网络拉不到 GHCR 时，在仓库目录用 `compose.build.yaml` 覆盖镜像、在本机构建：

```bash
docker compose -f compose.yaml -f compose.build.yaml build \
  --build-arg NPM_REGISTRY=https://registry.npmmirror.com/ \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple   # 国内网络可加这两个镜像源
docker compose -f compose.yaml -f compose.build.yaml up -d
```

之后的 `run`、`restart`、`logs` 等命令也要带上这两个 `-f`，否则 Compose 会改用发布的镜像。

## 备份与迁移

所有状态都在数据卷 `reelay-data` 里。备份前先停止两个服务，保证数据库与会话一致：

```bash
docker compose stop
docker run --rm -v reelay_reelay-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/reelay-data-$(date +%Y%m%d).tgz -C /data .
docker compose start
```

数据卷的实际名称是「项目目录名_reelay-data」，可以用 `docker volume ls` 确认。[用宿主机目录存放数据](#用宿主机目录存放数据) 时，停止服务后直接打包这个目录即可。不要用 `docker compose down -v`，它会删除数据卷。

恢复备份（会清空数据卷现有内容）；迁移到新机器时同样操作，先在新机器上执行一次 `docker compose up --no-start` 建好数据卷：

```bash
docker compose stop
docker run --rm -v reelay_reelay-data:/data -v "$PWD":/backup alpine \
  sh -c 'find /data -mindepth 1 -delete && tar xzf /backup/reelay-data-<日期>.tgz -C /data'
docker compose start
```

## 本地评测

调整识别提示词或换模型前，可以用自己的人工裁决样本比较效果。样本含真实消息正文，只留在本地 `data/eval/`；评测会调用你配置的 AI 接口，可能产生费用。

```bash
python -m reelay.eval export                 # 导出样本到 data/eval/samples.jsonl（可选）
python -m reelay.eval run --limit 50         # 用当前提示词与模型评测最近 50 条，报告写到 data/eval/report-*.json
python -m reelay.eval run --model gpt-4o     # 换一个模型评测；--dataset 用导出的样本，--examples 调整示例条数
python -m reelay.eval compare 旧报告.json 新报告.json
```

Docker 部署在命令前加 `docker compose run --rm --no-deps worker`。

## 对接 Emby / Jellyfin

Reelay 只负责**前半程（Telegram → 115 规范媒体库）**，不负责挂载网盘、生成 STRM 文件或驱动播放器；**后半程（115 → 媒体服务器播放）**由你现有的挂载或 STRM 工具衔接：

```mermaid
flowchart LR
  TG["Telegram 来源<br/>频道 / 群组 / Bot"] --> RL["Reelay<br/>识别 · 审批/追剧 · 核验 · 整理"]
  RL --> P115["115 规范媒体库<br/>分类目录 + tmdbid 命名"]
  P115 --> SYNC["挂载 / STRM 同步工具<br/>CloudDrive2 / QMediaSync / CMS 等"]
  SYNC --> PLAY["媒体服务器<br/>Emby / Jellyfin / 飞牛影视"]
```

配合下游工具时，建议按以下方式划分边界，避免互相抢目录或重复刮削：

- **只把 Reelay 的保存目录交给下游同步，并忽略 `.reelay-*` 暂存目录**：在「设置 → 基础 → 保存目录」里给 115 目录起别名（如别名 `电影`、`剧集` 分别指向 115 里的 `/媒体库/电影`、`/媒体库/剧集`，配置文件里是 `save_dirs` 的别名 → 目录 CID），再设好整理模板；下游的 CloudDrive2 挂载或 STRM 同步工具只监控这些保存目录。每个任务转存时会在**保存目录里**建一个隐藏的暂存目录 `.reelay-<任务ID>`，文件先落在这里核验，整理成功后移进按模板生成的作品目录，空的暂存目录随即删除；整理未完成（或关闭了「媒体库整理」插件）时文件会一直留在里面。所以请在同步工具或媒体服务器里排除以 `.reelay-` 开头的目录（多数工具的排除规则可写 `.reelay-*`，或直接忽略隐藏目录），避免把还没整理的文件提前刮削入库。
- **直接复用 TMDB 规范目录名**：Reelay 默认命名模板会在作品文件夹名写入 `[tmdbid=…]`（与 Jellyfin / Emby / MoviePilot 的识别习惯一致），剧集自动分入 `Season 01` 子目录；下游只需同步目录结构，媒体服务器即可高准确率刮削。
- **与其他整理工具共存时避免重复移动**：如果同一网盘上还运行着 MoviePilot 等自动化工具，不要让它们同时监控并重命名 Reelay 正在写入的目录，各自管理不同目录或仅由一方负责整理，避免文件被中途移走导致冲突。
- **控制 115 接口请求节奏**：多个工具共用同一个 115 账号时，建议在 Reelay「设置 → 115 网盘」适当调大请求间隔与任务间隔，错开下游全量扫描时间，降低触发 115 风控的概率。

## 外部扩展

把扩展（插件目录，或单个 `*.py` 文件）放进 `compose.yaml` 同目录的 `deploy/plugins/`，它以只读方式挂载到 `/app/data/plugins`，`docker compose restart` 后生效，不用重建镜像。扩展以 Reelay 进程的权限运行，只放你信任的代码；导入失败不影响内置能力，错误显示在管理台「更多 → 扩展插件」页。写法见 [插件开发](plugins.md)。

## 健康检查与故障恢复

健康检查写在镜像里（`python -m reelay.core.health`，默认检测间隔为 `30s`，按容器里运行的进程自动识别检查对象；`compose.yaml` 里分别写明了 `worker` 与 `web`）：

- **worker**：主进程心跳与消息源循环的心跳在 30 秒内有更新，且没有执行超时后仍停不下来的任务（每个阶段一次执行有时长上限，超时后从这一阶段继续；转存已发出的只核验、不重发）。只反映进程是否正常运行：还没配置或登录 Telegram、Telegram 暂时断开时主进程照常运行、原地等待，仍是 healthy，账号问题看「运行状态与连接」与下表的告警；
- **web**：直接请求管理服务监听的地址与端口（按 `REELAY_WEB_HOST` / `REELAY_WEB_PORT` 及兜底 `REELAY_HOST` / `REELAY_PORT` 确定，不经 `HTTP_PROXY` 等代理），只检查 API 自身，不代表主进程在线或 115 凭证可用；
- **单进程合设（`all`）**：容器以 `--with-web` 或 `REELAY_WITH_WEB=1` 运行时，默认健康检查会自动识别为合设模式（也可显式执行 `python -m reelay.core.health all`），同时检查上述 `worker` 与 `web` 两项状态，全部正常才报告 healthy。

`restart: unless-stopped` 只在进程退出时重启容器；unhealthy 本身不会触发重启，需要时配合 autoheal 之类的工具。

桌面端点顶栏右侧的状态按钮打开「运行状态与连接」，显示主进程心跳、配置是否已被主进程采用、各项连接状态，以及通知投递的积压与失败；当前版本号显示在「更多」菜单底部（手机上在「更多」抽屉底部），报告问题时请一并附上。以下故障会通过控制 Bot 告警一次，恢复后再通知（告警经持久化队列投递，重启不丢；Telegram 断开期间发不出的告警，恢复后补发并注明发生时间）：

| 故障 | Reelay 的处理 |
| --- | --- |
| 115 登录失效 | 暂停转存与整理（识别照常），任务原地等待、不消耗重试次数；在管理台重新扫码后 30 秒内自动继续 |
| 115 风控（访问上限、操作频繁、要求验证账号） | 所有 115 请求暂停 `p115.risk_cooldown_sec`（默认 1 小时），转存与整理暂停，任务到点自动继续、不算失败；被风控拒绝的转存在冷却结束后先读回暂存目录，确认没有转存才重发；冷却期间重启主进程也会接着冷却 |
| Telegram 断开，或还没配置、登录，超过 `telegram.alert_after_sec`（默认 120 秒） | 告警，恢复后的通知写明断开了多久。断开后（连接被重置、没有回应）主进程自己重新连接，连不上时每 30 秒再试，不用重启；没配置、没登录或 Token、API ID / Hash 填错时也原地等待，在管理台改好后约 2 秒内自动接上（填错被拒时重试间隔逐次加倍，最长 5 分钟）。个人号会话失效或需要切换账号时，可直接在管理台「设置 → Telegram」网页扫码或验证码重新登录：后台在独立临时会话完成登录后原子替换 `data/userbot.session`，监听源自动检测到变更并**热切换**（退避等待期间也会立即唤醒重连），**无需重启 `worker`**。控制 Bot 遇 `AuthKeyDuplicatedError` 等会话失效错误时，会自动清理旧 `data/controlbot.session` 并用 Bot Token 重建会话；终端备选登录 `python -m reelay.login` 遇失效会话也会自动清理并重登。监听启动或重新连上时，按每个来源已收到的最大消息 ID 补拉停机或断开期间的消息（默认每个来源最多 200 条、7 天内） |
| 转存后 115 迟迟没有落地 | 任务转「待人工」，后台自动只读复查（5 分钟起，间隔加倍，24 小时内），通过后照常整理。复查期间不打扰；连续 3 次核验结果都没有变化（如一个文件都没到）时提前提醒，大约在转存后半小时，后台仍继续复查；24 小时仍未通过、之前又没提醒过的，这时通知 |
| 配置文件写错 | 继续使用上一个有效版本，「运行状态与连接」与设置页显示出错的文件和原因；修正文件之前管理台不能保存 |

**设置何时生效**：多数设置保存后约 1 秒生效；在管理台「设置 → Telegram」网页重新登录个人账号后会自动**热切换**生效，无需重启 `worker`。并发数与日志级别在主进程启动时读取，控制 Bot 与 Telegram 账号的 API / Token / `owner_id` 设置在连上时读取（还没连上时改好会自动用上），已连接后再修改这些项需执行 `docker compose restart worker`。

**停止与重启**：停止时会等待进行中的请求结束，Compose 留出 120 秒。被强制终止也没关系，下次启动从已保存的检查点继续；转存结果不明的任务只核验，不会重发。

## 常用命令

```bash
docker compose ps                          # 状态与健康检查
docker compose logs --tail=100 worker web  # 最近日志（也可以在管理台「更多 → 运行日志」查看）
docker compose restart worker              # 改了需要重启的设置后
docker compose run --rm --no-deps -it worker python -m reelay.login   # 命令行备选重登 Telegram（日常推荐在管理台「设置 → Telegram」网页登录）
docker compose down                        # 停止并删除容器，数据卷保留
```
