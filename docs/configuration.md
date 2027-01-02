# 配置参考

[文档首页](README.md) · [使用指南](user-guide.md) · [常见问题](faq.md)

不确定某个设置该怎么选时，先看 [处理方式组合](user-guide.md#选择适合你的处理方式)。本页用于查字段，不必从头填完。

所有设置都能在管理台修改，保存后约 1 秒生效（个别项注明需要重启主进程）。本页是完整的字段说明，日常使用不需要逐项阅读，遇到具体问题时按目录查找即可。

- [系统配置](#系统配置system)：[目录与来源](#目录与来源save_dirs--sources--providers) · [识别与决策](#识别与决策defaults--sources) · [AI 能力](#ai-能力ai) · [版本偏好](#版本偏好release) · [转发、审批提醒、定时](#转发审批提醒定时) · [AI 服务与 TMDB](#ai-服务与-tmdbllm--tmdb) · [Telegram](#telegramtelegram) · [115 请求限速](#115-请求限速p115) · [网络代理](#网络代理proxy) · [运行参数](#运行参数runtime)
- [插件配置](#插件配置plugins) · [订阅与不再接收的作品](#订阅与不再接收的作品) · [密钥](#密钥) · [运行文件位置](#运行文件位置) · [环境变量](#环境变量)

设置分四类：

| 类别 | 存放位置 | 在哪里改 |
| --- | --- | --- |
| **系统配置** | `data/config.yaml` 的 `system:` | 管理台「设置」各页 |
| **插件配置** | `data/config.yaml` 的 `plugins.<插件名>`：`enabled` 开关与该插件的设置 | 管理台「更多 → 扩展插件」页，每个插件一张卡片 |
| **密钥** | `data/secrets.json`（权限 600，不进配置文件） | 管理台「设置」：只显示是否已设置，可替换或清除，读不回原值 |
| **固定，不可配置** | 代码常量 | 不提供配置项，见 [运行文件位置](#运行文件位置) |

管理台按页保存，原子写入 `data/config.yaml`；也可以直接编辑这个文件，运行中的 Worker 约 1 秒内采用新配置。保存时会核对读取时的配置版本，期间被其他页面或进程改过就拒绝保存，重新加载后再改。文件改坏时继续使用上一个有效版本，顶栏「运行状态与连接」与设置页显示出错的文件和原因；这期间管理台不能保存（不会覆盖你的文件），修正文件后恢复。完整示例见 [`config.example.yaml`](../config.example.yaml)。

所有字段都有默认值，下表只列默认值和含义；`sources[]` 中的条目可覆盖 `defaults` 里的任何字段。

```yaml
system:
  save_dirs: {电影: "123", 剧集: "456", 默认: "0"}
  defaults: {approval_mode: manual, save_to: 默认}
  sources: [{bot: "@some_bot"}]
  llm: {base_url: "", model: gpt-4o-mini}
  # …其余系统配置
plugins:
  organizer: {enabled: true, conflict: manual, naming: {...}}
  daily_report: {enabled: true, narrative: true}
  # …其余插件
```

## 系统配置（`system`）

### 目录与来源（`save_dirs` / `sources` / `providers`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `save_dirs` | `电影`、`剧集`、`动漫`、`默认` 都指向 `0` | 目录别名 → 115 目录 CID（十进制字符串）。必须至少有一个；`0` 表示根目录，配置前都会存到根目录，请先改成实际目录 |
| `sources[].bot` | — | 要监听的 `@username` 或数字 ID，不区分大小写；也可以写成列表（如 `["@a", "@b"]`），列表里的来源共用这张卡片的设置。一个来源只能出现在一张卡片里 |
| `sources[].*` | 同 `defaults` | 来源级覆盖：确认方式、保存目录、解析器、过滤规则、偏好等 |
| `providers.source` | `telegram` | 消息源 Provider |
| `providers.notify` | `[console]` | 通知渠道列表；`console` 在配置了控制 Bot 时发到 Telegram，否则写日志 |

### 识别与决策（`defaults` / `sources[]`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `approval_mode` | `manual` | 确认方式：`manual` 人工确认，每条符合要求的资源都等你确认；`auto` AI 处理，识别与规则都通过就直接转存，低置信度、TMDB 未匹配、LLM 降级等拿不准的仍转人工 |
| `bot_notify` | `true` | Bot 通知，与确认方式无关：推送审批卡片（可在 Telegram 直接确认）与入库通知；关闭后在管理台「检片台」或「更多 → 批量待审批」处理，转存或整理出问题的提醒照常发送 |
| `subscriptions_only` | `false` | 仅处理订阅：开启后，未匹配到有效订阅的资源直接忽略，不进入待审批。全局默认在「基础 → 默认处理方式」设置，来源卡片可单独开关；未设置时继承全局 |
| `save_to` | `默认` | 默认保存到的目录别名 |
| `parser` | `llm` | `llm` 或 `regex`。`llm` 会把规则识别的结果作为参考一起交给 AI；LLM 不可用、超时重试后仍失败或输出非法时降级 regex 并强制人工确认 |
| `parse_rules` | 无 | 来源自己的识别规则，按字段写 Python 正则（多行模式）：`title`、`year`、`season`、`episodes`、`resolution`、`size`，取第一个捕获组；`episodes` 逐处匹配后合并，单集用一个捕获组，区间用命名组 `start` 与 `end`，只有 `end` 时表示第 1 集到 end。没写或没匹配到的字段用通用规则。管理台来源卡片的「识别规则」可读取频道最近的消息，由 AI 起草并试跑 |
| `llm_response_format` | `json_schema` | 不支持结构化输出的兼容接口改为 `json_object`（仍做本地严格校验） |
| `decision` | `subscription` | 放行方式：`default` 只按规则；`subscription` 在规则之上让订阅剧集的新集自动放行；`llm` 再按 `preferences` 的自然语言偏好（并参考该来源近期的批准与忽略）决定是否收藏。三种都只决定放不放行，保存位置由 `save_to` 与二级分类决定；识别可靠、TMDB 已匹配且消息里的集都已入库的直接跳过 |
| `storage` | `p115` | 存储 Provider。内置只有 115；自定义存储见 [插件开发](plugins.md) |
| `preferences` | `""` | 例："只要 4K 或 1080p 的国产剧和日本动画，综艺不要"。想让它变成确定性规则，用管理台「用一句话生成规则」（不超过 10000 字） |
| `confidence_threshold` | `0.5` | 低于该值转人工。置信度由标题/类型/年份是否齐全、TMDB 是否匹配计算，不采信 LLM 自报值（0–1） |
| `episodes_from` | `share` | `share`：以分享内文件名为准，转存未入库的所有集；`message`：只转存消息声明的集 |
| `include_subtitles` | `true` | 外挂字幕伴随转存与整理开关：开启后自动将分享目录（同目录及 `Subs` / `Subtitles` / `Sub` / `字幕` 子目录）和 ed2k 链接中与本次选中正片视频配对的 `.ass`、`.ssa`、`.srt`、`.sup`、`.vtt`、`.sub`、`.idx` 字幕随正片转存并纳入落地核验，随后由整理插件按 Jellyfin / Emby 规范保留语言或双语标签（如 `.chs.ass`、`.zh-Hans.srt`）归档到同目录；不影响视频选集、多正片判定、清晰度评估、去重与在库统计，暂存重名字幕自动跳过不阻断正片，`.idx`/`.sub` 成对保护。可在 `sources[].include_subtitles` 按来源覆写 |
| `filters.must_have` | `[]` | 正文或链接必须包含其一，否则跳过（且不调用 LLM） |
| `filters.block_keywords` | `[]` | 正文命中任一则跳过（且不调用 LLM） |
| `filters.allow` | `[]` | 条件列表，命中任一条才收；空表示不限。条件字段 `media_type`（movie/tv/anime）、`genre_ids`（TMDB 类型 ID）、`origin_country`（两位代码），写法同二级分类：同一条件内为"且"，逗号分隔为"或"（至多 50 条） |
| `filters.deny` | `[]` | 条件列表，命中任一条就不收（至多 50 条） |
| `filters.min_resolution` | 不限 | `480p` / `720p` / `1080p` / `2160p`；低于则不收，清晰度未知时转人工 |
| `forward` | 继承全局 | 来源级转发覆盖，见下 |

通过忽略与过滤检查后，无论哪种确认方式，低置信度、TMDB 已启用但无可信匹配、LLM 降级的资源都会转人工。`allow` / `deny` / `min_resolution` 在识别与 TMDB 补全之后按字段判断，管理台「用一句话生成规则」会把一句话偏好起草成这些规则，确认后才写入。

**版本提示**：「仅处理订阅」自 **v1.5.0** 起支持，早于 v1.5.0 的版本没有这个设置。操作示例见 [使用指南](user-guide.md#仅处理订阅)，发布记录见 [更新日志](../CHANGELOG.md)。

**仅处理订阅**与「规则 + 订阅放行」不同：后者只让已订阅的新集更容易自动转存，不排除未订阅作品；`subscriptions_only: true` 则先做硬性过滤，不受确认方式或放行方式影响。

- 必须通过 TMDB 确认作品身份，并匹配订阅的季。未订阅、订阅已取消或结束、无法确认属于有效订阅的资源都直接忽略；未配置 TMDB 或匹配失败时也不会进入待审批。
- 「仅提醒、不自动放行」的订阅仍有效；匹配后继续遵守原有的过滤、置信度、去重与审批规则，并不是一律自动转存。
- 未指定单季的多季合集，必须每一季都有有效订阅，否则整条忽略；只确定一季时，转存范围限定为该季。
- 仍需先识别消息并按配置进行 TMDB 匹配、分享探测，才能判断是否订阅；被忽略的消息保留任务记录与原因，不转发、不发送识别或审批通知。
- 来源省略该字段时继承全局，显式 `false` 可覆盖全局 `true`。开关变更只影响新接收的任务，不会清理已有待审批或中止已经开始的转存；新增订阅也不会自动重放已忽略的消息。

### AI 能力（`ai`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `ai.examples` | `3` | 识别时取同一来源最近几条人工修正作为提示词示例（0–10，0 关闭） |
| `ai.history` | `20` | `decision: llm` 时附上同一来源最近几条人工批准与忽略（0–100，0 关闭）；忽略只参考同一部作品，分享已失效、或消息里的集都已入库时的忽略不算在内。AI 的结论和理由写在任务的处理过程里 |
| `ai.assist` | `true` | 分享清单按规则无法确定要转存哪些文件时（文件名认不出集号或季号、同一季同一集多个文件、电影多个正片候选、消息只写了集数而分享跨多季），先让 AI 给方案；方案按同一套规则校验，不过才转人工 |
| `ai.advice` | `true` | 待审批附建议动作（批准 / 忽略 / 需要你看一下）与理由；动作由规则决定，AI 只负责措辞 |
| `ai.suggest_auto.min_decisions` | `20` | 某来源人工确认满这么多次后才评估是否建议「改为 AI 处理」（5–500） |
| `ai.suggest_auto.approve_rate` | `0.9` | 批准率不低于该值（0.5–1） |
| `ai.suggest_auto.max_correct_rate` | `0.1` | 被修正识别结果的比例不高于该值（0–1） |

建议只是提示，切换确认方式需要你在管理台确认。

### 版本偏好（`release`）

在管理台「设置 → 识别与确认」修改；同一页还有置信度阈值、AI 能力与审批提醒。

同一集（或同一部电影）有多个版本时，待审批的推荐版本与洗版（`plugins.organizer.conflict: upgrade`）都按这里比较：偏好的字幕 → 清晰度 → HDR → 偏好的音轨 → 偏好的片源 → 体积。列表顺序即优先级。

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `release.prefer_subtitles` | `[chs, cht]` | `chs` 简体 / `cht` 繁体 / `eng` / `jpn` / `kor`；空表示不看字幕 |
| `release.prefer_audio` | `[]` | `mandarin` / `cantonese` / `english` / `japanese` / `korean` |
| `release.hdr` | `any` | `any` 不在意 / `prefer` 优先 HDR、杜比视界 / `avoid` 避开 |
| `release.prefer_sources` | `[]` | `remux` / `bluray` / `web-dl` / `webrip` / `hdtv` / `dvd` |

消息没写的项：推荐版本时按"不符合偏好"计；洗版会删除旧文件，用严格比较——库中文件已知符合偏好而新文件没写时不替换。

### 转发、审批提醒、定时

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `forward.enabled` | `false` | 识别成功后按模板转发 |
| `forward.target` | `""` | 转发目标（控制 Bot 需能向其发消息） |
| `forward.template` | `{title} ({year}) {resolution}\n{link}` | 可用字段 `{title}` `{year}` `{resolution}` `{size}` `{link}` |
| `approval.timeout_hours` | `24` | 待审批超过该时长视为超时 |
| `approval.on_timeout` | `remind` | `remind` 提醒；`skip` 超时直接忽略 |
| `approval.reminder` | `digest` | `digest` 把所有超时任务合并成一条汇总；`card` 逐条重推确认卡片 |
| `approval.max_reminders` | `3` | 每条最多提醒次数，之后不再提醒但仍保留在待审批；`0` 不限（0–100） |
| `schedule.daily_hour` | `9` | 每日系统事件（日报、追更巡检）发送的本地小时；进程启动时会先等停机期间补拉的消息解析完（最多 15 分钟） |

### AI 服务与 TMDB（`llm` / `tmdb`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `llm.base_url` | 空 | OpenAI 兼容接口地址，留空用 OpenAI 官方地址 |
| `llm.model` | `gpt-4o-mini` | 模型名。管理台打开时用已保存的密钥从接口获取模型列表，只能从列表中选择（直接编辑配置文件不受限制） |
| `llm.reasoning_effort` | 空 | 推理强度，随每次请求作为 `reasoning_effort` 发送：`none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`；留空不传，由模型决定。各家支持的取值不同（如 DeepSeek 只认 `low` / `high` / `xhigh` / `max`），管理台会检测当前模型支持哪些并禁用其余选项；请求因推理强度被拒时自动去掉这个参数重发，不会让识别失败 |
| `tmdb.base_url` | 空 | 留空用 `https://api.themoviedb.org/3`；国内该域名常被 DNS 污染，可以配置[网络代理](#网络代理proxy)，或改用官方备用域名 `https://api.tmdb.org/3`、自己的反向代理 |
| `tmdb.language` / `tmdb.timeout` | `zh-CN` / `10` | TMDB 匹配语言与超时秒数（超时 1–60 秒） |

AI 接口密钥与 TMDB key 是密钥，见 [密钥](#密钥)。改了立即生效。「设置 → AI 与 TMDB」可以用表单里当前的地址获取模型列表（OpenAI 兼容的 `GET /models`），并用当前的地址、模型与推理强度发一条很短的消息测试连通性，不必先保存。

已保存的密钥只发给已保存的地址：表单里的地址与已保存的不同时，要同时填写这个地址的密钥才能获取模型或测试。保存时改了 `llm.base_url` 或 `tmdb.base_url`，原来的对应密钥会一并清除，需要重新填写。

### Telegram（`telegram`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `telegram.owner_id` | 空 | 你的 Telegram 数字 ID；控制 Bot 只服务这个 ID，留空不启用控制 Bot。在管理台「设置 → Telegram」网页登录个人账号时，若此项为空会自动回填为当前登录账号的数字 ID（页内也提供「填入当前账号 ID」快捷按钮）。控制 Bot 还没连上时填好即自动连接，连上后再改需重启主进程 |
| `telegram.backfill_limit` / `backfill_max_days` | `200` / `7` | 监听启动或断线后重新连上时，每个来源最多补拉的停机或断开期间消息条数（`0` 关闭）与最大消息年龄（天）；首次监听的来源不导入历史（条数 0–5000，天数 0–365） |
| `telegram.alert_after_sec` | `120` | 消息源断开（含还没配置或登录 Telegram）多久后告警，从断开的那一刻算起（10–86400） |

**会话登录与自动恢复**：个人监听账号可直接在管理台「设置 → Telegram」通过网页扫码或手机号验证码（含两步验证）登录，也支持命令行 `python -m reelay.login` 作为备选。网页登录会在独立临时文件中完成认证并原子替换 `data/userbot.session`，监听源监测到会话文件变更后会自动**热切换**，无需重启 `worker`。控制 Bot 遇 `AuthKeyDuplicatedError` 等会话失效错误时，会自动清理旧 `data/controlbot.session` 并使用 Bot Token 重新登录。

### 115 请求限速（`p115`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `p115.open_qps` / `cookie_qps` / `share_qps` | `3` / `2` / `1` | 开放平台接口、网页接口、分享与转存接口每秒最多请求数（0.1–20） |
| `p115.risk_cooldown_sec` | `3600` | 触发 115 风控（访问上限、操作频繁、要求验证账号）后所有接口暂停的秒数。冷却期间转存与整理暂停，任务到点自动继续，不算失败、不消耗重试次数；主进程重启后接着冷却。115 说上一个操作还没执行完（如同一时间只处理一个删除）不算风控，只是这一个操作 30 秒后自动重试（60–86400） |
| `p115.task_interval_sec` | `0` | 相邻两个任务开始转存/整理至少隔几秒，`0` 不限制。所有并发任务共用这一个间隔，保存后立即生效。一批任务同时入库时，它们发给 115 的请求会挤在一起，同一账号上的其他程序（如 MoviePilot、strm 工具）容易被限流，这时可以设成 5～30 秒把入库拉开。间隔没到的任务留在原阶段排队，不占并发数、不算失败；风控冷却或凭证恢复后积压的任务也按间隔逐个开始。只影响转存与整理，不影响识别；转存待核验的自动复查也按间隔排队（0–3600） |

115 的登录态在「设置 → 115 网盘」扫码获得，保存在 `data/115_credentials.json`。

### 网络代理（`proxy`）

国内网络连不上 Telegram、TMDB、AI 服务或 GitHub 时，让它们经 HTTP 或 SOCKS5 代理连接（Clash、mihomo、v2rayN 等客户端的 HTTP 端口或混合端口都可以用）。115 的服务器在国内，始终直连。

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `proxy.url` | 空 | 代理地址，如 `http://192.168.1.2:7890`、`socks5://127.0.0.1:1080`；留空不使用代理。需要认证时写成 `http://用户名@地址:端口`，密码是密钥 `proxy_password`，不写在地址里。Docker 部署时 `127.0.0.1` 指容器自己，代理在宿主机或局域网里的其他设备上时填它的局域网地址 |
| `proxy.telegram` | `true` | 监听、控制 Bot、网页/终端登录（`python -m reelay.login`）与读取 telegra.ph 页面走代理 |
| `proxy.tmdb` | `true` | TMDB 走代理 |
| `proxy.ai` | `true` | AI 服务走代理；用国内的 AI 服务或本地模型时可以关掉 |
| `proxy.github` | `true` | 检查新版本（插件 `update_check`）时访问 GitHub 走代理 |

TMDB、AI 服务与 GitHub 保存后立即生效；Telegram 还没连上时改好约 2 秒内就会用上，已经连上后再改需要重启主进程。没开代理的服务按原来的方式连接：TMDB、AI 与 GitHub 仍会使用环境变量 `HTTP_PROXY` / `HTTPS_PROXY`，Telegram 直连。

「设置 → 网络代理」的「测试代理」用表单里当前的地址经代理连一次开启的服务，不必先保存：Telegram 只与数据中心建立连接，不登录；TMDB、AI 服务与 GitHub 有回应就算连得上。和 AI 密钥一样，已保存的代理密码只发给已保存的地址，保存时改了 `proxy.url` 会清除密码。

### 运行参数（`runtime`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `runtime.concurrency` | `3` | 同时处理的任务数：识别与转存各有一条队列，各自最多同时处理这么多（重启主进程生效）（1–20） |
| `runtime.log_level` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR`（重启主进程生效） |
| `runtime.task_retention_days` | `180` | 已忽略、已拒绝任务保留多少天：`0` 一直保留，否则 30–3650。每日巡检时删除，之后查不到轨迹、也不再计入来源统计；已入库、失败和待人工处理的任务，以及分享与集的去重记录不受影响；任务删除后，超出补拉范围（至少 30 天）的消息去重记录随后清理。升级前配置文件里已写明的值（包括 `0`）保持不变 |

## 插件配置（`plugins`）

每个插件的设置在 `plugins.<插件名>` 下，`enabled` 是开关（不写时按插件声明的默认状态，内置插件都默认开启）。没有设置项的插件（如 `tmdb_enrich`、`share_probe`、`telegraph_links`、`failure_explainer`）只有开关。外部插件的设置同样放在这里，见 [插件开发指南](plugins.md)。

### 媒体库整理（`plugins.organizer`）

转存前按目录方式决定存放位置，转存完成后按命名模板建目录、改名、移动并读回核验；两步共用一个开关。

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `plugins.organizer.layout` | `category` | 目录方式：`category` 二级分类（规则见下）；`media_type` 按媒体类型（按 `type_dirs`）；`none` 不分类，直接放在来源的保存目录下 |
| `plugins.organizer.type_dirs` | `{movie: 电影, tv: 剧集, anime: 动漫}` | 按媒体类型时的文件夹名（单层）。类型为动漫或题材含动画（16）的作品放进 `anime`；`anime` 留空则不单独分，按电影 / 剧集归入 |
| `plugins.organizer.naming.movie` / `tv` | 见示例 | 受限 Jinja2 路径模板（不超过 4000 字符），变量与 MoviePilot 的重命名格式一致：`title` `original_title` `name` `en_name` `year` `tmdbid` `season` `episode` `season_episode` `part` `videoFormat` `videoCodec` `audioCodec` `resourceType` `effect` `edition` `releaseGroup` `fileExt`（含点）`original_name`（原文件名）；电影的季集为空；`en_title` `season_year` `imdbid` `doubanid` `episode_title` `episode_date` `customization` 暂为空；过滤器：`default` `lower` `upper` `replace` `trim` `join` `length` `pad2` |
| `plugins.organizer.conflict` | `manual` | 库里已有同一集 / 同一部的文件时：`manual` 转人工，在管理台选择删除本次转存的文件或覆盖保存；`skip` 保留旧文件、新文件进回收站；`suffix` 新文件加「 (2)」并存；`upgrade` 洗版——按 `release` 版本偏好比较，新文件比库里同一位置的每个旧版本都好才替换（旧文件都进回收站），否则同 skip。同一位置指按命名模板渲染出的名字一致：花絮、预告、分段（CD2 等）各算各的；命名模板里带发布组时，发布组不同的版本各自保留 |

开启 `include_subtitles` 时，伴随转存的外挂字幕（`.ass` / `.ssa` / `.srt` / `.sup` / `.vtt` / `.sub` / `.idx`）会由 `Organizer` 按 Jellyfin / Emby 规范重命名并归档到与对应正片相同的目标目录，自动保留或提取语言与双语标签（如 `.chs.ass`、`.zh-Hans.srt`），并与主视频的冲突裁决（`skip` / `suffix` / `replace`）同步联动。

二级分类的规则随插件发布（[`reelay/plugins/organizer/category.yaml`](../reelay/plugins/organizer/category.yaml)），不在配置文件里，管理台只读展示。匹配方式与 MoviePilot 相同：TMDB 类型为电影的按 `movie`、剧集（含动漫、纪录片、综艺）按 `tv`，从上到下取第一个满足全部条件的分类；条件字段 `genre_ids`（TMDB 题材 ID）、`origin_country`（两位国家/地区代码）、`release_year`（年份，可写 `2000-2010`），逗号分隔为"或"；没有条件的分类遇到即命中（放在最后就是兜底）；作品缺少条件用到的信息时该分类不命中，都不命中时直接放在保存目录下。

分类结果（二级分类的一级，或按媒体类型的文件夹）与某个 `save_dirs` 别名相同时，转存根目录跟随它；否则在来源指定目录下创建完整路径。审批时（管理台、MCP）手动选择的目录优先：与分类结果不同时直接存入该目录，不再套用分类子目录；不选则按分类自动存放，待审批卡片与 Telegram 审批卡片显示网盘中的实际路径（如 `/测试/剧集/国产剧集`；主进程读取到目录路径之前显示「别名/分类」）。

### 其他插件

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `plugins.share_probe.enabled` | `true` | 只有电驴链接的消息不访问 115，按链接里的文件名与大小得出季、集、大小与版本。识别后只读查询 115 分享：过期、取消或违规的分享在待审批标为「分享无法访问」并建议忽略；消息没写集数的剧集再列出分享内容，显示实际的季、集与大小（跨多季时如「S01–S03 · 30 集」），并提前标出文件名无法识别季集等转存时会转人工的情况。最多同时读 3 个分享，请求频率按 `p115.share_qps` 限制，单个分享最多列 20 个目录，115 风控冷却期间不读；修正识别（链接、类型、季）后自动重读；消息没写分辨率、片源、大小时，同一次查询顺带按根目录里的视频补（文件名，或 115 识别的清晰度） |
| `plugins.tmdb_enrich.enabled` | `true` | 识别后匹配 TMDB 补全规范元数据与海报；TMDB 的地址、语言与 key 是系统配置 |
| `plugins.telegraph_links.enabled` | `true` | 消息里没有可转存的链接（按任务所用存储的提取规则，默认是 115 分享与电驴链接）、但附了 telegra.ph 页面时，读取页面（每条最多 3 个）取出其中的链接；补访问码时保留原链接的域名；经 `proxy.telegram` 的代理设置访问 |
| `plugins.episode_tracker.track_all` | `true` | 自动跟踪最近有新集入库的剧，只报告断档和 TMDB 已播未入库的新集 |
| `plugins.episode_tracker.lookback_days` | `30` | 自动跟踪的时间窗口 |
| `plugins.daily_report.narrative` | `true` | 配置了 AI 时，日报开头附一段 AI 按统计事实写的提醒，数字版保留 |
| `plugins.update_check.enabled` | `true` | 检查新版本：查询 GitHub 上的最新正式版（最多每 6 小时一次），有新版本时管理台右上角提示一次、桌面端顶栏常驻新版本号，在「更多 → 版本更新」页查看更新说明与升级方法；源码部署可以确认后一键升级（见[部署与运维](deployment.md#版本升级与回滚)），Docker 部署需自己拉取新镜像；不会自动升级。关掉后不再访问 GitHub |
| `plugins.update_check.notify` | `true` | 每天随日报的时间检查一次，发现新版本时控制 Bot 提醒，每个版本只提醒一次 |

## 订阅与不再接收的作品

订阅与「不再接收」的作品是用户数据，存在数据库（`data/reelay.db`）里，不在配置文件里：在管理台（检片台、任务详情与「追剧订阅」）、Telegram（审批卡片的「追剧并转存」「不再接收」，`/subs`、`/ignored`）或 MCP 里管理，改动不会改变配置版本。

- **剧集订阅**：片名、季、总集数（可选）、TMDB ID（可选）与是否自动放行。缺集巡检从第 1 集开始检查；自动放行时，`decision` 为 `subscription` 或 `llm` 的来源里同一 tmdbid（没有时按 TMDB 规范片名）、同一季的新集直接转存。仍要求 TMDB 匹配、置信度达标、过滤规则无疑问、消息里的集未全部入库；消息没写季集时以读取分享（`share_probe`）的结果确认季，跨多季的合集不放行，消息没写季号时转存只取订阅的那一季。播完且全部入库后自动结束。
- **不再接收的作品**：片名、TMDB ID（可选）与类型（电影 / 剧集）。识别后同一 tmdbid 与类型（没有 tmdbid 时按 TMDB 规范片名）的消息直接忽略。

## 密钥

在管理台「设置」中填写，保存即生效；页面只显示「已设置 / 未设置」。控制 Bot Token 与 Telegram API ID / Hash 在对应的连接（控制 Bot、监听）还没连上时填写或改正会自动采用，不用重启；连上之后再改需要重启主进程。

| 名称 | 在哪一页 | 说明 |
| --- | --- | --- |
| `llm_api_key` | AI 与 TMDB | AI 接口密钥；未设置时识别降级为规则匹配并且每条都转人工。改了 `llm.base_url` 时自动清除 |
| `tmdb_api_key` | AI 与 TMDB | TMDB v3 API Key 或 v4 Read Access Token。改了 `tmdb.base_url` 时自动清除 |
| `telegram_api_id` / `telegram_api_hash` | Telegram | 个人账号的 Telegram API 凭证 |
| `control_bot_token` | Telegram | 控制 Bot 的 token |
| `proxy_password` | 网络代理 | 代理的认证密码，`proxy.url` 里写了用户名时才使用。改了 `proxy.url` 时自动清除 |
| `web_password` | 运行与安全 | 管理台登录密码，只保存 PBKDF2 摘要，至少 8 个字符。第一次打开管理台时设置（局域网里用 IP 地址打开的设备也可以）；设置之前，除首次设置外的接口只接受本机地址。修改或清除要先输入当前密码，修改后其他已登录的页面需要重新登录。登录会话保存在数据库里，有效期 7 天，Web 重启不影响。忘记密码时删掉 `data/secrets.json` 里的 `web_password` 一项，再打开管理台重新设置 |
| `mcp_token` / `mcp_readonly_token` | 运行与安全 | MCP 访问令牌（读写 / 只读）。外部 Agent 在请求头 `Authorization: Bearer <令牌>` 里带上它访问 `/mcp`；只读令牌看不到写操作工具。至少 24 个字符，两个不能相同，管理台可随机生成。两个都没设置时 `/mcp` 关闭。与 Web 登录密码相互独立 |

## 运行文件位置

以下位置固定，不提供配置项；备份或迁移时整体复制 `data/` 即可（Docker 为数据卷 `/app/data`）。

| 文件 | 说明 |
| --- | --- |
| `data/config.yaml` | 系统配置与插件配置 |
| `data/secrets.json` | 密钥 |
| `data/reelay.db` | SQLite 数据库（勿放在网络文件系统） |
| `data/userbot.session` / `data/controlbot.session` | 个人账号与控制 Bot 的 Telegram 会话（网页重新登录会原子替换 `userbot.session` 并热切换；控制 Bot 遇 `AuthKeyDuplicatedError` 等失效错误会自动重建 `controlbot.session`） |
| `data/115_credentials.json` | 115 cookie 与开放平台令牌 |
| `data/reelay.log` | 主进程日志，管理台「运行日志」读取；超过 10 MB 轮转为 `reelay.log.1` … `.5` |
| `data/plugins/` | 外部扩展目录 |
| `data/eval/` | 本地评测样本与报告 |
| `data/upgrade.log` | 源码部署一键升级的命令输出，升级失败时管理台显示末尾几行 |

以下参数也已固定：LLM 瞬时错误重试 2 次（首次间隔 2 秒）、115 凭证探活每 5 分钟（失效暂停期间每 30 秒）、审批超时扫描每小时、115 扫码绑定 TV 设备会话、OAuth 令牌按 2 小时有效期提前 15 分钟刷新。

## 环境变量

只有启动前就要知道、或与部署方式绑定的几项，写在 `.env` 里（参考 `.env.example`）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `REELAY_VERSION` | `latest` | 仅 Docker Compose：使用的镜像版本，如 `1.0.0` |
| `REELAY_WITH_WEB` | 空 | 设为 `1`（或 `true` / `yes` / `on`）时，主进程 `python -m reelay.main` 启用单进程合设模式（等价于 `--with-web`），在同一事件循环内共驻监听、Worker、控制 Bot 与 Web 管理服务（含 SSE 进程内即时唤醒与 `/mcp`），共享单一 `ManagementService` 与 SQLite 连接；容器默认健康检查会自动识别并同时检查 Worker 与 Web 状态。详见 [部署与运维：单进程合设运行](deployment.md#单进程合设运行可选) |
| `REELAY_WEB_HOST` / `REELAY_WEB_PORT` | `127.0.0.1` / `28080` | Web 管理服务监听地址与端口，同时适用于独立 `python -m reelay.web` 与合设模式 `python -m reelay.main --with-web` / `REELAY_WITH_WEB=1`（命令行 `--host` / `--port` 优先；未设置时兜底读取 `REELAY_HOST` / `REELAY_PORT`；Docker 部署对外端口请同步调整 `compose.yaml` 的 `ports`） |
| `REELAY_FORWARDED_ALLOW_IPS` | `127.0.0.1` | 管理台信任哪些反向代理转发的客户端地址（`X-Forwarded-For`），逗号分隔，`*` 表示全部；登录失败限流按真实客户端计数。Docker 部署时填反向代理在容器网络里的地址 |
| `REELAY_MCP_READONLY` | 空 | 设为 `1` 时 MCP 只暴露查询工具（stdio 与 HTTP 都是，HTTP 的读写令牌也降为只读） |
| `REELAY_LOG_LEVEL` | `WARNING` | 仅 MCP stdio（`python -m reelay.mcp_server`）：写到 stderr 的日志级别。主进程的日志级别是系统配置 `runtime.log_level` |
| `VITE_BASE_PATH` | `/` | 构建前端时的子路径前缀（反向代理到子路径时使用） |
