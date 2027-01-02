# Quick Start

[Documentation home](README.md) · [User guide](user-guide.md) · [FAQ](faq.md)

This guide takes you from a fresh setup through **starting the console → configuring accounts → logging in to Telegram → adding a source → verifying your first item in the library**. Start by manually approving one item, check the result, then enable subscription-based approval or automatic processing.

> [!IMPORTANT]
> Only process content you have the right to access and save. Read the [disclaimer](../../DISCLAIMER.md) before use. Leave automatic version upgrades and overwriting disabled at first, so configuration mistakes do not affect existing files.

## Before you start

| Requirement | Purpose | Where to get it |
| --- | --- | --- |
| A machine that can keep running | Hosts Reelay; Docker supports amd64 / arm64 | A NAS, Linux server, or similar; Windows requires Docker |
| Docker and Compose v2.24+ | Run the console and background service | Check with `docker --version` and `docker compose version` |
| A personal Telegram account | Reads channels and groups you have joined and Bots you have contacted | Your own account |
| Telegram API ID / API Hash | Lets the application log in as your personal account | <https://my.telegram.org> → API development tools |
| A 115 account | Stores transferred files and cloud downloads | Authorize later in the console by scanning a QR code with the 115 app |
| Control Bot Token (recommended) | Receives approval cards and notifications, and handles commands | Create a Bot through `@BotFather` in Telegram |
| Your numeric Telegram ID (required for the control Bot) | Restricts control Bot access to you | Ask `@userinfobot`, or let web Telegram login fill it in automatically; enter the numeric ID, not an `@username` |
| An OpenAI-compatible AI endpoint (recommended) | AI identification, rule generation, conversation, and more | A provider of your choice or a compatible local model |
| TMDB credentials (recommended) | Confirms title identity, standardizes names, provides posters, and matches subscriptions | <https://www.themoviedb.org/settings/api> |

**Your personal account and the control Bot are different:**

- **The personal account reads messages**: it can only read sources that account already has access to. Creating a control Bot does not automatically give Reelay access to every channel.
- **The control Bot interacts with you**: it sends cards and notifications and receives approval and query commands. Open the Bot you created and send `/start` first.

You can approve items in the console without a control Bot. If you do not use AI, select “Rule-based identification” (「规则识别」) for a source. The default AI identification falls back when its endpoint is unavailable and forces manual confirmation. Without TMDB, identity checks, classification, and automatic approval are affected; **configure TMDB if you need subscription matching**.

The management console and Bot UI are currently in Chinese. The instructions below explain their controls in English and retain the Chinese labels you will see on screen.

## 1. Start the services

### Docker (recommended)

```bash
mkdir reelay && cd reelay
curl -fsSLO https://raw.githubusercontent.com/Derrors/reelay/main/compose.yaml
docker compose pull
docker compose up -d
```

These commands start both the **web management console** (`web`) and the **background worker** (`worker`). Before Telegram is configured or logged in, `worker` waits in place and connects automatically once you complete web login in the console—no container restart needed. Run all subsequent `docker compose` commands from this directory.

The latest stable image is used by default. To pin a version, set `REELAY_VERSION=<version>` in a `.env` file in the same directory, replacing `<version>` with a version from [Releases](https://github.com/Derrors/reelay/releases). Keep only deployment parameters in `.env`; enter accounts and secrets in the console later.

**Success check**: `docker compose ps` shows both `web` and `worker` running, and their health status becomes `healthy` shortly afterward.

### NAS Compose panels

On graphical Docker Compose panels such as **fnOS, Synology Container Manager, UGREEN, ZSpace, 1Panel, or Portainer**, you can create a new stack and paste the configuration below. It matches the repository's `compose.yaml` (the health check is built into the image, so nothing extra is needed) except for three panel-specific changes: the image version is written directly in `image` (panel stacks usually have no `.env`, so `REELAY_VERSION` does not apply here); port `28080` is exposed to your LAN; and the external-extensions mount is removed. Data lives in a named volume to avoid host-directory permission issues.

```yaml
services:
  worker:
    # To pin a version, replace both "latest" tags with the same version (e.g. 1.7.4, see GitHub Releases)
    image: ghcr.io/derrors/reelay:latest
    init: true
    restart: unless-stopped
    volumes:
      - reelay-data:/app/data
    stop_grace_period: 120s

  web:
    image: ghcr.io/derrors/reelay:latest
    init: true
    command: ["python", "-m", "reelay.web"]
    restart: unless-stopped
    environment:
      REELAY_WEB_HOST: 0.0.0.0
      REELAY_WEB_PORT: "28080"
    volumes:
      - reelay-data:/app/data
    ports:
      # Exposed to the LAN; use "127.0.0.1:28080:28080" for local-only access
      - "28080:28080"
    stop_grace_period: 120s

volumes:
  reelay-data:
```

::: warning The port is open to your LAN
Until a login password is set, the console only allows the first-time password setup, and any device on your LAN that can reach port `28080` could set it first. Set the password **immediately** after starting the stack. Do not map or forward port `28080` to the internet, and if your LAN is not fully trusted, restrict which devices can reach it with the NAS firewall. For remote access, put the console behind a reverse proxy with HTTPS; see [Deployment and operations: Access and security](deployment.md#access-and-security).
:::

Both containers are healthy even before Telegram is configured or logged in: the main process keeps running and waits, and picks things up automatically once you finish, so there is no need to recreate containers; check setup progress in the top bar's “Runtime status and connections” (「运行状态与连接」). To upgrade, pull the image again and redeploy the stack in your panel; if you pinned a version, change the version in `image` first.

1. Start the stack, then immediately open `http://<your-NAS-LAN-IP>:28080` in a browser, set the console password, and configure your proxy (if needed), AI / TMDB, and 115 QR login under Settings.
2. You do not need SSH or a container terminal to sign in with your personal Telegram account: under **Settings → Telegram** (「设置 → Telegram」), enter and save your API ID / API Hash, then sign in directly via **QR code** or **phone verification code** (including two-step verification). The running `worker` hot-switches to the new session automatically without a restart, and fills in `owner_id` automatically if it is empty. Only if you need a command-line fallback should you open the `worker` container terminal and run `python -m reelay.login`.

If you prefer storing data in a host folder such as `./data` for direct backups, see [Deployment and operations: Storing data in a host directory](deployment.md#storing-data-in-a-host-directory). If pulling from GHCR is slow or unreachable, see [Deployment and operations: How it runs](deployment.md#how-it-runs) for alternative image addresses.

### Run locally

Without Docker, you need Python 3.12+, Node.js (Node.js 24 is recommended to match the project's Docker build), and npm.

```bash
git clone https://github.com/Derrors/reelay && cd reelay
python3.12 -m venv .venv
source .venv/bin/activate
pip install -c constraints.txt -e ".[all]"
npm ci --prefix web
npm run build --prefix web
python -m reelay.web
```

Keep this terminal running. Later, open another terminal, enter the same repository directory, run `source .venv/bin/activate`, and start the background worker with `python -m reelay.main` (you can sign in to Telegram directly from the web console, or use `python -m reelay.login` as a command-line fallback).

> [!TIP]
> To try the workflow without configuring real accounts, run `python -m reelay.main --dry-run`. It uses built-in examples and an in-memory cloud drive, does not read local configuration or secrets, and makes no network requests. A successful dry run does not mean your real accounts are connected.

## 2. Open the console

### Open the console

**If your browser is on the deployment machine**: open <http://127.0.0.1:28080>.

**If Reelay runs on a NAS or another machine on your LAN**: by default, only the deployment machine itself can access it. In `compose.yaml`, change this line under `web.ports`:

```yaml
- "127.0.0.1:28080:28080"
```

To:

```yaml
- "28080:28080"
```

Then run `docker compose up -d` and open `http://NAS的局域网IP:28080`, replacing `NAS的局域网IP` with the NAS's LAN IP address. Use a firewall to restrict access to trusted networks. For a local installation, run `REELAY_WEB_HOST=0.0.0.0 python -m reelay.web` to listen on the LAN, and likewise restrict who can connect.

**If Reelay runs on a remote public server**: prefer an SSH tunnel or controlled private-network access. Do not expose the management port and leave initial setup open to arbitrary internet visitors. For HTTPS, reverse proxies, and trusted addresses, see [Deployment and operations](deployment.md#access-and-security).

### Set the console password

On your first visit, set a login password of at least 8 characters. Initial setup is allowed only from the local machine or LAN, using an IP address or localhost. **You cannot complete initial setup through a domain name.** Use an IP address or a secure tunnel first, then configure domain-based access.

**Success check**: after setting the password, you can enter the console and open “Settings” (「设置」).

> [!NOTE]
> Docker uses a named data volume by default, with no manual permission changes needed. To use a `./data` directory on your NAS, follow [the host-directory instructions](deployment.md#storing-data-in-a-host-directory) to configure the user, `HOME`, and mounts for both services. Do not make the entire data directory writable by everyone.

## 3. Configure accounts and networking

Configure these in the order below, saving each page when finished.

### Network proxy (optional)

Under “Settings → Network proxy” (「设置 → 网络代理」), enter an HTTP or SOCKS5 proxy, choose which of Telegram, TMDB, AI, and GitHub (update checks) should use it, then click “Test proxy” (「测试代理」). 115 always connects directly.

Inside a Docker container, `127.0.0.1` refers to that container. If the proxy runs on the host or another device, enter a LAN address reachable from the container instead of copying the host's `127.0.0.1` address.

### Telegram

Under “Settings → Telegram” (「设置 → Telegram」), enter and save:

- API ID and API Hash: required to sign in to your personal account.
- Control Bot Token: optional, but recommended.
- Your numeric ID (`owner_id`): the sole authorized operator of the control Bot. If you leave it empty, signing in to your personal account on the web in the next step fills it in automatically (or click “Fill current account ID” / 「填入当前账号 ID」).

Once API ID and API Hash are saved, you can complete personal-account login right on this page in the next step.

### AI and TMDB

- AI: enter the compatible endpoint and key, then choose a model from the model list. Leave reasoning effort empty if you are unsure. Click “Test connection” (「测试连通性」), then save after it succeeds.
- TMDB: enter an API Key or Read Access Token and confirm connectivity.

Testing AI contacts your chosen service and may consume a small number of tokens. If your network cannot reach TMDB, configure a proxy or choose a reachable address as described in the [configuration reference](configuration.md#ai-services-and-tmdb-llm-tmdb).

### 115 cloud drive

Open “Settings → 115 cloud drive” (「设置 → 115 网盘」), scan the authorization QR code with your own 115 app, and wait for the page to show that you are logged in.

**Success check**: 115 credentials show as ready, and connection tests pass for any configured AI / TMDB services. Secret fields only show whether a value has been set; the page does not return the original secret text.

## 4. Log in to your personal account and start monitoring

### Web console login (recommended)

Under “Settings → Telegram” (「设置 → Telegram」), choose either option to sign in to your personal monitoring account without opening a terminal:

- **QR code login** (「扫码登录」): click to display a QR code and scan it from your phone's Telegram app under **Settings → Devices → Link Desktop Device** (the QR code refreshes automatically every ~25 seconds). If two-step verification (2FA) is enabled, enter your cloud password when prompted.
- **Phone verification code** (「手机号验证码登录」): enter your phone number with country code (such as `+8613800138000`), then submit the verification code (and 2FA password if enabled).

Once authentication finishes, the backend atomically replaces the personal session and **hot-switches** the listener automatically with no `worker` restart needed. If `telegram.owner_id` is empty, it is filled in automatically with the signed-in account's numeric ID.

### Command-line login (alternative) and local worker

If you prefer logging in from a terminal, use the command-line fallback:

```bash
# Docker deployment
docker compose run --rm --no-deps -it worker python -m reelay.login
```

For a local (non-Docker) installation, open another terminal with the virtual environment activated and start the background worker (skip `reelay.login` if you already signed in from the web console):

```bash
python -m reelay.login   # Optional: if not already signed in via the web console
python -m reelay.main
```

The main background process must keep running; opening the console alone is not enough.

**Success check**: “Runtime status and connections” (「运行状态与连接」, opened from the status button on the right of the top bar; on phones, “链路连接状态” (Connection status) shown on the screening desk once its queue is empty) shows the Worker online, Telegram connected, and 115 credentials ready. Container health only reflects whether the processes are running normally, not whether your accounts are set up: containers are `healthy` before configuration or login too.

## 5. Set save directories

Open “Settings → General → Save directories” (「设置 → 基础 → 保存目录」):

1. Add aliases, for example 「电影」 (movies), 「剧集」 (series), and 「默认」 (default).
2. Click “Choose 115 directory” (「选择 115 目录」) and select a destination folder on the drive for each alias.
3. Under “Default processing mode” (「默认处理方式」), select the default save directory and use “Manual confirmation” (「人工确认」) to begin with.
4. Save.

**An alias is a display name in Reelay, not a local disk path to type in.** The default organizer plugin also creates category and title subdirectories under the destination. See [User guide: save directories and organization](user-guide.md#save-directories-and-organization) for how the path is chosen.

Start with a separate test directory, then use your real media library only after the organization result meets your expectations.

## 6. Add a source to monitor

### First check that your personal account can access it

In Telegram, join the channel or group, or start a conversation with the Bot. Reelay cannot bypass the account's access permissions.

| Source | What to enter |
| --- | --- |
| Bot, channel, or group with a username | `@username`, for example `@example_channel` |
| Private channel or group without a username | A numeric ID beginning with `-100`. If a message link is `https://t.me/c/1234567890/42`, enter `-1001234567890` as the source |

### Add manually to understand the settings

Under “Settings → Sources” (「设置 → 监听来源」), click “Add source” (「添加来源」) and fill in:

| Setting | Recommended starting value | Why |
| --- | --- | --- |
| Bot or channel (「Bot 或频道」) | Add just one source | Makes configuration problems easier to spot; keep differently formatted sources separate at first |
| Confirmation mode (「确认方式」) | Manual confirmation (「人工确认」) | Check identification and directories before deciding to transfer |
| Identification method (「识别方式」) | AI identification (「AI 识别」) if AI is configured; otherwise rule-based identification (「规则识别」) | Avoids triggering fallback on every message when AI is absent |
| Approval mode (「放行方式」) | Rule-based decisions (「规则判断」) | Ensures you review each item at first; “Rules + subscription approval” (「规则 + 订阅放行」) may automatically approve new subscribed episodes |
| Subscriptions only (「仅处理订阅」, since v1.5.0) | Off initially | Enabling it without subscriptions or a TMDB match directly ignores the content |
| Bot notifications (「Bot 通知」) | On if the control Bot is configured | Sends cards in Telegram; you can still approve in the console when it is off |
| Save to (「保存到」) | The test directory you just created | Verify the setup without directly affecting your existing library |

You do not need to change every setting. Unset source fields inherit global defaults; boolean switches can be explicitly turned off to override a globally enabled setting.

### Set up from sample messages (optional)

If AI is configured, you can also click “Set up from sample messages” (「用样例消息接入」), enter the source, and paste a few representative messages. Let AI draft rules, inspect each test result, then add the source to the list and save. Include ordinary resources as well as ads or chat, rather than testing only examples expected to succeed.

An AI draft does not establish that the rules are correct. You must still check identification and filtering results.

### Run “Test identification” first

Paste a sample message containing content you are entitled to save, then check:

- Whether the title, year, season, and episodes are correct.
- Whether extracted 115 or ed2k links are shown.
- Why the item would be transferred, sent for approval, or ignored. Read the processing trace if anything is unclear.

“Test identification” (「测试识别」) uses the settings currently on the card, **including unsaved changes**. It creates no task and transfers nothing, but AI, TMDB, and share probing may contact their respective services.

Save the source settings once the result looks right.

**Success check**: the source appears in the list with no unsaved-changes warning. A new source starts monitoring from the time it is added; earlier message history is not automatically imported.

## 7. Verify your first item in the library

Wait for a new message from this source containing content you are entitled to save:

1. A record appears under “Tasks” (「任务」). If it requires manual confirmation, it appears on the “Screening desk” (「检片台」; also listed under “More → Batch approval” (「更多 → 批量待审批」)).
2. Open the card and check the title, season and episodes, edition, and actual destination path. Correct identification mistakes first.
3. Click transfer (「转存」). The task is queued, then transferred, verified, and organized.
4. Confirm that the task finally shows “Added to library” (「已入库」), and inspect the folders, filenames, and file count in 115.
5. If you use Jellyfin / Emby, access these files through the mounting or media-access setup you already use.

**An item not appearing under pending approval is not necessarily a failure**: it may have been filtered out, already be in the library, or qualify for automatic approval. Check the outcome and reason under “Tasks” instead of relying only on whether Telegram shows a card.

If a transfer gets stuck, follow the [FAQ](faq.md). Do not repeatedly create the same task.

## What to configure next

- **Automatically collect new episodes you follow**: select “Rules + subscription approval” (「规则 + 订阅放行」) and add titles and seasons under “Series subscriptions” (「追剧订阅」).
- **Receive only subscribed content**: use v1.5.0 or later, enable “Subscriptions only” (「仅处理订阅」), and make sure TMDB is available. See the [user guide](user-guide.md#subscriptions-only) for the boundaries.
- **Reduce identification mistakes**: adjust source rules, test both valid resources and messages that should be ignored, then save.
- **Organize automatically**: preview directories and naming templates on the “More → Extensions” (「更多 → 扩展插件」) page. Understand conflict policies before enabling automatic version upgrades.
- **Run long term**: back up data before upgrading. See [Deployment and operations](deployment.md).

## Recommended source

If you are unsure where to start, the maintainer uses **[@QukanMovie](https://t.me/QukanMovie)**. It is a third-party public channel, not part of Reelay. You are responsible for deciding whether to use it and which content to transfer.

1. Join the channel with the personal account used for monitoring, then add `@QukanMovie` as a source.
2. Under “Message must contain” (「消息必须包含」), enter `115.com`, `115.cn`, `115cdn.com`, `115cdn.cn`, and `ed2k://`, one per line. Matching any one is enough. Entering only `115` blocks messages that contain only ed2k links.
3. Under “Ignore if these words appear” (「包含这些词直接忽略」), you can enter `广告` (advertisement) and `招商` (business solicitation).
4. Verify the setup with “Manual confirmation” (「人工确认」) first. Select “Rules + subscription approval” (「规则 + 订阅放行」) later if you want new subscribed episodes approved automatically.

> [!NOTE]
> Reelay does not guarantee the content, legality, or availability of third-party channels and does not provide media resources. Follow local laws and copyright requirements. See the [disclaimer](../../DISCLAIMER.md).

---

Next: [Everyday user guide](user-guide.md) · Need help? [FAQ](faq.md) · Looking up a setting? [Configuration reference](configuration.md)
