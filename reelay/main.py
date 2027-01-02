"""Reelay 入口。

用法::

    python -m reelay.main --dry-run     # 模拟运行：样例消息 → 识别 → 审批 → 转存 → 整理，全在内存里
    python -m reelay.main               # 正常运行：Telegram 监听 + Worker + 控制 Bot 长驻
    python -m reelay.main --with-web    # 单进程合设：同进程并发运行主进程与 Web 管理服务

--dry-run 用内置默认配置、模拟消息源与内存网盘（见 ``providers/dryrun.py``），不读本机的配置与密钥，
不访问网络，走的是与正常运行相同的识别、选集、核验与整理逻辑。

运行文件都在 data/ 下（见 ``core/paths.py``）；配置与密钥在管理台修改。首次启动时写出默认配置。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import logging
import os
import sys
import time
from typing import Callable

from .core import health, logsetup, messages, paths, upgrade
from .core.bootstrap import open_service
from .core.config import load_env, normalize_config, source_bots
from .core.contracts import PipelineContext, RawMessage, TaskState
from .core.pipeline import Pipeline
from .core.registry import discover
from .core.store import Store
from .core.supervise import Tolerance
from .core.worker import Worker


# 审批超时扫描间隔（秒）
SWEEP_INTERVAL_SEC = 3600
_TRUTHY = frozenset({"1", "true", "yes", "on"})
WEB_SHUTDOWN_TIMEOUT_SEC = 8.0


async def _run_dry() -> int:
    """模拟运行：内置默认配置 + 模拟消息源 + 内存网盘，打印每条任务的轨迹与整理后的媒体库。"""
    from .providers import dryrun
    reg = discover()
    log = logging.getLogger("reelay.dry")
    storage = dryrun.install(reg)
    dirs = {alias: str(storage.drive.mkdir(0, alias)) for alias in ("电影", "剧集", "动漫")}
    cfg = normalize_config({
        "save_dirs": {**dirs, "默认": "0"},
        "providers": {"source": "dryrun", "notify": ["console"]},
        "defaults": {"parser": "regex", "storage": "dryrun"},
        "sources": [
            {"bot": "@example_tv_bot", "approval_mode": "manual", "save_to": "剧集",
             "filters": {"must_have": ["115."], "block_keywords": ["招商", "广告", "更多资源关注"]}},
            {"bot": "@example_movie_bot", "approval_mode": "auto", "save_to": "电影",
             "filters": {"must_have": ["115."], "block_keywords": ["招商", "广告"]}},
        ],
    })
    reg.validate_config(cfg)
    store = Store(":memory:")
    pipeline = Pipeline(reg, store, cfg)

    async def emit(raw: RawMessage) -> None:
        await pipeline.accept(PipelineContext(raw=raw))

    await reg.get_provider("source", "dryrun").listen(emit)
    # 与正式运行走同一条路径：Worker 识别并转存，排干队列后退出
    await Worker(pipeline, store, concurrency=2).run(drain=True)
    # 模拟人工：把所有 pending_approval 都批准，再排干一次，演示完整转存链路
    for r in store.list_by_state(TaskState.PENDING_APPROVAL, 100):
        log.info("模拟人工确认：%s（%s）", r["task_id"], r["title"])
        store.set_state(r["task_id"], TaskState.QUEUED, expected=TaskState.PENDING_APPROVAL)
    await Worker(pipeline, store, concurrency=2).run(drain=True)

    counts = store.counts_by_state()
    print("\n================= 模拟运行结果 =================")
    print("状态计数：", counts)
    print("\n各任务轨迹：")
    for st in (TaskState.DONE, TaskState.REJECTED, TaskState.SKIPPED, TaskState.NEED_MANUAL, TaskState.FAILED):
        for r in store.list_by_state(st, 100):
            ctx = store.get_task(r["task_id"])
            print(f"\n[{st.value}] {r['title'] or r['task_id']}  (来源 {ctx.raw.source})")
            for t in ctx.trail:
                print(f"    · {t}")
    print("\n整理后的网盘（内存里）：")
    print("\n".join(f"    {line}" for line in storage.drive.tree()) or "    （空）")
    done, rejected = counts.get("done", 0), counts.get("rejected", 0)
    ok = done >= 2 and rejected >= 1     # 2 条资源应转存成功、1 条广告应被拒
    print("\n冒烟判定：", "✅ PASS" if ok else "❌ FAIL", f"(done={done}, rejected={rejected})")
    print("================================================\n")
    store.close()
    return 0 if ok else 1


def _lasted(seconds: float) -> str:
    """「约 3 小时 32 分钟」这样的时长（不足 1 分钟按 1 分钟）。"""
    minutes = max(1, round(seconds / 60))
    hours, minutes = divmod(minutes, 60)
    return "约 " + " ".join(filter(None, [f"{hours} 小时" if hours else "", f"{minutes} 分钟" if minutes else ""]))


async def _serve_fetch(store: Store, source, request: dict) -> None:
    """管理台「获取最近消息」：监听会话只在主进程里，由这里代为读取并写回数据库。"""
    try:
        if not hasattr(source, "recent"):
            raise RuntimeError("当前消息源不支持读取历史消息")
        messages = await asyncio.wait_for(source.recent(request["bot"], request["max_count"]), 20)
    except asyncio.CancelledError:
        store.finish_source_fetch(request["id"], error="主进程正在切换消息源")
        raise
    except Exception as exc:  # 读取失败交给管理台改用已收到的消息
        store.finish_source_fetch(request["id"], error=str(exc)[:200] or type(exc).__name__)
        return
    store.finish_source_fetch(request["id"], messages=messages)


async def _source_loop(
    pipeline: Pipeline,
    emit,
    *,
    poll_interval: float = 1,
    on_activity: Callable[[], None] | None = None,
) -> None:
    """监听来源、目标清单都跟随有效配置；切换来源先关闭旧会话。

    断开（含还没配置或登录 Telegram）超过 telegram.alert_after_sec（默认 120 秒）告警一次，恢复后发送恢复通知；
    监听意外停止时先落告警再退出，由容器重启拉起，告警经 Outbox 在新进程中送达。
    """
    def _poke() -> None:
        if on_activity is not None:
            with contextlib.suppress(Exception):
                on_activity()

    while True:
        alert_after = int(pipeline.cfg["telegram"]["alert_after_sec"])
        name = pipeline.cfg["providers"]["source"]
        source = pipeline.reg.get_provider("source", name)
        if hasattr(source, "configure"):
            source.configure([bot for item in pipeline.cfg["sources"] for bot in source_bots(item)])
        if hasattr(source, "bind_watermark"):
            source.bind_watermark(pipeline.store.source_watermark)
        if hasattr(source, "bind_store"):
            source.bind_store(pipeline.store)
        listener = asyncio.create_task(source.listen(emit))
        fetches: set[asyncio.Task] = set()  # 管理台请求读取的最近消息，见 _serve_fetch
        status, error = "stopped", None
        down_since = time.monotonic()
        backfilled = getattr(source, "backfilled", 0)
        last_health: dict | None = None
        try:
            while pipeline.cfg["providers"]["source"] == name:
                if listener.done():
                    await listener
                    raise RuntimeError("消息源意外停止")
                if hasattr(source, "configure"):
                    source.configure([bot for item in pipeline.cfg["sources"] for bot in source_bots(item)])
                pipeline.sources_ready = getattr(source, "backfill_done", True)
                if getattr(source, "backfilled", 0) > backfilled:
                    count, backfilled = source.backfilled - backfilled, source.backfilled
                    pipeline.store.stage_notice(
                        "backfill", f"📥 已补拉停机或断开期间的 {count} 条消息。补拉的消息不逐条推送确认卡片，"
                        "点下方按钮查看需要确认的资源。", pipeline.notify_targets(), buttons=messages.PENDING_BUTTONS)
                    _poke()
                obs = source.health() if hasattr(source, "health") else {"status": "unobserved"}
                down_for = float(obs.pop("down_for", 0) or 0)  # 每秒都在变，不写进心跳
                pipeline.store.heartbeat("source", provider=name, config_revision=pipeline.revision, **obs)
                if obs != last_health:
                    last_health = dict(obs)
                    _poke()
                if obs.get("status") in ("connected", "unobserved"):
                    lasted = time.monotonic() - down_since if down_since is not None else 0
                    down_since = None
                    pipeline.store.clear_alert("source", f"消息源 {name} 已恢复连接"
                                               + (f"，断开了{_lasted(lasted)}" if lasted >= 60 else ""),
                                               pipeline.notify_targets())
                    for request in pipeline.store.claim_source_fetches():
                        fetch = asyncio.create_task(_serve_fetch(pipeline.store, source, request))
                        fetches.add(fetch)
                        fetch.add_done_callback(fetches.discard)
                elif down_since is None:
                    down_since = time.monotonic() - down_for  # 从断开的那一刻算，而不是发现的时候
                elif time.monotonic() - down_since >= alert_after:
                    problem = obs.get("error") or (f"消息源 {name} 已断开超过 {alert_after // 60 or 1} 分钟，"
                                                   "期间消息将在重连后补拉")
                    pipeline.store.raise_alert("source", problem, pipeline.notify_targets())
                    _poke()
                await asyncio.sleep(poll_interval)
        except Exception as exc:
            status, error = "failed", type(exc).__name__
            pipeline.store.raise_alert(
                "source", f"消息源 {name} 意外停止（{error}），进程将退出并由容器重启",
                pipeline.notify_targets())
            raise
        finally:
            for task in (listener, *fetches):
                task.cancel()
            await asyncio.gather(listener, *fetches, return_exceptions=True)
            try:
                if hasattr(source, "close"):
                    await source.close()
            except Exception as exc:
                status, error = "failed", type(exc).__name__
                raise
            finally:
                pipeline.store.heartbeat("source", provider=name, status=status, error=error)


RESTART = 75  # _run_live 的返回值：源码部署一键升级后，原地重启加载新代码
RESTART_POLL_SEC = 3


def _env_with_web() -> bool:
    return (os.getenv("REELAY_WITH_WEB") or "").strip().lower() in _TRUTHY


def _check_web_dependencies() -> None:
    missing = [pkg for pkg in ("fastapi", "uvicorn") if importlib.util.find_spec(pkg) is None]
    if missing:
        print(
            f"Web 管理服务依赖未安装（缺少 {', '.join(missing)}），"
            '请先执行 pip install -e ".[web]" 后再启用 --with-web',
            file=sys.stderr,
        )
        raise SystemExit(2)


def _resolve_web_address(host_arg: str | None = None, port_arg: int | None = None) -> tuple[str, int]:
    """解析合设 Web 的监听地址与端口：CLI 参数优先，否则与 ``reelay.web`` 读取同一组环境变量及默认值。"""
    env_host = (
        (os.getenv("REELAY_WEB_HOST") or "").strip()
        or (os.getenv("REELAY_HOST") or "").strip()
        or "127.0.0.1"
    )
    host = (host_arg or "").strip() or env_host
    if port_arg is not None:
        port = int(port_arg)
        if not 0 < port < 65536:
            raise ValueError(f"端口超出范围：{port}")
        return host, port
    _, env_port = health.listen_address()
    return host, env_port


async def _restart_watch(store: Store, since: float, wakeup: asyncio.Event | None = None) -> None:
    """管理台一键升级后请求重启时返回（见 core/upgrade.py）。"""
    while not upgrade.restart_requested(store, since):
        if wakeup is None:
            await asyncio.sleep(RESTART_POLL_SEC)
            continue
        if wakeup.is_set():
            return
        try:
            await asyncio.wait_for(wakeup.wait(), timeout=RESTART_POLL_SEC)
        except asyncio.TimeoutError:
            continue
        return


async def _run_live(
    *,
    with_web: bool = False,
    web_host: str | None = None,
    web_port: int | None = None,
) -> int:
    started = time.time()
    service = open_service()
    store, pipeline = service.store, service.pipeline
    reg, cfg = pipeline.reg, pipeline.cfg
    log = logging.getLogger("reelay")
    log.info("已注册：%s", reg.summary())
    for name in reg.unclaimed_sections(cfg):
        log.warning("配置 %s 没有对应的插件，已忽略", name)
    from .control.bot import ControlBot
    bot = ControlBot(service)
    tasks: list[asyncio.Task] = []
    web_task: asyncio.Task | None = None
    web_server = None
    close_streams: Callable[[], None] | None = None
    installed_restart_hook = False
    try:
        bus = None
        restart_event: asyncio.Event | None = None
        if with_web:
            import uvicorn

            from .web import app as web_app
            from .web import realtime as web_realtime

            host, port = _resolve_web_address(web_host, web_port)
            bus = web_realtime.EventBus(store=store)
            data_dir = pipeline.config_path.parent if pipeline.config_path is not None else None
            app = web_app.create_app(data_dir=data_dir, service=service, bus=bus)
            web_server = uvicorn.Server(uvicorn.Config(
                app,
                host=host,
                port=port,
                proxy_headers=True,
                forwarded_allow_ips=os.getenv("REELAY_FORWARDED_ALLOW_IPS") or "127.0.0.1",
                reload=False,
                log_config=web_app._uvicorn_log_config(uvicorn.config.LOGGING_CONFIG),
                timeout_graceful_shutdown=5,
            ))
            # 信号处理统一由主进程 run_with_signals 接管，避免 uvicorn 覆盖 SIGTERM / SIGINT 处理器
            web_server.install_signal_handlers = lambda: None
            close_streams = web_realtime.close_all_streams
            restart_event = asyncio.Event()
            loop = asyncio.get_running_loop()

            def _trigger_restart() -> None:
                restart_event.set()
                web_realtime.close_all_streams()
                web_server.should_exit = True

            def _restart_hook() -> None:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(_trigger_restart)

            upgrade.restart_hook = _restart_hook
            installed_restart_hook = True
            log.info("单进程合设模式已启用，Web 管理服务将监听 http://%s:%d", host, port)

        await bot.start()  # 连不上（含还没配置）也不抛出：由 run_forever 接着连，在管理台填好后自动上线
        console = reg.providers.get("notify", {}).get("console")
        if console and hasattr(console, "configure"):
            console.configure(sender=bot.send)  # 没配置 Bot 时 send 只记日志

        async def emit(raw: RawMessage) -> None:
            await pipeline.accept(PipelineContext(raw=raw))
            if bus is not None:
                bus.poke()

        worker_kwargs = {"concurrency": cfg["runtime"]["concurrency"]}
        if bus is not None:
            worker_kwargs["on_activity"] = bus.poke
        worker = Worker(pipeline, store, **worker_kwargs)
        pipeline.hold_daily(900)  # 日报等启动补拉的消息解析完再发，最多等 15 分钟

        async def sweep_loop() -> None:
            sweep, beat = Tolerance("审批超时扫描"), Tolerance("控制 Bot 心跳")
            interval = SWEEP_INTERVAL_SEC
            while True:
                try:
                    await pipeline.sweep_approval_timeouts()
                except Exception as exc:  # 下一个周期再扫；连续失败才让进程退出
                    sweep.failed(exc)
                else:
                    sweep.ok()
                    if bus is not None:
                        bus.poke()
                # 每秒记录连接观察，审批扫描仍按配置间隔进行。
                for _ in range(interval + 1):
                    try:
                        store.heartbeat("control_bot", **bot.health())
                    except Exception as exc:
                        beat.failed(exc)
                    else:
                        beat.ok()
                    await asyncio.sleep(1)

        watch = asyncio.create_task(_restart_watch(store, started, restart_event))
        source_coro = (
            _source_loop(pipeline, emit, on_activity=bus.poke)
            if bus is not None
            else _source_loop(pipeline, emit)
        )
        tasks = [watch, *(asyncio.create_task(coro) for coro in (
            source_coro, worker.run(), sweep_loop(), bot.run_forever(),
        ))]
        if web_server is not None:
            web_task = asyncio.create_task(web_server.serve(), name="reelay-web-server")
            tasks.append(web_task)
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if watch in done or (restart_event is not None and restart_event.is_set()):
            log.info("已升级到新版本，主进程重启")
            return RESTART  # 与收到 SIGTERM 一样有序停止 Web 与后台任务、关闭连接后再重启
        for task in done:
            await task
            if task is web_task and web_server is not None and not web_server.started:
                raise RuntimeError("Web 管理服务启动失败")
        raise RuntimeError("常驻服务意外停止")
    finally:
        if installed_restart_hook:
            upgrade.restart_hook = None
        if close_streams is not None:
            close_streams()
        if web_server is not None:
            web_server.should_exit = True
        for task in tasks:
            if task is not web_task:
                task.cancel()
        if web_task is not None and not web_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(web_task), timeout=WEB_SHUTDOWN_TIMEOUT_SEC)
            except BaseException:
                if not web_task.done():
                    web_task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await bot.close()
        finally:
            store.close()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="reelay")
    ap.add_argument("--dry-run", action="store_true", help="无依赖端到端冒烟")
    ap.add_argument("--with-web", action="store_true", help="同进程一并启动 Web 管理服务")
    ap.add_argument("--host", default=None, help="Web 管理服务监听地址（配合 --with-web 使用）")
    ap.add_argument("--port", type=int, default=None, help="Web 管理服务监听端口（配合 --with-web 使用）")
    args = ap.parse_args(argv)
    if not args.dry_run:
        load_env(str(paths.ENV_FILE))  # 允许在 .env 中设置 REELAY_WITH_WEB / REELAY_WEB_HOST / REELAY_WEB_PORT
    with_web = (not args.dry_run) and (args.with_web or _env_with_web())
    web_host: str | None = None
    web_port: int | None = None
    if with_web:
        _check_web_dependencies()
        try:
            web_host, web_port = _resolve_web_address(args.host, args.port)
        except ValueError as exc:
            print(f"Web 监听地址配置无效：{exc}", file=sys.stderr)
            raise SystemExit(2) from None
    logsetup.setup(to_file=not args.dry_run)

    async def run_with_signals():
        import signal
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
        try:
            if args.dry_run:
                return await _run_dry()
            return await _run_live(with_web=with_web, web_host=web_host, web_port=web_port)
        except asyncio.CancelledError:
            return 0
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
    try:
        code = asyncio.run(run_with_signals())
    except KeyboardInterrupt:
        code = 0
    if code == RESTART:
        logging.shutdown()
        os.execv(sys.executable, sys.orig_argv)  # 同样的解释器与参数（python -m reelay.main / reelay）
    raise SystemExit(code)


if __name__ == "__main__":
    main()
