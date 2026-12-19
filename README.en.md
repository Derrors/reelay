<div align="center">

<img src="docs/assets/readme-hero-en.webp" width="100%" alt="Reelay — relay Telegram picks into your 115 library">

<br>

[![Release](https://img.shields.io/github/v/release/Derrors/reelay?color=F6B83D&label=release&logo=github&logoColor=1A1405)](https://github.com/Derrors/reelay/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/Derrors/reelay/ci.yml?branch=main&label=CI&logo=githubactions&logoColor=white&color=1F9E8F)](https://github.com/Derrors/reelay/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/ghcr.io-derrors%2Freelay-2496ED?logo=docker&logoColor=white)](https://github.com/Derrors/reelay/pkgs/container/reelay)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
[![License](https://img.shields.io/badge/license-MIT-64748B)](LICENSE)

[简体中文](README.md) · **English**

[🎬 Product page](https://derrors.github.io/reelay/) · [📖 Docs](https://derrors.github.io/reelay/en/introduction.html) · [🚀 Quick start](https://derrors.github.io/reelay/en/quickstart.html) · [🧭 User guide](https://derrors.github.io/reelay/en/user-guide.html) · [🧩 Plugins](https://derrors.github.io/reelay/en/plugins.html) · [💬 Discussions](https://github.com/Derrors/reelay/discussions)

</div>

---

## 🎞️ Five frames, one relay

Reelay is a **self-hosted Telegram → 115 resource organizer** for a NAS or home server. It monitors sources with your own Telegram account, identifies titles, episodes and releases with AI or rules, then transfers, verifies and files approved resources into your own 115 drive in Jellyfin / Emby-friendly order.

**Reel** (film reel) + **Relay** — carrying resources from a noisy message feed, frame by frame, into a tidy media library.

<div align="center">
<img src="docs/assets/flow-dark-en.svg" width="92%" alt="Listen → Identify → Review → Transfer → Library">
</div>

> 🎬 **See it in motion**: browse the immersive [product page](https://derrors.github.io/reelay/).

---

## ✨ What it does

<table>
<tr>
<td width="33%" align="center">

🎯 **Recognize & filter**

Dual AI / rules parsing of title, year, season, episode and version, with TMDB posters and metadata. Per-source filters stop ads and noise before the queue.

</td>
<td width="33%" align="center">

✅ **You stay in control**

Approve one by one or in bulk, auto-approve trusted sources by rule, and correct fields or re-run recognition in one click.

</td>
<td width="33%" align="center">

📺 **Season tracking**

Subscribe and new episodes relay automatically; a 35mm-style rail tracks missing episodes with reminders; block whole titles and restore anytime. Subscriptions-only mode is supported from v1.5.0.

</td>
</tr>
<tr>
<td width="33%" align="center">

🛡️ **Verified transfers**

Checkpoint before acting, re-read the real 115 state on uncertainty, and stay idempotent so a retry never double-submits. eD2k lands in 115 cloud, not your host.

</td>
<td width="33%" align="center">

🗂️ **Automatic organizing**

Categories, naming templates, previews and duplicate handling produce `S01E08` and `[tmdbid=…]` names that Jellyfin / Emby scrape accurately.

</td>
<td width="33%" align="center">

🧩 **Local library index**

Built-in plugin read-only indexes a local disk or STRM + NFO folders and merges them with the 115 library for dedup, collection cleanup and completion.

</td>
</tr>
<tr>
<td width="33%" align="center">

📱 **Every entry point**

Web console, Telegram control bot, MCP and plugins — approve and query from your phone too.

</td>
<td width="33%" align="center">

🎹 **Film Screening Desk**

Darkroom dark / warm-light themes, `J / K` to move, `Enter` to transfer, with a live relay rail along the bottom.

</td>
<td width="33%" align="center">

🪶 **Open & lightweight**

MIT licensed, Python 3.12+, Docker images for `amd64 / arm64`, brought up with a single Compose file.

</td>
</tr>
</table>

---

## 🖥️ Screenshots

The console uses a **Film Screening Desk** layout in its default darkroom theme. Keyboard navigation (`J / K`, `Enter`) and a live transfer / recent-library rail are built in. Below: the **darkroom** view.

<div align="center">
<a href="docs/assets/desk-dark.webp"><img src="docs/assets/desk-dark.webp" width="100%" alt="Reelay Screening Desk dark console: pending queue, AI recommendation and TMDB match, message excerpt, recent-library rail"></a>
</div>

<br>

<table>
<tr>
<td width="33%" align="center">

<a href="docs/assets/detail-dark.webp"><img src="docs/assets/detail-dark.webp" width="100%" alt="Detail and correction drawer"></a>
<b>🔍 Detail &amp; correction</b><br><sub>TMDB match, save folder and editable fields</sub>

</td>
<td width="33%" align="center">

<a href="docs/assets/subscriptions-dark.webp"><img src="docs/assets/subscriptions-dark.webp" width="100%" alt="Series subscriptions rail"></a>
<b>📺 Subscriptions rail</b><br><sub>35mm progress · missing episodes · blocked list</sub>

</td>
<td width="33%" align="center">

<a href="docs/assets/library-dark.webp"><img src="docs/assets/library-dark.webp" width="100%" alt="Media library poster wall"></a>
<b>🎞️ Poster wall</b><br><sub>Aggregated by title · ratings · hover preview</sub>

</td>
</tr>
</table>

<details>
<summary>🌞 Show the warm-light theme and more screenshots</summary>

<br>

| Darkroom | Warm light |
| --- | --- |
| [![Screening Desk dark](docs/assets/desk-dark.webp)](docs/assets/desk-dark.webp) | [![Screening Desk light](docs/assets/desk-light.webp)](docs/assets/desk-light.webp) |

</details>

---

## 🧩 Local library index (optional plugin)

If you already run an Emby / Jellyfin library or maintain **STRM + NFO** folders with MoviePilot, enable the built-in **Local library index** plugin: mount the host library folder into both `worker` and `web` **read-only (`:ro`)**. Reelay incrementally scans it, parses NFO metadata and merges it into the media library, so transfers are deduplicated against what you own and series completion reflects real inventory.

> ⚠️ Point it at a **local disk or local STRM folder** — never a CloudDrive2 / rclone 115 FUSE mount: scanning only reads local metadata and NFO files and does not trigger 115 risk control. The container runs as UID `10001`; `0700` folders need matching permissions. See the [deployment guide · mounting a local library](https://derrors.github.io/reelay/en/deployment.html#mount-a-local-media-library-optional) for the full Compose example.

---

## 🚀 Quick start

Prepare an always-on machine, Docker Compose **v2.24+**, a personal Telegram account with API ID / API Hash, and a 115 account. See [prerequisites](https://derrors.github.io/reelay/en/quickstart.html#before-you-start) for AI, TMDB and control-bot setup.

**1️⃣ Start the web console**

```bash
mkdir reelay && cd reelay
curl -fsSLO https://raw.githubusercontent.com/Derrors/reelay/main/compose.yaml
docker compose pull
docker compose up -d web
```

**2️⃣ Open [http://127.0.0.1:28080](http://127.0.0.1:28080)**, set a password, then configure networking, Telegram, AI / TMDB and 115 under Settings. It listens on localhost by default; for NAS / LAN access follow the [access instructions](https://derrors.github.io/reelay/en/quickstart.html#2-open-the-console) and **do not expose it directly to the internet**.

**3️⃣ Log in to Telegram and start the worker**

```bash
docker compose run --rm --no-deps -it worker python -m reelay.login
docker compose up -d
```

**4️⃣ Set save folders and sources.** Start with manual approval + rules and test a message you are authorized to save, then approve and verify it lands in the library.

> 📦 fnOS / Synology / UGREEN / ZSpace panels can paste the Compose file directly — see [NAS Compose panels](https://derrors.github.io/reelay/en/quickstart.html#nas-compose-panels).

---

## 📚 Documentation

Guides are available in **English and Simplified Chinese** (the web console and Telegram messages remain in Simplified Chinese; the English guides explain the Chinese controls).

| Goal | Guide |
| --- | --- |
| 🚀 Deploy on a NAS Compose panel | [Quick start](https://derrors.github.io/reelay/en/quickstart.html) · [NAS panels](https://derrors.github.io/reelay/en/quickstart.html#nas-compose-panels) |
| 🧭 Sources, approvals, subscriptions, organizing | [User guide](https://derrors.github.io/reelay/en/user-guide.html) |
| 🔗 CloudDrive2 / STRM + Emby / Jellyfin | [Connecting Emby / Jellyfin](https://derrors.github.io/reelay/en/deployment.html#connecting-emby--jellyfin) |
| 🧩 Mount a local library | [Deployment · local library](https://derrors.github.io/reelay/en/deployment.html#mount-a-local-media-library-optional) |
| ❓ Troubleshoot access, messages or transfers | [FAQ](https://derrors.github.io/reelay/en/faq.html) |
| ⚙️ Settings, upgrades, backups | [Configuration](https://derrors.github.io/reelay/en/configuration.html) · [Deployment](https://derrors.github.io/reelay/en/deployment.html) |
| 🤖 Bot, natural language, MCP | [Telegram and agents](https://derrors.github.io/reelay/en/agents.html) |
| 🏗️ Internals and extensions | [Architecture](https://derrors.github.io/reelay/en/architecture.html) · [Plugins](https://derrors.github.io/reelay/en/plugins.html) |

---

## ⚠️ Before you use it

- Reelay does **not** search for resources or missing episodes, provide playback, mount your drive, or generate STRM files.
- Docs follow the source tree; **unreleased features are not yet in the release image**. Check [Releases](https://github.com/Derrors/reelay/releases) and the [changelog](CHANGELOG.md).
- AI features send relevant content to your configured endpoint; third-party services may charge fees. The data directory holds credentials and login sessions — protect and fully back it up, never upload it publicly.
- Only process content you are authorized to use. Automation may trigger Telegram restrictions or 115 risk controls. Read the [disclaimer](DISCLAIMER.md).

## 🤝 Contributing

Share source rules and ideas in [Discussions](https://github.com/Derrors/reelay/discussions), or open Issues and PRs. See [CONTRIBUTING](CONTRIBUTING.md); report security issues privately per [SECURITY](SECURITY.md), and never include credentials, cookies or session files in reports.

<div align="center">

**[🎬 Product page](https://derrors.github.io/reelay/)** · **[⭐ Star on GitHub](https://github.com/Derrors/reelay)** · **[📖 Read the docs](https://derrors.github.io/reelay/en/introduction.html)**

[MIT](LICENSE) © Derrors · Reel + Relay

</div>
