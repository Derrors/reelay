<div align="center">

<img src="docs/assets/logo.svg" width="92" alt="Reelay">

# Reelay

**Relay Telegram picks into an organized media library on your 115 drive.**

Self-hosted · AI / rules · Approval &amp; subscriptions · Verified transfers · Automatic organizing

<br>

[![Release](https://img.shields.io/github/v/release/Derrors/reelay?color=F6B83D&label=release&logo=github&logoColor=1A1405)](https://github.com/Derrors/reelay/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/Derrors/reelay/ci.yml?branch=main&label=CI&logo=githubactions&logoColor=white&color=1F9E8F)](https://github.com/Derrors/reelay/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/ghcr.io-derrors%2Freelay-2496ED?logo=docker&logoColor=white)](https://github.com/Derrors/reelay/pkgs/container/reelay)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
[![License](https://img.shields.io/badge/license-MIT-64748B)](LICENSE)

[简体中文](README.md) · **English**

[🎬 Product page](https://derrors.github.io/reelay/) · [📖 Docs](https://derrors.github.io/reelay/en/introduction.html) · [🚀 Quick start](https://derrors.github.io/reelay/en/quickstart.html) · [🧭 User guide](https://derrors.github.io/reelay/en/user-guide.html) · [💬 Discussions](https://github.com/Derrors/reelay/discussions)

</div>

---

## Reel + Relay

Reelay is a **self-hosted Telegram → 115 resource organizer** for a NAS or home server. It monitors sources with your own Telegram account, identifies titles, episodes and releases with AI or rules, then transfers, verifies and files approved resources into your own 115 drive in Jellyfin / Emby-friendly order.

Configure it in the web console; approve, correct and follow shows from the web or Telegram. **Reel** (film reel) + **Relay** — carrying resources from a noisy message feed, frame by frame, into a tidy library.

> Reelay does not search for resources or missing episodes, provide playback, mount your drive, or generate STRM files. See [Connecting Emby / Jellyfin](https://derrors.github.io/reelay/en/deployment.html#connecting-emby--jellyfin) and the [full capabilities & boundaries](https://derrors.github.io/reelay/en/introduction.html).

---

## Workflow

<div align="center">
<img src="docs/assets/flow-dark-en.svg" width="94%" alt="Listen → Identify → Review → Transfer → Library">
</div>

Every resource follows one track: **visible, intervenable, verifiable and traceable** — the final say always stays with you.

---

## Screenshots

The console uses a **Film Screening Desk** design in its default darkroom theme, plus a warm-light theme. Keyboard navigation (`J / K`, `Enter`) and a live relay rail are built in. All images below are real captures.

<div align="center">
<a href="docs/assets/desk-dark.webp"><img src="docs/assets/desk-dark.webp" width="100%" alt="Reelay Screening Desk dark console: pending queue, AI recommendation and TMDB match, message excerpt, recent-library rail"></a>
</div>

<br>

| 🔍 Detail &amp; correction | 📺 Subscriptions rail | 🎞️ Poster wall |
| :---: | :---: | :---: |
| [![Detail](docs/assets/detail-dark.webp)](docs/assets/detail-dark.webp) | [![Subscriptions](docs/assets/subscriptions-dark.webp)](docs/assets/subscriptions-dark.webp) | [![Library](docs/assets/library-dark.webp)](docs/assets/library-dark.webp) |
| TMDB match · editable fields | 35mm progress · missing episodes | Posters · ratings · metadata |

<details>
<summary>🌞 Show the warm-light theme</summary>

<br>

| Darkroom | Warm light |
| --- | --- |
| [![Dark](docs/assets/desk-dark.webp)](docs/assets/desk-dark.webp) | [![Light](docs/assets/desk-light.webp)](docs/assets/desk-light.webp) |

</details>

---

## Features

| Capability | What it does |
| --- | --- |
| 🎯 **Recognize & filter** | Dual AI / rules parsing of title, year, season, episode and version; TMDB posters and metadata; per-source filters stop noise before the queue. |
| ✅ **You decide** | Approve one by one or in bulk, auto-approve trusted sources by rule, and correct fields or batch re-identify pending items. |
| 📺 **Season tracking** | New episodes relay automatically; a progress rail tracks missing episodes with reminders; block whole titles and restore anytime. **Subscriptions-only mode is supported from v1.5.0.** |
| 🛡️ **Verified transfers** | Checkpoint before acting, re-read the real 115 state on uncertainty, and stay idempotent so retries never double-submit. eD2k lands in 115 cloud, not your host. |
| 🗂️ **Automatic organizing** | Categories, naming templates, previews and duplicate handling; `S01E08` / `[tmdbid=…]` naming plus paired external subtitles (`.ass`, `.srt`, `.sup`, etc.) transferred and language-tagged for Jellyfin / Emby. |
| 🧩 **Local library index** | Built-in plugin read-only indexes a local disk or STRM + NFO folders and merges them with the 115 library for dedup, collection cleanup and completion. |
| 📱 **Every entry point** | Web console, Telegram control bot, MCP and plugins — all three support manually submitting 115 shares or ed2k links (with bare-link metadata backfill), so you can submit, approve and query from your phone too. |
| 🐳 **Easy to run** | MIT licensed, Python 3.12+, Docker images for `amd64 / arm64`, with paste-in Compose for fnOS / Synology / UGREEN / ZSpace. |

---

## Local library index (optional)

If you already run an Emby / Jellyfin library or maintain **STRM + NFO** folders with MoviePilot, enable the built-in **Local library index** plugin: mount the host library folder into both `worker` and `web` **read-only (`:ro`)**. Reelay incrementally scans it, parses NFO metadata and merges it into the library, so transfers are deduplicated against what you own and completion reflects real inventory.

> ⚠️ Point it at a **local disk or local STRM folder** — never a CloudDrive2 / rclone 115 FUSE mount: scanning only reads local metadata and NFO files and does not trigger 115 risk control. The container runs as UID `10001`; `0700` folders need matching permissions. See the [deployment guide · mounting a local library](https://derrors.github.io/reelay/en/deployment.html#mount-a-local-media-library-optional) for the full Compose example.

---

## Quick start

Prepare an always-on machine, Docker Compose **v2.24+**, a personal Telegram account with API ID / API Hash, and a 115 account. See [prerequisites](https://derrors.github.io/reelay/en/quickstart.html#before-you-start) for AI, TMDB and control-bot setup.

**1. Start the services**

```bash
mkdir reelay && cd reelay
curl -fsSLO https://raw.githubusercontent.com/Derrors/reelay/main/compose.yaml
docker compose pull
docker compose up -d
```

**2.** Open [http://127.0.0.1:28080](http://127.0.0.1:28080), set a password, then configure your proxy (if needed), AI / TMDB and 115 QR login under Settings. It listens on localhost by default; for NAS / LAN follow the [access instructions](https://derrors.github.io/reelay/en/quickstart.html#2-open-the-console) and **do not expose it directly to the internet**.

**3. Sign in to Telegram in the web console**

Under **Settings → Telegram** (「设置 → Telegram」), enter and save your API ID / API Hash, then sign in directly via **QR code** or **phone verification code** (including two-step verification). The listener hot-switches automatically without restarting the container, and fills in `owner_id` automatically if it is empty.

For a command-line alternative, you can still run:

```bash
docker compose run --rm --no-deps -it worker python -m reelay.login
```

**4.** Set save folders and sources. Start with manual approval + rules and test a message you are authorized to save, then approve and verify it lands.

Step-by-step checks and **NAS Compose panels** (fnOS / Synology / UGREEN / ZSpace) are in the [quick start](https://derrors.github.io/reelay/en/quickstart.html).

---

## Documentation

| Goal | Guide |
| --- | --- |
| 🚀 Deploy on a NAS | [Quick start](https://derrors.github.io/reelay/en/quickstart.html) · [NAS panels](https://derrors.github.io/reelay/en/quickstart.html#nas-compose-panels) |
| 🧭 Sources, approvals, subscriptions, organizing | [User guide](https://derrors.github.io/reelay/en/user-guide.html) |
| 🔗 CloudDrive2 / STRM + Emby / Jellyfin | [Connecting Emby / Jellyfin](https://derrors.github.io/reelay/en/deployment.html#connecting-emby--jellyfin) |
| 🧩 Mount a local library | [Deployment · local library](https://derrors.github.io/reelay/en/deployment.html#mount-a-local-media-library-optional) |
| ❓ Troubleshoot access, messages or transfers | [FAQ](https://derrors.github.io/reelay/en/faq.html) |
| ⚙️ Settings, upgrades, backups | [Configuration](https://derrors.github.io/reelay/en/configuration.html) · [Deployment](https://derrors.github.io/reelay/en/deployment.html) |
| 🤖 Bot, natural language, MCP | [Telegram and agents](https://derrors.github.io/reelay/en/agents.html) |
| 🏗️ Internals and extensions | [Architecture](https://derrors.github.io/reelay/en/architecture.html) · [Plugins](https://derrors.github.io/reelay/en/plugins.html) |

---

## Notice & contributing

- Docs follow the source tree; **unreleased features are not yet in the release image**. Check [Releases](https://github.com/Derrors/reelay/releases) and the [changelog](CHANGELOG.md).
- AI features send relevant content to your configured endpoint; third-party services may charge fees. The data directory holds credentials and sessions — protect and back it up fully.
- Only process content you are authorized to use. Automation may trigger Telegram restrictions or 115 risk control; read the [disclaimer](DISCLAIMER.md).

Share source rules and ideas in [Discussions](https://github.com/Derrors/reelay/discussions), or open Issues / PRs. See [CONTRIBUTING](CONTRIBUTING.md); report security issues privately per [SECURITY](SECURITY.md), without credentials or session files.

<div align="center">

**[🎬 Product page](https://derrors.github.io/reelay/)** · **[⭐ Star](https://github.com/Derrors/reelay)** · **[📖 Docs](https://derrors.github.io/reelay/en/introduction.html)**

[MIT](LICENSE) © Derrors · Reel + Relay

</div>
