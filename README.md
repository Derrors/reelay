<div align="center">

<img src="docs/assets/readme-hero.webp" width="100%" alt="Reelay — 把 Telegram 里的影视，接力成 115 媒体库">

<br>

[![Release](https://img.shields.io/github/v/release/Derrors/reelay?color=F6B83D&label=release&logo=github&logoColor=1A1405)](https://github.com/Derrors/reelay/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/Derrors/reelay/ci.yml?branch=main&label=CI&logo=githubactions&logoColor=white&color=1F9E8F)](https://github.com/Derrors/reelay/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/ghcr.io-derrors%2Freelay-2496ED?logo=docker&logoColor=white)](https://github.com/Derrors/reelay/pkgs/container/reelay)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
[![License](https://img.shields.io/badge/license-MIT-64748B)](LICENSE)

**简体中文** · [English](README.en.md)

[🎬 产品介绍页](https://derrors.github.io/reelay/) · [📖 在线文档](https://derrors.github.io/reelay/introduction.html) · [🚀 快速开始](https://derrors.github.io/reelay/quickstart.html) · [🧭 使用指南](https://derrors.github.io/reelay/user-guide.html) · [💬 讨论区](https://github.com/Derrors/reelay/discussions)

</div>

---

## Reel + Relay

Reelay 是一个**自托管的 Telegram → 115 资源整理工具**，为 NAS / 家用服务器设计。它用你自己的 Telegram 账号监听指定来源，以 AI 与规则识别片名、季集和版本，经你确认或按规则放行后，完成转存、核验与整理，最终按 Jellyfin / Emby 的命名习惯归档进你自己的 115 网盘。

在网页管理台配置，在网页或 Telegram 中审批、修正与追剧。**Reel**（胶片盘）+ **Relay**（接力）——把资源从嘈杂的消息流，一棒接一棒地送进整齐的媒体库。

> Reelay 不提供资源搜索、全网补集、播放器、网盘挂载或 STRM 生成。媒体服务器如何读取 115 文件，见 [对接 Emby / Jellyfin](https://derrors.github.io/reelay/deployment.html#对接-emby--jellyfin) 与 [完整能力与边界](https://derrors.github.io/reelay/introduction.html)。

---

## 工作流程

<div align="center">
<img src="docs/assets/flow-dark.svg" width="94%" alt="监听 Telegram 消息 → 识别资源 → 审批或按规则放行 → 转存到 115 → 整理入库">
</div>

每一条资源都沿同一条轨道前进：**可看见、可干预、可核验、可回溯**，最终放行权始终在你手里。

---

## 界面预览

管理台采用「胶片检片台」设计，默认深色**暗房**主题，另附暖白**冲印室**主题；支持 `J / K` 切条、`Enter` 直接转存，底部是实时接力轨。以下均为真实界面截图。

<div align="center">
<a href="docs/assets/desk-dark.webp"><img src="docs/assets/desk-dark.webp" width="100%" alt="Reelay 胶片检片台深色界面：待审批队列、AI 判定与 TMDB 匹配、原始消息、底部接力轨"></a>
</div>

<br>

| 🔍 修正 / 详情抽屉 | 📺 追剧订阅轨 | 🎞️ 媒体库海报墙 |
| :---: | :---: | :---: |
| [![修正详情](docs/assets/detail-dark.webp)](docs/assets/detail-dark.webp) | [![追剧订阅](docs/assets/subscriptions-dark.webp)](docs/assets/subscriptions-dark.webp) | [![媒体库](docs/assets/library-dark.webp)](docs/assets/library-dark.webp) |
| TMDB 匹配 · 目录与季集可改 | 35mm 进度轨 · 缺集追踪 | 海报墙 · 评分年份集数 |

<details>
<summary>🌞 查看暖白「冲印室」浅色主题</summary>

<br>

| 深色暗房 | 暖白浅色 |
| --- | --- |
| [![深色](docs/assets/desk-dark.webp)](docs/assets/desk-dark.webp) | [![浅色](docs/assets/desk-light.webp)](docs/assets/desk-light.webp) |

</details>

---

## 功能特性

| 能力 | 说明 |
| --- | --- |
| 🎯 **识别与筛选** | AI / 规则双引擎抽取片名、年份、季集、版本；TMDB 匹配海报与元数据；按来源设置过滤，广告噪音进队列前拦截。 |
| ✅ **审批可控** | 逐条或批量确认，可信来源按规则自动放行；识别有误可修正字段，或在批量待审批页一键批量重新识别。 |
| 📺 **按季追剧** | 订阅后新集自动放行，进度轨追踪缺集并提醒；支持「不再接收」整部作品且可恢复。**v1.5.0 起支持仅处理订阅模式**。 |
| 🛡️ **转存核验** | 先记录检查点再动作，结果不明先读回 115 实际状态；幂等设计避免重复提交。电驴交由 115 云下载，不写入宿主机。 |
| 🗂️ **自动整理** | 分类、命名模板、整理预览与重复版本处理；`S01E08`、`[tmdbid=…]` 命名与配对外挂字幕（`.ass`/`.srt`/`.sup` 等）伴随转存和语言标签归档，贴合 Jellyfin / Emby 刮削习惯。 |
| 🧩 **本地影视库索引** | 内置插件只读扫描本地实体盘 / STRM + NFO，与 115 库合并，用于转存去重、合集剔除与追剧完结判定。 |
| 📱 **多端入口** | Web 管理台、Telegram 控制 Bot、MCP 与插件扩展；三端均支持手动投递 115 分享 / ed2k 链接（裸链接自动回填元数据），手机也能投递、审批、查询与追剧。 |
| 🐳 **部署友好** | MIT 开源，Python 3.12+，Docker 镜像覆盖 `amd64 / arm64`，飞牛 / 群晖 / 绿联 / 极空间均可粘贴 Compose。 |

---

## 本地影视库索引（可选）

已经有 Emby / Jellyfin 片库，或用 MoviePilot 等工具维护 **STRM + NFO** 目录时，可启用内置「本地影视库索引」插件：把宿主机影视库目录以只读方式（`:ro`）同时挂载给 `worker` 与 `web`，Reelay 会增量扫描、解析 NFO 并合并进媒体库，转存前据此去重、剔除合集重复项，追剧进度与完结判定也更准确。

> ⚠️ 请指向**本地实体盘或本地 STRM 目录**，不要直接挂载 CloudDrive2 / rclone 的 115 FUSE 目录——扫描只读取本地元信息与 NFO，不会触发网盘风控。容器默认以 UID `10001` 运行，`0700` 权限目录需按文档配置。完整 Compose 示例见 [部署文档 · 挂载本地影视库目录](https://derrors.github.io/reelay/deployment.html#挂载本地影视库目录可选)。

---

## 快速开始

准备一台可持续运行的设备、Docker Compose **v2.24+**、Telegram 个人账号与 API ID / API Hash、115 账号。AI、TMDB 与控制 Bot 的配置要求见 [完整准备清单](https://derrors.github.io/reelay/quickstart.html#开始前的准备)。

**1. 启动服务**

```bash
mkdir reelay && cd reelay
curl -fsSLO https://raw.githubusercontent.com/Derrors/reelay/main/compose.yaml
docker compose pull
docker compose up -d
```

**2.** 打开 [http://127.0.0.1:28080](http://127.0.0.1:28080) 设置管理台密码，并在「设置」中配置网络代理（按需）、AI / TMDB 与 115 扫码。默认仅监听本机；NAS / 局域网访问见 [打开管理台](https://derrors.github.io/reelay/quickstart.html#2-打开管理台)，**不要直接暴露到公网**。

**3. 网页登录 Telegram 个人账号**

在管理台「设置 → Telegram」填入 API ID / API Hash 并保存，然后直接点**扫码登录**或**手机号验证码登录**（支持两步验证）。登录成功后监听会自动热切换生效，若机主 ID（`owner_id`）为空还会自动回填，无需重启容器。

如需命令行登录，也可作为备选执行：

```bash
docker compose run --rm --no-deps -it worker python -m reelay.login
```

**4.** 配置保存目录与监听来源，先用「人工确认 + 规则判断」测试一条你有权保存的消息，确认入库符合预期后再放开自动规则。

详细步骤与 **NAS 面板一键粘贴 Compose**（飞牛 / 群晖 / 绿联 / 极空间）见 [快速开始](https://derrors.github.io/reelay/quickstart.html)。

---

## 在线文档

| 我想做什么 | 阅读入口 |
| --- | --- |
| 🚀 NAS 快速部署 | [快速开始](https://derrors.github.io/reelay/quickstart.html) · [NAS 面板部署](https://derrors.github.io/reelay/quickstart.html#nas-面板部署) |
| 🧭 配置来源、审批、追剧与整理 | [使用指南](https://derrors.github.io/reelay/user-guide.html) |
| 🔗 串联 CloudDrive2 / STRM 与 Emby / Jellyfin | [对接 Emby / Jellyfin](https://derrors.github.io/reelay/deployment.html#对接-emby--jellyfin) |
| 🧩 挂载本地影视库索引 | [部署 · 本地库目录](https://derrors.github.io/reelay/deployment.html#挂载本地影视库目录可选) |
| ❓ 排查页面、消息或转存问题 | [常见问题](https://derrors.github.io/reelay/faq.html) |
| ⚙️ 参数、升级与备份 | [配置参考](https://derrors.github.io/reelay/configuration.html) · [部署与运维](https://derrors.github.io/reelay/deployment.html) |
| 🤖 Bot、自然语言或 MCP | [Telegram 与 Agent](https://derrors.github.io/reelay/agents.html) |
| 🏗️ 内部机制与扩展开发 | [架构设计](https://derrors.github.io/reelay/architecture.html) · [插件开发](https://derrors.github.io/reelay/plugins.html) |

---

## 使用须知与贡献

- 文档跟随源码更新，**未发布功能不代表正式镜像已支持**，以 [Releases](https://github.com/Derrors/reelay/releases) 与 [更新日志](CHANGELOG.md) 为准。
- AI 功能会向你配置的接口发送相关内容，第三方服务可能收费；数据目录含密钥与登录会话，请妥善备份、勿公开上传。
- 只处理有权使用的内容；自动化可能触发 Telegram 账号限制或 115 风控，使用前请阅读 [免责声明](DISCLAIMER.md)。

欢迎在 [Discussions](https://github.com/Derrors/reelay/discussions) 交流来源规则与使用经验，或提交 Issue / PR；开发规范见 [贡献指南](CONTRIBUTING.md)，安全问题请按 [安全政策](SECURITY.md) 私下报告，反馈时不要附带密钥、Cookie 或会话文件。

<div align="center">

**[🎬 产品介绍页](https://derrors.github.io/reelay/)** · **[⭐ Star](https://github.com/Derrors/reelay)** · **[📖 文档](https://derrors.github.io/reelay/introduction.html)**

[MIT](LICENSE) © Derrors · Reel + Relay

</div>
