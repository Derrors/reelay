# Deployment and Operations

[Documentation home](README.md) · [Quick start](quickstart.md) · [FAQ](faq.md)

For your first deployment, see the [Quick start](quickstart.md). This page covers what you need to know to keep a Docker deployment running: access, upgrades, backups, and troubleshooting.

## How It Runs

`compose.yaml` starts two containers that share the same data volume at `/app/data`:

| Service | Process | Role |
| --- | --- | --- |
| `worker` | `python -m reelay.main` | Monitor Telegram; identify, save, and organize resources; run the control Bot; send notifications |
| `web` | `python -m reelay.web` | Serve the web console, API, and `/mcp` for agents; read and write task state only, without performing transfers |

The database, configuration, secrets, Telegram sessions, 115 credentials, and logs all live in the data volume. The image runs as UID 10001. A new named volume inherits ownership from the image, so no manual permission changes are needed. To store data in a host directory, see [Storing Data in a Host Directory](#storing-data-in-a-host-directory). Only one `worker` may use a given database, enforced by a file lock at startup. Do not put the data volume on a network filesystem: SQLite WAL and file locking are unreliable on NFS / SMB.

Images are published by default at `ghcr.io/derrors/reelay` for linux/amd64 and linux/arm64. Tags include full versions such as `1.6.1`, minor versions such as `1.6`, and `latest` for the latest stable release. When Docker Hub credentials are configured for the repository, releases are also published to Docker Hub and listed on the [Releases](https://github.com/Derrors/reelay/releases) page. If pulling from GHCR is unreliable on your network, use the alternative registry shown in Releases or [build from source](#building-from-source).

### Single-Process Co-located Mode (Optional)

The default two-container `worker` + `web` layout remains recommended for separation of concerns (restarting the web console does not interrupt background monitoring or transfers). On memory-constrained NAS boxes or lightweight hosts, Reelay also supports a **single-process / single-container co-located mode** that hosts the Telegram listener, Worker, control Bot, and Web management service (console, API, in-process instant SSE wakeups, and `/mcp`) inside one event loop, sharing a single `ManagementService` instance and SQLite connection for significantly lower memory usage.

There are two ways to enable it:

- **Command line** (source or local runs; requires the web extras via `pip install -e ".[web]"` or `".[all]"`):

  ```bash
  python -m reelay.main --with-web --host 127.0.0.1 --port 28080
  ```

  `--host` and `--port` are optional; when omitted, Reelay resolves `REELAY_WEB_HOST` / `REELAY_WEB_PORT`, falls back to `REELAY_HOST` / `REELAY_PORT`, and defaults to `127.0.0.1:28080`.

- **Environment variable** (single-container Docker Compose example): set `REELAY_WITH_WEB=1` (accepts `1` / `true` / `yes` / `on`) in `.env` or the container `environment` to run a single service:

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

The image's built-in default health check (tuned to a `30s` interval) automatically detects `--with-web` and `REELAY_WITH_WEB=1` and checks both Worker and Web status without overriding `healthcheck`. Keep only one main process attached to a given database—do not run a separate `worker` against the same data volume alongside a co-located container.

### Storing Data in a Host Directory

On a NAS, storing data in a host directory, such as `./data` beside the Compose file, makes it easier to inspect and back up. There are two options:

**Run as your host user (recommended)**: your user owns the files, so you can read and write them directly on the host. Add `user`, `HOME`, and the mount to both the `worker` and `web` services:

```yaml
services:
  worker:
    user: "1000:1000"      # Your UID:GID; check with the id command
    environment:
      HOME: /app/data      # Required; see below
    volumes:
      - ./data:/app/data
  web:
    user: "1000:1000"
    environment:
      HOME: /app/data      # Add to web's existing environment section
    volumes:
      - ./data:/app/data
```

- `HOME` is required: the image has no home directory for this user, and the 115 client creates a cache in the home directory at startup. Without it, the client cannot load, so neither transfers nor organization will work. Pointing it to the data directory also keeps the cache with your data.
- Create the directory as this user first (`mkdir data`); otherwise Docker creates it as root and the container cannot write to it.
- This setup mounts the whole data directory, so put external plugins directly in the host's `./data/plugins/`. You do not need the separate `deploy/plugins` mount used by the default `compose.yaml` (do not use both).

**Keep the image's UID 10001**: change only the mount to `./data:/app/data`, and first run `sudo chown -R 10001:10001 data`. You will then need root privileges to read these files on the host.

### Mount a Local Media Library (Optional)

If you enable the built-in “本地影视库索引” (Local library index) plugin (for STRM + NFO libraries generated by tools like MoviePilot, or a local disk library), mount the host library directory read-only (`:ro`) into both `worker` and `web` in `compose.yaml`:

```yaml
volumes:
  - /path/to/media:/media:ro
```

- **Never mount a cloud-drive FUSE directory** (such as CloudDrive2 or rclone mounts of 115): point only to local disks or local STRM directories so scanning reads local metadata and NFO files without triggering cloud-drive rate limits.
- **Check directory permissions**: the image runs as UID `10001` by default. If your host library uses mode `0700` (common on some NAS setups), container reads will fail with permission errors—either run `worker` and `web` as the host user (`user` + `HOME: /app/data` as above) or grant read access before enabling scanning.
- If the directory is mounted only in `worker` and not `web`, the console Library page still shows the shared index and “立即扫描” (Scan now) delegates to `worker` in the background, but serving locally scraped posters requires `web` to read the directory too.

## Access and Security

By default, Compose exposes the web console only on the host's `127.0.0.1:28080`. To access it from your LAN or the internet, change the `web` port mapping in `compose.yaml` to `"28080:28080"`, or use a reverse proxy, preferably with HTTPS. Then run `docker compose up -d web`.

**Set a login password the first time you open the web console** (at least 8 characters). You will enter the console immediately afterward. A NAS often has no browser, so a device on the LAN can also complete this step, but only when the request comes from the LAN or the local machine and the address bar contains an IP address or localhost. Requests from the public internet are not allowed, nor are requests using a domain name. This prevents a page using DNS rebinding to impersonate a local host from taking over initial setup. If you normally access the console through a reverse proxy and domain name, open it by IP once to set the password. Until a password is set, endpoints other than initial setup accept requests only from the local machine (a loopback address, or the container gateway when you reach a published Docker port from the host itself; other LAN devices are refused even if they forge the Host header). Initial setup is first-come, first-served, so if the port is reachable from your LAN, set the password right after deploying.

Once a password is set, only login, logout, login status, initial setup, and the health check (`/api/health`, which reports only whether the service is online) are accessible anonymously. All other `/api/*` endpoints, including live updates and API documentation (`/api/docs`, `/api/openapi.json`), require login. Sessions last 7 days and survive Web process restarts. Changing the password invalidates all other sessions. Over HTTPS the session cookie is marked `Secure` (a reverse proxy must forward `X-Forwarded-Proto` and be trusted as described below). Write operations accept requests only from the console's own origin; writes originating from other ports on the same machine or from other websites are rejected.

Failed logins are counted by client IP. Five consecutive incorrect passwords from the same IP within 5 minutes trigger a temporary block. Behind a reverse proxy, Reelay sees the proxy's address unless you list it in `REELAY_FORWARDED_ALLOW_IPS` in `.env` (in a Docker network this is often the gateway, such as `172.18.0.1`). This allows counting by the real client address forwarded by the proxy. Otherwise, everyone shares one counter, and someone else's mistakes can temporarily lock you out too.

Agents connecting through `/mcp` use separate MCP access tokens, not the login password. See [Agent access](agents.md).

## Versions, Upgrades, and Rollbacks

Upgrade to the version specified by `REELAY_VERSION` in `.env`, or `latest` if it is unset:

```bash
docker compose pull
docker compose up -d
```

When a new version is available, the console shows a notice once in the top-right corner (once per version; it disappears after a few seconds); the desktop top bar keeps showing the new version number and the “More” (「更多」) menu shows a dot. Open “More → Updates” (「更多 → 版本更新」) to see the release notes and how to upgrade. The control Bot also announces it once (plugin “版本更新检查” (Update check), which can be disabled under “More → Extensions” (「更多 → 扩展插件」)). Docker deployments are only notified; run the commands above on the server to upgrade.

When running from a git clone without Docker, click “立即升级” (Upgrade now) on the “版本更新” (Updates) page and confirm. In the background Reelay fetches the new release tag and fast-forwards the code, runs `pip install -c constraints.txt -e ".[all]"` if `pyproject.toml` or `constraints.txt` changed, rebuilds the console if it changed, and then restarts the main process and the web service in place; the page reloads automatically. Command output goes to `data/upgrade.log`. Requirements: the web service was started with `python -m reelay.web` (or `reelay-web`), tracked files have no local changes, and the current commit precedes the new release (no commits of your own); `pip` must be available in the Python environment when dependencies change (for example, pass `--seed` when creating a `uv venv`), and npm is needed when the console changed. If installing dependencies or building fails, the code is restored to the previous version and nothing restarts.

Before upgrading, read the [GitHub Release](https://github.com/Derrors/reelay/releases) or [CHANGELOG](../../CHANGELOG.md). Releases may upgrade the database schema, and older versions refuse to open a newer schema. Therefore:

- [Back up](#backups-and-migration) the data volume before upgrading.
- To roll back, set `REELAY_VERSION` to the previous version and [restore](#backups-and-migration) the data volume from the pre-upgrade backup as well.

To roll back a source deployment, stop the main process and the management service, restore the pre-upgrade backup of `data/`, then switch back to the previous tag and restart:

```bash
git checkout v<version>
pip install -c constraints.txt -e ".[all]"
cd web && npm ci && npm run build
```

## Building from Source

If you need to change the code or cannot pull from GHCR, use `compose.build.yaml` in the repository directory to override the images and build locally:

```bash
docker compose -f compose.yaml -f compose.build.yaml build \
  --build-arg NPM_REGISTRY=https://registry.npmmirror.com/ \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple   # Optional mirrors for networks in China
docker compose -f compose.yaml -f compose.build.yaml up -d
```

Include both `-f` options in subsequent `run`, `restart`, `logs`, and similar commands too, or Compose will use the published images instead.

## Backups and Migration

All state lives in the `reelay-data` volume. Stop both services before backing up to keep the database and sessions consistent:

```bash
docker compose stop
docker run --rm -v reelay_reelay-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/reelay-data-$(date +%Y%m%d).tgz -C /data .
docker compose start
```

The actual volume name is `<project-directory-name>_reelay-data`; check it with `docker volume ls`. If you [store data in a host directory](#storing-data-in-a-host-directory), stop the services and archive that directory directly. Do not use `docker compose down -v`; it deletes the data volume.

To restore a backup (this erases the volume's current contents), run the commands below. The same steps migrate to a new machine; run `docker compose up --no-start` there first to create the volume:

```bash
docker compose stop
docker run --rm -v reelay_reelay-data:/data -v "$PWD":/backup alpine \
  sh -c 'find /data -mindepth 1 -delete && tar xzf /backup/reelay-data-<date>.tgz -C /data'
docker compose start
```

## Local Evaluation

Before changing the identification prompt or the model, you can compare results against your own manual decisions. Samples contain real message text and stay in `data/eval/`. Evaluation calls your configured AI endpoint and may incur charges.

```bash
python -m reelay.eval export                 # Export samples to data/eval/samples.jsonl (optional)
python -m reelay.eval run --limit 50         # Evaluate the latest 50 with the current prompt and model; reports go to data/eval/report-*.json
python -m reelay.eval run --model gpt-4o     # Evaluate another model; --dataset uses exported samples, --examples sets the example count
python -m reelay.eval compare old-report.json new-report.json
```

For Docker, prefix the commands with `docker compose run --rm --no-deps worker`.

## Connecting Emby / Jellyfin

Reelay handles the **first half of the pipeline (Telegram → organized 115 library)**. It does not mount your drive, generate STRM files, or run a media player. The **second half (115 → media server playback)** is handled by your existing mount or STRM sync tool:

```mermaid
flowchart LR
  TG["Telegram sources<br/>Channels / Groups / Bots"] --> RL["Reelay<br/>Identify · Review / Follow · Verify · Organize"]
  RL --> P115["Organized 115 library<br/>Category folders + tmdbid naming"]
  P115 --> SYNC["Mount / STRM sync tool<br/>CloudDrive2 / QMediaSync / CMS, etc."]
  SYNC --> PLAY["Media server<br/>Emby / Jellyfin / fnOS Media"]
```

To avoid directory conflicts and duplicate scraping when pairing Reelay with downstream tools:

- **Point downstream tools only at Reelay's save directories, and ignore `.reelay-*` staging folders**: under “Settings → General → Save directories” (「设置 → 基础 → 保存目录」), give 115 directories aliases (for example, aliases `电影` and `剧集` pointing to `/Media/Movies` and `/Media/TV` in 115; in the configuration file, `save_dirs` maps each alias to a directory CID) and set the naming templates, then let CloudDrive2 or your STRM tool watch only those save directories. For each transfer, Reelay creates a hidden staging folder `.reelay-<task ID>` **inside the save directory**. Files land there first for verification; after organization succeeds they are moved into the title folders generated by the templates and the empty staging folder is deleted. If organization has not completed (or the “媒体库整理” (Library organizer) plugin is disabled), the files stay there. Exclude directories starting with `.reelay-` in your sync tool or media server (most tools accept an exclusion pattern such as `.reelay-*`, or simply ignore hidden directories) so unorganized files are not scraped prematurely.
- **Keep the default TMDB-friendly layout**: Reelay's default naming templates include `[tmdbid=…]` in title folders and place episodes under `Season 01` subfolders (matching Jellyfin / Emby / MoviePilot conventions), so downstream servers can scrape with minimal manual matching.
- **Avoid competing organizers on the same folders**: if you also run tools like MoviePilot on the same 115 account, keep their watched folders separate or let only one tool rename and move files in a given tree.
- **Pace shared 115 API usage**: when multiple services share one 115 account, increase request and task intervals under “Settings → 115 cloud drive” (「设置 → 115 网盘」) in Reelay and stagger full library scans to reduce the chance of 115 rate limits.

## External Extensions

Put extensions, either plugin directories or individual `*.py` files, in `deploy/plugins/` beside `compose.yaml`. This directory is mounted read-only at `/app/data/plugins`. Run `docker compose restart` to load them; no image rebuild is needed. Extensions run with the Reelay process's privileges, so use only code you trust. Import failures do not affect built-in functionality; errors appear in the web console under “More → Extensions” (「更多 → 扩展插件」). See [Plugin development](plugins.md) for implementation details.

## Health Checks and Recovery

The health check is built into the image (`python -m reelay.core.health`, with a default interval of `30s`, automatically detecting which role the container runs; `compose.yaml` names `worker` and `web` explicitly):

- **worker**: the main-process heartbeat and the message-source loop heartbeat were updated within the last 30 seconds, and no task is still running after its execution time limit (each stage run has a time limit and continues from that stage after a timeout; transfers that were already sent are only verified, never resent). It only reflects whether the process is running normally: before Telegram is configured or logged in, or while Telegram is temporarily disconnected, the main process keeps running and waits, and stays healthy. Check account problems in “Runtime status and connections” (「运行状态与连接」) and through the alerts in the table below.
- **web**: requests the address and port the management service listens on (resolved from `REELAY_WEB_HOST` / `REELAY_WEB_PORT` with fallback to `REELAY_HOST` / `REELAY_PORT`, bypassing proxies such as `HTTP_PROXY`). It checks only the API itself, not whether the main process is online or 115 credentials work.
- **Single-process co-located (`all`)**: when the container runs with `--with-web` or `REELAY_WITH_WEB=1`, the default health check automatically detects co-located mode (also invocable explicitly via `python -m reelay.core.health all`) and verifies both `worker` and `web` together, reporting healthy only when both pass.

`restart: unless-stopped` only restarts a container when its process exits; being unhealthy does not trigger a restart by itself. Use a tool such as autoheal if you want that.

On desktop, the status button on the right of the top bar opens “运行状态与连接” (Runtime status and connections), which shows the main-process heartbeat, whether the main process has adopted the latest configuration, connection status, and notification-delivery backlog and failures. The current version appears at the bottom of the “More” (「更多」) menu (on phones, at the bottom of the “More” drawer); include it when reporting a problem. The following failures trigger a one-time alert through the control Bot, followed by a recovery notification. Alerts use a durable queue and survive restarts. Alerts that could not be sent while Telegram was disconnected are delivered after reconnection with the time the failure occurred.

| Failure | How Reelay handles it |
| --- | --- |
| 115 login expires | Pause transfers and organization while identification continues. Tasks wait at their current stage without consuming retries; they resume automatically within 30 seconds of scanning the QR code again in the web console |
| 115 rate or abuse protection, such as access limits, excessive operations, or an account verification request | Pause all 115 requests for `p115.risk_cooldown_sec` (1 hour by default), including transfers and organization. Tasks resume when the cooldown ends, without being counted as failures. A transfer refused by the protection is resent only after the cooldown, once reading back the staging folder confirms nothing was transferred. The cooldown survives main-process restarts |
| Telegram is disconnected, or not yet configured or logged in, for longer than `telegram.alert_after_sec` (120 seconds by default) | Send an alert, then include the outage duration in the recovery notification. After a connection reset or lack of response, the main process reconnects itself and retries every 30 seconds if necessary; no restart is needed. If Telegram is not configured or logged in, or the Token or API ID / Hash is wrong, it waits in place and connects automatically within about 2 seconds of fixing the settings in the console (when Telegram rejects the settings, retries back off exponentially up to 5 minutes). If the personal account session expires or you need to switch accounts, sign in again directly under “Settings → Telegram” (「设置 → Telegram」) via QR code or verification code: the backend authenticates in a temporary session file and atomically replaces `data/userbot.session`, and the listener detects the change and **hot-switches immediately** (waking from backoff if waiting) **without restarting `worker`**. If the control Bot encounters a session-invalidation error such as `AuthKeyDuplicatedError`, it automatically removes the old `data/controlbot.session` and logs in again with the Bot Token; the command-line fallback `python -m reelay.login` also cleans up invalid sessions automatically. When monitoring starts or reconnects, it backfills messages missed during downtime or disconnection using the highest received message ID for each source, by default up to 200 messages per source from the last 7 days |
| Files take too long to arrive in 115 after a transfer | Move the task to “待人工” (Needs manual intervention), then perform automatic read-only checks in the background, starting after 5 minutes with doubling intervals for up to 24 hours. Organization proceeds normally once verification passes. Checks are normally silent; if 3 consecutive results are unchanged, such as no files having arrived, send an early reminder roughly half an hour after the transfer while checks continue. If verification still has not passed after 24 hours and no reminder was sent earlier, notify then |
| Invalid configuration file | Keep using the last valid version. “运行状态与连接” (Runtime status and connections) and the settings page show the faulty file and reason; saving through the console is blocked until the file is fixed |

**When settings take effect**: most settings apply about 1 second after saving. Re-authenticating your personal Telegram account from the web console under “Settings → Telegram” (「设置 → Telegram」) **hot-switches** automatically without restarting `worker`. Concurrency and log level are read when the main process starts; control Bot and Telegram API / Token / `owner_id` settings are read when they connect (changes made before they connect are picked up automatically). After changing those while already connected, run `docker compose restart worker`.

**Stopping and restarting**: shutdown waits for in-flight requests to finish; Compose allows 120 seconds. Even after a forced termination, the next startup resumes from saved checkpoints. Tasks with uncertain transfer outcomes are verified only, never resent.

## Common Commands

```bash
docker compose ps                          # Status and health checks
docker compose logs --tail=100 worker web  # Recent logs (also under “More → Runtime logs” (「更多 → 运行日志」) in the console)
docker compose restart worker              # After changing settings that require a restart
docker compose run --rm --no-deps -it worker python -m reelay.login   # Command-line fallback to sign in to Telegram (prefer web login under Settings → Telegram)
docker compose down                        # Stop and remove containers; keep the data volume
```
