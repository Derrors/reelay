<div align="center">

<img src="docs/assets/readme-hero.webp" width="100%" alt="Reelay — 把 Telegram 消息接力成 115 媒体库">

<br>

[![Release](https://img.shields.io/github/v/release/Derrors/reelay?color=F6B83D&label=release&logo=github&logoColor=1A1405)](https://github.com/Derrors/reelay/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/Derrors/reelay/ci.yml?branch=main&label=CI&logo=githubactions&logoColor=white&color=1F9E8F)](https://github.com/Derrors/reelay/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/ghcr.io-derrors%2Freelay-2496ED?logo=docker&logoColor=white)](https://github.com/Derrors/reelay/pkgs/container/reelay)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
[![License](https://img.shields.io/badge/license-MIT-64748B)](LICENSE)

**简体中文** · [English](README.en.md)

[🎬 产品介绍页](https://derrors.github.io/reelay/) · [📖 在线文档](https://derrors.github.io/reelay/introduction.html) · [🚀 快速开始](https://derrors.github.io/reelay/quickstart.html) · [🧭 使用指南](https://derrors.github.io/reelay/user-guide.html) · [🧩 插件开发](https://derrors.github.io/reelay/plugins.html) · [💬 社区讨论](https://github.com/Derrors/reelay/discussions)

</div>

---

## 🎞️ 一条胶片，五次接力

Reelay 是一个**自托管的 Telegram → 115 资源整理工具**，为 NAS / 家用服务器而生。它用你自己的 Telegram 账号监听来源，AI 与规则识别片名、季集和版本，经你审批或按规则放行后，转存、核验并整理进自己的 115 网盘，再按 Jellyfin / Emby 的习惯归档。

**Reel**（胶片盘）+ **Relay**（接力）——把资源从嘈杂的消息流，一棒接一棒地送进整齐的媒体库。

<div align="center">
<img src="docs/assets/flow-dark.svg" width="92%" alt="监听 Telegram 消息 → 识别资源 → 审批或按规则放行 → 转存到 115 → 整理入库">
</div>

> 🎬 **先看效果**：打开 [产品介绍页](https://derrors.github.io/reelay/)，沉浸式浏览完整设计与交互。

---

## ✨ 核心能力

<table>
<tr>
<td width="33%" align="center">

🎯 **识别与筛选**

AI / 规则双引擎解析片名、年份、季集与版本，TMDB 匹配海报与元数据；按来源设置过滤，广告噪音进队列前拦下。

</td>
<td width="33%" align="center">

✅ **审批可控**

逐条 / 批量确认，可信来源按规则自动放行；识别有误可直接修正字段或一键重新识别。

</td>
<td width="33%" align="center">

📺 **按季追剧**

订阅后新集自动放行，35mm 连续进度轨追踪缺集并提醒；支持「不再接收」整部作品且可恢复；v1.5.0 起支持仅处理订阅模式。

</td>
</tr>
<tr>
<td width="33%" align="center">

🛡️ **转存核验**

先写检查点再动作，结果不明先读回 115 实际状态，幂等防重复提交；电驴走 115 云下载，不占宿主机。

</td>
<td width="33%" align="center">

🗂️ **自动整理**

分类、命名模板、整理预览与重复版本处理，`S01E08` 与 `[tmdbid=…]` 命名贴合 Jellyfin / Emby。

</td>
<td width="33%" align="center">

🧩 **本地影视库索引**

内置插件只读扫描本地实体盘 / STRM + NFO，与 115 库合并，用于转存去重、合集剔除与追剧完结判定。

</td>
</tr>
<tr>
<td width="33%" align="center">

📱 **多端协同**

Web 管理台、Telegram 控制 Bot、MCP 与插件扩展；手机上也能审批、查询与追剧。

</td>
<td width="33%" align="center">

🎹 **胶片检片台**

深色「暗房」/ 暖白「冲印室」双主题，`J / K` 切条、`Enter` 转存，底部实时接力轨。

</td>
<td width="33%" align="center">

🪶 **轻量开源**

MIT 协议，Python 3.12+，Docker 镜像覆盖 `amd64 / arm64`，一条 Compose 拉起全部服务。

</td>
</tr>
</table>

---

## 🖥️ 界面预览

管理台采用「胶片检片台」设计：默认深色暗房主题，`J / K` 快捷切条、`Enter` 直接转存，底部实时显示接力通道与最近入库胶片轨。下图为**深色暗房实拍**：

<div align="center">
<a href="docs/assets/desk-dark.webp"><img src="docs/assets/desk-dark.webp" width="100%" alt="Reelay 胶片检片台深色界面：待审批队列、AI 判定与 TMDB 匹配、原始消息节选、底部最近入库胶片轨"></a>
</div>

<br>

<table>
<tr>
<td width="33%" align="center">

<a href="docs/assets/detail-dark.webp"><img src="docs/assets/detail-dark.webp" width="100%" alt="识别修正与详情抽屉"></a>
<b>🔍 修正 / 详情抽屉</b><br><sub>TMDB 匹配、落盘目录与季集字段可改</sub>

</td>
<td width="33%" align="center">

<a href="docs/assets/subscriptions-dark.webp"><img src="docs/assets/subscriptions-dark.webp" width="100%" alt="追剧订阅进度轨"></a>
<b>📺 追剧订阅轨</b><br><sub>35mm 连续进度 · 缺集追踪 · 不再接收</sub>

</td>
<td width="33%" align="center">

<a href="docs/assets/library-dark.webp"><img src="docs/assets/library-dark.webp" width="100%" alt="媒体库海报墙"></a>
<b>🎞️ 媒体库海报墙</b><br><sub>按片名汇总 · 评分年份集数 · 悬停预览</sub>

</td>
</tr>
</table>

<details>
<summary>🌞 查看暖白「冲印室」浅色主题与更多截图</summary>

<br>

| 深色暗房 | 暖白浅色 |
| --- | --- |
| [![检片台深色暗房](docs/assets/desk-dark.webp)](docs/assets/desk-dark.webp) | [![检片台暖白浅色](docs/assets/desk-light.webp)](docs/assets/desk-light.webp) |

</details>

---

## 🧩 本地影视库索引（可选插件）

已经有 Emby / Jellyfin 片库，或用 MoviePilot 等工具维护 **STRM + NFO** 目录时，可启用内置「本地影视库索引」插件：把宿主机影视库目录以只读方式（`:ro`）同时挂载给 `worker` 与 `web`，Reelay 会增量扫描、解析 NFO 并合并进媒体库，转存前据此**去重、剔除合集重复项**，追剧进度与完结判定也更准确。

> ⚠️ 请指向**本地实体盘或本地 STRM 目录**，不要直接挂载 CloudDrive2 / rclone 的 115 FUSE 目录——扫描只读取本地元信息与 NFO，不会触发网盘风控。容器默认以 UID `10001` 运行，`0700` 权限目录需按文档配置。完整 Compose 示例见 [部署文档 · 挂载本地影视库目录](https://derrors.github.io/reelay/deployment.html#挂载本地影视库目录可选)。

---

## 🚀 快速开始

准备一台可持续运行的设备、Docker Compose **v2.24+**、Telegram 个人账号与 API ID / API Hash、115 账号。AI、TMDB 与控制 Bot 的配置要求见 [完整准备清单](https://derrors.github.io/reelay/quickstart.html#开始前的准备)。

**1️⃣ 启动管理台**

```bash
mkdir reelay && cd reelay
curl -fsSLO https://raw.githubusercontent.com/Derrors/reelay/main/compose.yaml
docker compose pull
docker compose up -d web
```

**2️⃣ 打开 [http://127.0.0.1:28080](http://127.0.0.1:28080)**，设置管理台密码，并在「设置」中配置网络、Telegram、AI / TMDB 与 115。默认只监听本机；NAS / 局域网访问见 [打开管理台](https://derrors.github.io/reelay/quickstart.html#2-打开管理台)，**不要直接暴露到公网**。

**3️⃣ 登录 Telegram 个人账号并启动后台**

```bash
docker compose run --rm --no-deps -it worker python -m reelay.login
docker compose up -d
```

**4️⃣ 配置保存目录与监听来源**，先用「人工确认 + 规则判断」测试一条你有权保存的消息，确认入库符合预期后再放开自动规则。

> 📦 飞牛 fnOS / 群晖 / 绿联 / 极空间均可在面板一键粘贴 Compose，详见 [快速开始 · NAS 面板部署](https://derrors.github.io/reelay/quickstart.html#nas-面板部署)。

---

## 📚 在线文档

| 我想做什么 | 阅读入口 |
| --- | --- |
| 🚀 在 NAS 上快速部署 | [快速开始](https://derrors.github.io/reelay/quickstart.html) · [NAS 面板部署](https://derrors.github.io/reelay/quickstart.html#nas-面板部署) |
| 🧭 配置来源、审批、追剧与整理 | [使用指南](https://derrors.github.io/reelay/user-guide.html) |
| 🔗 串联 CloudDrive2 / STRM 与 Emby / Jellyfin | [对接 Emby / Jellyfin](https://derrors.github.io/reelay/deployment.html#对接-emby--jellyfin) |
| 🧩 挂载本地影视库索引 | [部署 · 本地库目录](https://derrors.github.io/reelay/deployment.html#挂载本地影视库目录可选) |
| ❓ 排查页面、消息或转存问题 | [常见问题](https://derrors.github.io/reelay/faq.html) |
| ⚙️ 查询参数、升级与备份 | [配置参考](https://derrors.github.io/reelay/configuration.html) · [部署与运维](https://derrors.github.io/reelay/deployment.html) |
| 🤖 使用 Bot、自然语言或 MCP | [Telegram 与 Agent](https://derrors.github.io/reelay/agents.html) |
| 🏗️ 了解内部机制、编写扩展 | [架构设计](https://derrors.github.io/reelay/architecture.html) · [插件开发](https://derrors.github.io/reelay/plugins.html) |

---

## ⚠️ 使用须知

- Reelay **不提供资源搜索、全网补集、播放器、网盘挂载或 STRM 生成**；它只负责把你有权使用的消息资源接力到自己的媒体库。
- 文档跟随源码更新，**未发布功能不代表正式镜像已支持**，以 [Releases](https://github.com/Derrors/reelay/releases) 与 [更新日志](CHANGELOG.md) 为准。
- AI 功能会向你配置的接口发送相关内容，第三方服务可能收费；数据目录含密钥与登录会话，请妥善备份、勿公开上传。
- 只处理有权使用的内容；自动化可能触发 Telegram 账号限制或 115 风控，使用前请阅读 [免责声明](DISCLAIMER.md)。

## 🤝 参与贡献

欢迎在 [Discussions](https://github.com/Derrors/reelay/discussions) 交流使用经验与来源规则，或提交 Issue / PR。开发规范见 [贡献指南](CONTRIBUTING.md)，安全问题请按 [安全政策](SECURITY.md) 私下报告；反馈时不要附带密钥、Cookie 或会话文件。

<div align="center">

**[🎬 进入产品介绍页](https://derrors.github.io/reelay/)** · **[⭐ Star on GitHub](https://github.com/Derrors/reelay)** · **[📖 阅读文档](https://derrors.github.io/reelay/introduction.html)**

[MIT](LICENSE) © Derrors · Reel + Relay

</div>
