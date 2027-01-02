"""容器健康检查：``python -m reelay.core.health``，worker 与 web 两个容器用同一条命令（镜像的 HEALTHCHECK）。

按容器里运行的是哪个进程检查（也可以写成 ``python -m reelay.core.health worker|web`` 明确指定）：

- worker：只读 SQLite，不调用外部服务、不加载凭证。Worker 心跳新鲜且在运行、没有卡住的任务（见
  ``core/worker.py`` 的 STALL_GRACE_SEC），消息源循环的心跳也新鲜。消息源还没配置、没登录或暂时断开不算不健康：
  主进程照常运行、原地等待，断开过久另有告警；容器健康只反映进程是不是卡死了，重建容器解决不了账号问题；
- web：直接（不经环境变量里的代理）请求管理服务自己监听的 ``/api/health``；地址与端口和 ``python -m reelay.web``
  一样取环境变量与 ``.env``。
"""
from __future__ import annotations

import http.client
import json
import os
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

MAX_AGE = 30  # 心跳超过这么多秒没有更新就算停了（心跳内容不变时最多 10 秒写一次）
WORKER_STATUS_RUNNING = "running"  # Worker 正常运行时写入的心跳状态（health / worker / 插件共用）


def check_worker(db_path: str | Path, *, max_age: float = MAX_AGE) -> bool:
    path = Path(db_path).resolve()
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
        try:
            rows = {component: (payload, updated) for component, payload, updated in conn.execute(
                "SELECT component, payload, updated_at FROM runtime_health WHERE component IN ('worker','source')")}
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return False
    now = time.time()
    try:
        worker, source = rows.get("worker"), rows.get("source")
        if not worker or not source or now - worker[1] > max_age or now - source[1] > max_age:
            return False
        payload = json.loads(worker[0])
    except ValueError:
        return False
    return (payload.get("status") == WORKER_STATUS_RUNNING
            and not payload.get("stalled")
            and not payload.get("monitor_stalled"))


DEFAULT_WEB_PORT = 28080
_ANY_HOSTS = {"0.0.0.0", "*"}  # 监听所有 IPv4 地址：经 127.0.0.1 探活
_ANY_V6_HOSTS = {"::", "[::]"}  # 监听所有 IPv6 地址：经 ::1 探活（只监听 IPv6 时 127.0.0.1 连不上）
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _with_web_env_enabled(environ: bytes | None = None) -> bool:
    """判断进程环境是否开启了单进程合设（REELAY_WITH_WEB=1/true/yes/on）。"""
    if environ is not None:
        for entry in environ.split(b"\0"):
            if entry.startswith(b"REELAY_WITH_WEB="):
                return entry.split(b"=", 1)[1].decode(errors="replace").strip().lower() in _TRUTHY
        return False
    return (os.getenv("REELAY_WITH_WEB") or "").strip().lower() in _TRUTHY


def listen_address() -> tuple[str, int]:
    """管理服务的监听地址与端口（优先 REELAY_WEB_HOST/PORT，兜底 REELAY_HOST/PORT，留空用默认值）；端口写错抛 ValueError。"""
    host = (
        (os.getenv("REELAY_WEB_HOST") or "").strip()
        or (os.getenv("REELAY_HOST") or "").strip()
        or "127.0.0.1"
    )
    text = (os.getenv("REELAY_WEB_PORT") or "").strip() or (os.getenv("REELAY_PORT") or "").strip()
    port = int(text) if text else DEFAULT_WEB_PORT
    if not 0 < port < 65536:
        raise ValueError(f"REELAY_WEB_PORT 超出范围：{port}")
    return host, port


def web_url() -> str:
    """管理服务的健康检查地址：与 web.main / main --with-web 一样读环境变量与 .env；监听所有地址时走回环地址。"""
    from .config import load_env
    from .paths import ENV_FILE
    load_env(str(ENV_FILE))
    try:
        host, port = listen_address()
    except ValueError:  # 端口写错时管理服务也起不来，这里按默认端口查，结果同样是不健康
        host = (
            (os.getenv("REELAY_WEB_HOST") or "").strip()
            or (os.getenv("REELAY_HOST") or "").strip()
            or "127.0.0.1"
        )
        port = DEFAULT_WEB_PORT
    if host in _ANY_HOSTS:
        host = "127.0.0.1"
    elif host in _ANY_V6_HOSTS:
        host = "::1"
    return f"http://{f'[{host}]' if ':' in host else host}:{port}/api/health"


def check_web(url: str | None = None) -> bool:
    # 本机探活不能交给 HTTP_PROXY / ALL_PROXY 里的代理
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open(url or web_url(), timeout=3).close()
    except (OSError, ValueError, http.client.HTTPException):  # 含服务端没回完整响应就断开（BadStatusLine 等）
        return False
    return True


def detect_role(cmdline: bytes | None = None) -> str:
    """容器里的主进程是独立管理服务（web）、独立主进程（worker）还是单进程合设（all）：
    看 PID 1 的命令行（带 init 时 PID 1 是 docker-init，它的命令行里同样有被启动的程序）；
    合设模式同时识别 ``--with-web`` 参数与 ``REELAY_WITH_WEB`` 环境变量。读不到时按 worker 处理。"""
    from_proc = cmdline is None
    if cmdline is None:
        try:
            cmdline = Path("/proc/1/cmdline").read_bytes()
        except OSError:
            return "all" if _with_web_env_enabled() else "worker"
    args = [arg.decode(errors="replace") for arg in cmdline.split(b"\0") if arg]
    if any(arg == "reelay.web" or Path(arg).name == "reelay-web" for arg in args):
        return "web"
    if "--with-web" in args:
        return "all"
    if from_proc:
        try:
            if _with_web_env_enabled(Path("/proc/1/environ").read_bytes()):
                return "all"
        except OSError:
            pass
        if _with_web_env_enabled():
            return "all"
    return "worker"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    role = args[0] if args else detect_role()
    if role == "web":
        return 0 if check_web() else 1
    if role == "all":
        from .paths import DATABASE
        return 0 if (check_worker(DATABASE) and check_web()) else 1
    if role != "worker":
        print(f"未知的检查对象：{role}（可用 worker、web、all）", file=sys.stderr)
        return 2
    from .paths import DATABASE
    return 0 if check_worker(DATABASE) else 1


if __name__ == "__main__":
    raise SystemExit(main())
