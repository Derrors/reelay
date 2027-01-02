"""组装管理服务：服务层、各资源的路由、访问守卫、统一的错误响应、实时推送、/mcp 与前端静态文件。"""
from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import os
import sys
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..core import health, logsetup, paths, upgrade
from ..core.bootstrap import open_service
from ..core.config import load_env
from ..core.contracts import StorageBusy
from ..core.service import ConflictError, NotFoundError
from . import ai, auth, config, follow, library, sources, storage, system, tasks
from .realtime import EventBus, close_all_streams

log = logging.getLogger("reelay.web")


def _error_responses(app: FastAPI) -> None:
    """服务层的错误统一映射：不存在 404，状态冲突 409，输入不合格 422，网盘暂时不可用 503；
    其余错误记日志，只回一句通用说明，不把内部异常文本交给浏览器。"""
    def reply(status: int):
        async def handle(request: Request, exc: Exception) -> JSONResponse:
            return JSONResponse({"detail": str(exc)}, status_code=status)
        return handle

    for error, status in ((NotFoundError, 404), (ConflictError, 409), (ValueError, 422), (StorageBusy, 503)):
        app.add_exception_handler(error, reply(status))

    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.error("接口出错：%s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse({"detail": "服务器内部错误，详情见运行日志"}, status_code=500)

    app.add_exception_handler(Exception, unexpected)


class _ImmutableAssets(StaticFiles):
    """Vite 构建的 /assets/* 均带内容哈希，允许长期强缓存，减少刷新时的条件请求。"""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def _frontend(app: FastAPI, frontend: Path) -> None:
    """生产构建（web/dist）由同一个服务托管；未命中的 /api/* 返回 404，其余路径回落到 index.html。"""
    if not frontend.exists():
        return
    if (frontend / "assets").exists():
        app.mount("/assets", _ImmutableAssets(directory=frontend / "assets"), name="assets")
    index = (frontend / "index.html").resolve()

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith("api/"):
            raise HTTPException(status_code=404, detail="接口不存在")
        candidate = (frontend / path).resolve()
        if not candidate.is_relative_to(frontend):
            raise HTTPException(status_code=404, detail="文件不存在")
        if path and candidate.is_file():
            headers = {"Cache-Control": "no-cache"} if candidate == index else None
            return FileResponse(candidate, headers=headers)
        # index 必须是 frontend 内的普通文件（拒绝越界软链）
        if not index.is_relative_to(frontend) or not index.is_file() or index.is_symlink():
            raise HTTPException(status_code=404, detail="文件不存在")
        return FileResponse(index, headers={"Cache-Control": "no-cache"})


class _PokeOnWrite:
    """写请求完成后立刻唤醒进程内 EventBus，避免状态变更等待完整轮询周期。"""

    def __init__(self, app, *, bus: EventBus) -> None:
        self.app = app
        self.bus = bus

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method", "GET") in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self.bus.poke()


def mount_provider_routes(
    app: FastAPI,
    registry,
    service,
    *,
    close_hooks: list[Callable[[], Any]] | None = None,
) -> list[Callable[[], Any]]:
    """挂载各类 Provider（source / storage / notify 等）自带的管理台接口。

    Provider 声明 ``web_router(service)`` 即可，管理服务不必认识具体平台或网盘（115 与 Telegram 的登录接口
    都通过该机制挂载）。返回值可以是：
    - ``None``：不挂载；
    - ``APIRouter``：直接挂载；
    - ``(APIRouter, close_hook)`` 或 ``(APIRouter, close_hook, state_attrs)``：同时登记关闭钩子与 ``app.state`` 属性。

    守卫中间件只拦截 /api/*，因此所有自定义路由路径都必须以 /api/ 开头，防止意外绕过鉴权与同源校验。
    """
    hooks: list[Callable[[], Any]] = close_hooks if close_hooks is not None else []
    for kind, group in registry.providers.items():
        for name, provider in group.items():
            factory = getattr(provider, "web_router", None)
            result = factory(service) if factory else None
            if result is None:
                continue
            on_close = None
            state_attrs: dict[str, Any] = {}
            if isinstance(result, tuple):
                if len(result) == 2:
                    api, on_close = result
                elif len(result) == 3:
                    api, on_close, state_attrs = result
                else:
                    raise ValueError(f"Provider {kind}/{name} 的 web_router 返回值格式无效")
            else:
                api = result
            if api is None:
                continue
            bad = [getattr(route, "path", "") for route in api.routes
                   if not getattr(route, "path", "").startswith("/api/")]
            if bad:
                raise ValueError(f"Provider {kind}/{name} 的管理台路由必须以 /api/ 开头：{', '.join(bad)}")
            app.include_router(api)
            if on_close is not None:
                hooks.append(on_close)
            for attr, value in (state_attrs or {}).items():
                setattr(app.state, attr, value)
    return hooks


def _uvicorn_log_config(base: dict) -> dict:
    """让 uvicorn 与 uvicorn.error 向上传播到根日志器（统一写终端与 data/reelay.log，且不重复打印）；
    uvicorn.access 仍只打到 stdout，不刷满运行日志文件。"""
    config = copy.deepcopy(base)
    config["loggers"]["uvicorn"] = {"handlers": [], "level": "INFO", "propagate": True}
    return config


def create_app(
    *,
    data_dir: str | Path | None = None,
    frontend_dir: str | Path | None = None,
    service=None,
    bus: EventBus | None = None,
) -> FastAPI:
    """构建管理台 FastAPI 应用。

    - 独立运行（``service is None``）：按 ``data_dir``（默认 ``data/``）打开新的 ManagementService，
      并在 lifespan 退出时关闭 Store；
    - 单进程合设（传入外部 ``service`` / ``bus``）：复用主进程实例，lifespan 退出时不关闭外部 Store。
    """
    owns_service = service is None
    if owns_service:
        data = Path(data_dir or paths.DATA)
        service = open_service(data)
    else:
        config_path = getattr(getattr(service, "pipeline", None), "config_path", None)
        data = Path(data_dir) if data_dir is not None else (
            Path(config_path).parent if config_path is not None else Path(paths.DATA)
        )
    store, pipeline = service.store, service.pipeline
    registry = pipeline.reg
    bus = bus if bus is not None else EventBus(store=store)
    provider_close_hooks: list[Callable[[], Any]] = []
    artwork_executor = library.create_artwork_executor()
    from ..mcp_server import http_endpoint
    mcp = http_endpoint(service)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store, app.state.pipeline, app.state.service, app.state.bus = store, pipeline, service, bus
        app.state.artwork_executor = artwork_executor
        upgrade.settle(store)  # 一键升级后重启：核对版本，记下升级结果
        bus.start()
        try:
            async with mcp.run() if mcp else nullcontext():
                yield
        finally:
            for hook in provider_close_hooks:
                try:
                    res = hook()
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    log.exception("关闭 Provider Web 资源失败")
            artwork_executor.shutdown(wait=False, cancel_futures=True)
            await bus.stop()
            if owns_service:
                store.close()

    app = FastAPI(title="Reelay Management API", version=__version__, lifespan=lifespan,
                  docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")
    # 写请求完成后立刻唤醒进程内 EventBus（纯 ASGI 中间件，不缓冲 SSE 响应）
    app.add_middleware(_PokeOnWrite, bus=bus)
    # 前端资源与接口响应压缩后才一二百 KB，远程访问更快；SSE（text/event-stream）默认不压缩，不会被缓冲
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    # 守卫在内层、CORS 在外层（后加的在外）：开发时 Vite 跨端口访问的预检请求由 CORS 直接应答
    app.add_middleware(auth.Guard, store=store)
    app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:28641", "http://127.0.0.1:28641"],
                       allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"], allow_headers=["Content-Type"])
    _error_responses(app)
    for api in (auth.router(store, service), system.router(service, store, bus, log_file=data / paths.LOG.name),
                tasks.router(service), config.router(service, registry),
                storage.router(service), sources.router(service), follow.router(service),
                library.router(service, artwork_executor=artwork_executor),
                ai.router(service)):
        app.include_router(api)
    mount_provider_routes(app, registry, service, close_hooks=provider_close_hooks)
    if mcp:
        # 不在 /api 下、不走管理台登录：端点自己按 MCP 访问令牌鉴权
        app.add_route("/mcp", mcp, methods=["GET", "POST", "DELETE"])
    _frontend(app, Path(frontend_dir or paths.PROJECT_ROOT / "web" / "dist").resolve())
    return app


def main() -> None:
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError('Web 管理服务未安装，请执行 pip install -e ".[web]"') from exc

    class Server(uvicorn.Server):
        restarting = False
        loop: asyncio.AbstractEventLoop | None = None

        async def startup(self, sockets=None) -> None:
            self.loop = asyncio.get_running_loop()
            await super().startup(sockets)

        def restart(self) -> None:
            """一键升级后（在升级线程里调用）：结束推送流、退出服务，main 随后原地重启。
            不用发信号：uvicorn 正常退出后会把收到的信号再发给自己，进程来不及重启就结束了。"""
            self.restarting = True
            self.should_exit = True
            if self.loop is not None:
                self.loop.call_soon_threadsafe(close_all_streams)

        def handle_exit(self, sig, frame) -> None:
            """开始停止时先结束 SSE 推送流，否则要等 systemd / Docker 超时强制结束。"""
            super().handle_exit(sig, frame)
            # 信号处理函数可能打断事件循环里的任意代码，交给事件循环去执行
            with suppress(RuntimeError):  # 事件循环还没启动
                asyncio.get_running_loop().call_soon_threadsafe(close_all_streams)

    load_env(str(paths.ENV_FILE))  # 监听地址、端口与信任的代理也可以写在 .env 里
    try:
        host, port = health.listen_address()  # 与容器健康检查读同一份设置
    except ValueError as exc:
        print(f"REELAY_WEB_PORT 无效：{exc}", file=sys.stderr)
        raise SystemExit(2) from None
    logsetup.setup(to_file=True, rotate=False)  # 与主进程写同一个日志文件（轮转由主进程做），管理台日志页才看得到 Web 侧的错误
    server = Server(uvicorn.Config(
        "reelay.web:create_app",
        factory=True,
        host=host,
        port=port,
        # 在反向代理后面时信任它转发的客户端地址（X-Forwarded-For），登录限流才按真实客户端计数
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("REELAY_FORWARDED_ALLOW_IPS") or "127.0.0.1",
        reload=False,
        log_config=_uvicorn_log_config(uvicorn.config.LOGGING_CONFIG),
        # 兜底：其他长连接（如 MCP 客户端的推送流）最多再等 5 秒，之后由 uvicorn 取消
        timeout_graceful_shutdown=5,
    ))
    upgrade.restart_hook = server.restart
    try:
        with suppress(KeyboardInterrupt):  # 与 uvicorn.run 一致：Ctrl+C 不打印回溯
            server.run()
    finally:
        upgrade.restart_hook = None
    if server.restarting:
        log.info("管理服务原地重启以加载新版本")
        logging.shutdown()
        os.execv(sys.executable, sys.orig_argv)  # 同样的解释器与参数（python -m reelay.web / reelay-web）
    if not server.started:
        raise SystemExit(3)  # 与 uvicorn.run 一致：启动失败时非零退出，systemd 据此重启
