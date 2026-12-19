<div align="center">

<img src="docs/assets/logo.svg" width="88" alt="Reelay">

# Reelay

**Turn Telegram resource messages into an organized media library on your 115 drive.**

Self-hosted · AI / rules · Approval & subscriptions · Verified transfers · Automatic organizing

[![Release](https://img.shields.io/github/v/release/Derrors/reelay?color=1F9E8F&label=release)](https://github.com/Derrors/reelay/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/Derrors/reelay/ci.yml?branch=main&label=CI&logo=githubactions&logoColor=white)](https://github.com/Derrors/reelay/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/ghcr.io-derrors%2Freelay-1F9E8F?logo=docker&logoColor=white)](https://github.com/Derrors/reelay/pkgs/container/reelay)
![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)
[![License](https://img.shields.io/badge/license-MIT-64748B)](LICENSE)

[简体中文](README.md) · **English**

[Product page (中文)](https://derrors.github.io/reelay/) · [Documentation](https://derrors.github.io/reelay/en/introduction.html) · [Quick start](https://derrors.github.io/reelay/en/quickstart.html) · [User guide](https://derrors.github.io/reelay/en/user-guide.html) · [Releases](https://github.com/Derrors/reelay/releases) · [Discussions](https://github.com/Derrors/reelay/discussions) · [Issues](https://github.com/Derrors/reelay/issues)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/flow-dark-en.svg">
  <img src="docs/assets/flow-light-en.svg" width="860" alt="Listen → Identify → Review → Transfer → Library">
</picture>

</div>

## Overview

Reelay is a **self-hosted Telegram → 115 resource organizer** for a NAS or home server. It monitors sources with your own Telegram account, identifies titles, episodes and release details, then transfers, verifies and organizes approved resources into your own 115 drive.

Configure it in the web console; approve, correct and follow shows from the web or Telegram. **Reel + Relay**: relaying resources from your message feed into your library.

> Reelay does not search the web for resources or missing episodes, provide playback, mount your drive, or generate STRM files. See [Connecting Emby / Jellyfin](https://derrors.github.io/reelay/en/deployment.html#connecting-emby--jellyfin) and [full capabilities and boundaries →](https://derrors.github.io/reelay/en/introduction.html)

Documentation is available in **English and Simplified Chinese**. The web console and Telegram messages are still in **Simplified Chinese**; the English guides explain the relevant Chinese controls.

## Screenshots

The console uses a Film Screening Desk layout with darkroom dark and warm light themes (automatically adapting to your GitHub theme below), keyboard navigation (`J / K` to move, `Enter` to approve), and live transfer & recent-library rails:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/desk-dark.webp">
  <img src="docs/assets/desk-light.webp" alt="Reelay Screening Desk console (pending queue, AI recommendation & TMDB match, message excerpt, and recent-library rail)">
</picture>

<details>
<summary>More screenshots: detail &amp; edit drawer, series subscriptions, media library, and light/dark comparison</summary>

<br>

**Detail &amp; correction drawer (TMDB match, save directory, and editable season/episode fields):**

![Reelay detail and correction drawer](docs/assets/detail-dark.webp)

**Series subscriptions (35mm episode progress rail, missing-episode tracking &amp; blocked list):**

![Reelay Series Subscriptions page](docs/assets/subscriptions-dark.webp)

**Media library (poster wall overview with hover details):**

![Reelay Media Library poster wall](docs/assets/library-dark.webp)

**Darkroom dark vs. warm light theme:**

| Dark theme | Light theme |
| --- | --- |
| ![Screening Desk dark](docs/assets/desk-dark.webp) | ![Screening Desk light](docs/assets/desk-light.webp) |

</details>

## Highlights

- **Recognition and filtering**: AI or rules, TMDB matching, 115 shares and eD2k links, with per-source filters.
- **You decide**: approve individually or in batches, allow eligible resources automatically, and correct or re-run recognition.
- **Season subscriptions**: allow eligible new episodes; episode tracking adds missing-episode reminders. Subscriptions-only filtering is supported from v1.5.0.
- **Verified transfers**: checkpoint before transferring and verify uncertain results rather than blindly resubmit. eD2k uses 115 cloud downloads, not the host's disk.
- **Automatic organizing**: categories, naming templates, previews and duplicate-version handling, with Jellyfin / Emby-friendly naming.
- **Local library index (built-in plugin)**: read-only indexing of a local media disk or STRM + NFO folders (e.g. from MoviePilot), merged with the 115 library for pre-transfer dedup, collection cleanup and series completion.
- **Multiple interfaces**: web console, Telegram control bot and MCP, plus plugins and amd64 / arm64 Docker images.

## Local library index (optional)

If you already maintain an Emby / Jellyfin library or STRM + NFO folders with MoviePilot, enable the built-in **Local library index** plugin: mount the host library folder into both `worker` and `web` read-only (`:ro`). Reelay incrementally scans it, parses NFO metadata and merges it into the media library, so transfers can be deduplicated against what you already own and series completion is judged against real inventory.

Point it at a **local disk or local STRM folder** — do **not** mount a CloudDrive2 / rclone 115 FUSE directory: scanning only reads local metadata and NFO files and never triggers 115 risk control. See the [deployment guide · mounting a local library](https://derrors.github.io/reelay/en/deployment.html#mount-a-local-media-library-optional) for permissions (container UID `10001`) and a full Compose example.

## Quick start

Prepare an always-on machine, Docker Compose **v2.24+**, a personal Telegram account with API ID / API Hash, and a 115 account. See the [prerequisites](https://derrors.github.io/reelay/en/quickstart.html#before-you-start) for AI, TMDB and control-bot setup.

**1. Start the web console:**

```bash
mkdir reelay && cd reelay
curl -fsSLO https://raw.githubusercontent.com/Derrors/reelay/main/compose.yaml
docker compose pull
docker compose up -d web
```

**2. Open [http://127.0.0.1:28080](http://127.0.0.1:28080)**, set a console password, then configure networking, Telegram, AI / TMDB and 115 under Settings.

The port listens only on the deployment machine by default. For a NAS or LAN, follow the [access instructions](https://derrors.github.io/reelay/en/quickstart.html#2-open-the-console); do not expose it directly to the internet.

**3. In the same directory, log in with your personal Telegram account and start the worker:**

```bash
docker compose run --rm --no-deps -it worker python -m reelay.login
docker compose up -d
```

**4. Set save directories and sources.** Begin with manual approval and rule-based decisions. Test a message you are authorized to save, then wait for a new message, approve it and verify that the files arrive.

Step-by-step checks, **NAS Compose panels** (fnOS / Synology / UGREEN / ZSpace), local installation and offline simulation are in the **[quick start](https://derrors.github.io/reelay/en/quickstart.html)**.

## Documentation

Read the guides in [English](https://derrors.github.io/reelay/en/) or [简体中文](https://derrors.github.io/reelay/). Use the language menu to switch the current page.

| Goal | Guide |
| --- | --- |
| Deploy on a NAS Compose panel (fnOS / Synology / UGREEN / ZSpace) | [NAS Compose panels](https://derrors.github.io/reelay/en/quickstart.html#nas-compose-panels) · [Quick start](https://derrors.github.io/reelay/en/quickstart.html) |
| Configure sources, approvals, subscriptions and organizing | [User guide](https://derrors.github.io/reelay/en/user-guide.html) |
| Pair with CloudDrive2 / STRM tools and Emby / Jellyfin | [Connecting Emby / Jellyfin](https://derrors.github.io/reelay/en/deployment.html#connecting-emby--jellyfin) |
| Troubleshoot access, messages or transfers | [FAQ](https://derrors.github.io/reelay/en/faq.html) |
| Look up settings, upgrade or back up | [Configuration](https://derrors.github.io/reelay/en/configuration.html) · [Deployment](https://derrors.github.io/reelay/en/deployment.html) |
| Use the bot, natural-language controls or MCP | [Telegram and agents](https://derrors.github.io/reelay/en/agents.html) |
| Understand internals or build extensions | [Architecture](https://derrors.github.io/reelay/en/architecture.html) · [Plugins](https://derrors.github.io/reelay/en/plugins.html) |

## Before you use it

- Documentation follows the source tree; **unreleased features are not yet in the release image**. Check [Releases](https://github.com/Derrors/reelay/releases) and the [changelog](CHANGELOG.md).
- AI features send relevant content to your configured endpoint; third-party services may charge fees. The data directory contains credentials and login sessions: protect it, back it up in full and never upload it publicly.
- Only process content you are authorized to use. Automation may trigger Telegram account restrictions or 115 risk controls. Read the [disclaimer](DISCLAIMER.md) before use.

## Contributing

Share rules and ideas in [Discussions](https://github.com/Derrors/reelay/discussions), or open Issues and PRs. See [CONTRIBUTING](CONTRIBUTING.md), report security issues privately as described in [SECURITY](SECURITY.md), and keep credentials, cookies and sessions out of reports.

[MIT](LICENSE) © Derrors
