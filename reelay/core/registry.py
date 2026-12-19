"""插件注册机 + 目录自动发现。

「加功能不改内核」的落点：任何 Provider / Hook / EventListener 用 ``@register``
声明，放进 ``reelay/plugins/`` 目录即被自动发现并注册；删文件或配置关掉即卸载。
内核只认接口、不认具体实现。

内置包之外还会加载：

- ``data/plugins/`` 中的 ``*.py`` 文件或包目录，容器部署把扩展目录挂载到
  ``/app/data/plugins`` 即可，无需重建镜像；
- 已安装发行包声明的 ``reelay.plugins`` entry point。

外部扩展导入失败只记录到 ``Registry.load_errors``，不影响内置能力。
"""

from __future__ import annotations

import functools
import hashlib
import importlib
import importlib.util
import logging
import pkgutil
import sys
from pathlib import Path
from typing import Any, Callable

from . import paths
from .contracts import EVENTS, HOOK_STAGES

log = logging.getLogger("reelay.registry")


class Registry:
    """每个应用实例独立的注册表，避免共享客户端与模拟模式。"""

    def __init__(self) -> None:
        # Provider 按「种类 -> {name: instance}」存，运行时按配置选用哪个
        self.providers: dict[str, dict[str, Any]] = {}
        # Hook 按 stage 分组，组内按 order 升序
        self.hooks: dict[str, list[Any]] = {}
        # EventListener 按事件名分组
        self.listeners: dict[str, list[Any]] = {}
        # 外部扩展的导入错误：[{"source": 路径或 entry point, "error": 摘要}]
        self.load_errors: list[dict[str, str]] = []

    # -- 注册入口（供 @register 调用）------------------------------------ #
    def add_provider(self, kind: str, instance: Any) -> None:
        name = getattr(instance, "name", instance.__class__.__name__)
        self.providers.setdefault(kind, {})[name] = instance
        log.debug("provider registered: %s/%s", kind, name)

    def add_hook(self, instance: Any) -> None:
        stage = instance.stage
        if stage not in HOOK_STAGES:
            raise ValueError(f"未知的挂载点 {stage}，可用：{'、'.join(HOOK_STAGES)}")
        self.hooks.setdefault(stage, []).append(instance)
        self.hooks[stage].sort(key=lambda h: getattr(h, "order", 100))
        log.debug("hook registered: %s (order=%s)", stage, getattr(instance, "order", 100))

    def add_listener(self, instance: Any) -> None:
        if instance.event not in EVENTS:
            raise ValueError(f"未知的事件 {instance.event}，可用：{'、'.join(EVENTS)}")
        self.listeners.setdefault(instance.event, []).append(instance)
        log.debug("listener registered: %s", instance.event)

    # -- 查询 ----------------------------------------------------------- #
    def get_provider(self, kind: str, name: str) -> Any:
        try:
            return self.providers[kind][name]
        except KeyError as exc:
            raise KeyError(
                f"未找到 provider {kind}/{name}；已注册: "
                f"{list(self.providers.get(kind, {}))}"
            ) from exc

    def hooks_for(self, stage: str, config: dict | None = None) -> list[Any]:
        return self._enabled(self.hooks.get(stage, []), config)

    def listeners_for(self, event: str, config: dict | None = None) -> list[Any]:
        return self._enabled(self.listeners.get(event, []), config)

    @staticmethod
    def extension_name(instance: Any) -> str:
        return getattr(instance, "name", instance.__class__.__name__)

    @staticmethod
    def is_enabled(instance: Any, config: dict | None) -> bool:
        """``plugins.<名>.enabled``；未显式配置时按扩展声明的 ``default_enabled``（默认 True）。"""
        section = ((config or {}).get("plugins") or {}).get(Registry.extension_name(instance))
        if isinstance(section, dict) and type(section.get("enabled")) is bool:
            return section["enabled"]
        return getattr(instance, "default_enabled", True)

    @staticmethod
    def config_path(instance: Any) -> str:
        """扩展自己的设置在 plugins.<名> 下；ui_fields 声明的是相对这里的路径。"""
        return f"plugins.{Registry.extension_name(instance)}"

    def _enabled(self, instances: list, config: dict | None) -> list:
        return [obj for obj in instances if self.is_enabled(obj, config)]

    def instances(self) -> list[Any]:
        """全部已注册的扩展（能力槽实现、Hook、事件监听）；同名扩展的多个挂载点各算一个。"""
        return ([obj for entries in self.providers.values() for obj in entries.values()]
                + [obj for groups in (self.hooks, self.listeners) for items in groups.values() for obj in items])

    def capabilities(self, capability: str, config: dict | None = None) -> list[Callable[..., Any]]:
        """所有已启用扩展在 ``provides`` 里声明的同一能力（如多个外部影视库源并存时依次调用）。"""
        found: list[Callable[..., Any]] = []
        seen: set[int] = set()
        for obj in self.instances():
            if id(obj) in seen:
                continue
            method = (getattr(obj, "provides", None) or {}).get(capability)
            if method and self.is_enabled(obj, config):
                seen.add(id(obj))
                found.append(getattr(obj, method))
        return found

    def capability(self, capability: str, config: dict | None = None) -> Callable[..., Any] | None:
        """已启用扩展在 ``provides``（能力名 → 方法名）里声明的能力，如失败解释、缺集报告、控制 Bot 按钮。"""
        found = self.capabilities(capability, config)
        return found[0] if found else None

    def action(self, name: str, action: str) -> Callable[[dict], Any] | None:
        """扩展在 ``ui_actions`` 里声明的动作（供管理台调用的普通方法）；未声明的方法一律取不到。"""
        for obj in self.instances():
            if self.extension_name(obj) == name and action in getattr(obj, "ui_actions", ()):
                return getattr(obj, action)
        return None

    def validate_config(self, cfg: dict) -> None:
        try:
            self.get_provider("source", cfg["providers"]["source"])
            for name in cfg["providers"]["notify"]:
                self.get_provider("notify", name)
            for rule in [cfg["defaults"], *cfg["sources"]]:
                for kind in ("parser", "decision", "storage"):
                    self.get_provider(kind, rule.get(kind, cfg["defaults"][kind]))
        except KeyError as exc:
            raise ValueError(str(exc)) from exc
        self._validate_save_dirs(cfg)
        from .config_fields import validate_declared_field
        objects = self.instances()
        for obj in objects:
            prefix = self.config_path(obj)
            for field in getattr(obj, 'ui_fields', []):
                validate_declared_field(cfg, {**field, "path": f"{prefix}.{field['path']}"})
            # 扩展自己的复杂配置（数组、对象）由扩展校验；只校验已启用的扩展。
            if hasattr(obj, 'validate_config') and self.is_enabled(obj, cfg):
                obj.validate_config(cfg)
        # 插件被删除后留下的 plugins.<名> 不影响运行，启动日志里提示（见 unclaimed_sections）
        # 声明了 requires_storage 的扩展（如媒体库整理要网盘接口 library）只能配合提供这些方法的存储使用
        storages = {rule.get("storage", cfg["defaults"]["storage"]) for rule in [cfg["defaults"], *cfg["sources"]]}
        for obj in objects:
            if not self.is_enabled(obj, cfg):
                continue
            for name in storages:
                missing = self.missing_storage(obj, self.get_provider("storage", name))
                if missing:
                    raise ValueError(f"{getattr(obj, 'ui_label', self.extension_name(obj))}需要存储提供 {missing}，"
                                     f"{name} 没有；请关闭这个插件或换一种转存方式")

    def _validate_save_dirs(self, cfg: dict) -> None:
        """目录 ID 的格式因存储而异（115 是十进制 CID，别的网盘可以是字符串 ID）：由存储 Provider 的
        ``validate_dir_id`` 校验。没有被来源专用于其他存储的目录，按默认存储检查；来源用到的目录按它自己的存储检查。"""
        dirs, defaults = cfg["save_dirs"], cfg["defaults"]
        default = defaults["storage"]
        checks: dict[str, set[str]] = {}
        reserved: set[str] = set()
        for rule in cfg["sources"]:
            if not isinstance(rule, dict):
                continue
            alias = rule.get("save_to") or defaults.get("save_to")
            storage = rule.get("storage") or default
            if isinstance(alias, str) and alias in dirs:
                checks.setdefault(alias, set()).add(storage)
                if storage != default and rule.get("save_to"):
                    reserved.add(alias)
        for alias in dirs:
            if alias not in reserved:
                checks.setdefault(alias, set()).add(default)
        for alias, storages in checks.items():
            for name in sorted(storages):
                validate = getattr(self.get_provider("storage", name), "validate_dir_id", None)
                if validate is None:
                    continue
                try:
                    validate(dirs[alias])
                except ValueError as exc:
                    raise ValueError(f"save_dirs「{alias}」的目录 ID 无效：{exc}") from None

    @staticmethod
    def missing_storage(extension: Any, storage: Any) -> str | None:
        """扩展要求、而这个存储 Provider 没有提供的方法（requires_storage）；都提供时为 None。"""
        missing = [method for method in getattr(extension, "requires_storage", ()) if not hasattr(storage, method)]
        return "、".join(missing) or None

    def plugin_names(self) -> set[str]:
        """所有扩展（含能力槽的实现）的名称，即 plugins 下允许出现的键。"""
        names = {self.extension_name(obj) for groups in (self.hooks, self.listeners)
                 for items in groups.values() for obj in items}
        return names | {self.extension_name(obj) for entries in self.providers.values() for obj in entries.values()}

    def unclaimed_sections(self, cfg: dict) -> list[str]:
        """没有对应插件的 plugins.<名>（如删除了外部插件，设置还留着）。"""
        extensions = self.plugin_names()
        return [f"plugins.{name}" for name in cfg.get("plugins", {}) if name not in extensions]

    def catalog(self, config: dict) -> dict[str, Any]:
        """目录直接来自已加载注册表；新扩展声明 ui_fields 即可获得配置表单。"""
        def describe(obj, kind, slot):
            name = self.extension_name(obj)
            prefix = self.config_path(obj)
            return {
                'name': name, 'kind': kind, 'slot': slot,
                'label': getattr(obj, 'ui_label', name),
                'description': getattr(obj, 'ui_description', (obj.__doc__ or '').strip().split('\n')[0]),
                'enabled': self.is_enabled(obj, config),
                'order': getattr(obj, 'order', None),
                # 前端按完整路径读写；插件声明的 ui_fields 是相对 plugins.<名> 的路径
                'fields': [{**f, 'path': f"{prefix}.{f['path']}"} for f in getattr(obj, 'ui_fields', [])],
                'config_section': prefix,
                'config_type': getattr(obj, 'ui_config_type', None),
                # 不能配合使用的存储 Provider（缺少扩展要求的方法），管理台据此提示
                'unsupported_storage': [storage for storage, provider in self.providers.get('storage', {}).items()
                                        if self.missing_storage(obj, provider)],
                'actions': list(getattr(obj, 'ui_actions', ())),
            }
        return {
            'providers': {kind: [describe(obj, 'provider', kind) for obj in entries.values()]
                          for kind, entries in self.providers.items()},
            'hooks': _merge_by_name([describe(obj, 'hook', slot) for slot, entries in self.hooks.items()
                                     for obj in entries]),
            'events': _merge_by_name([describe(obj, 'event', slot) for slot, entries in self.listeners.items()
                                      for obj in entries]),
            'load_errors': list(self.load_errors),
        }

    def summary(self) -> dict[str, Any]:
        return {
            "providers": {k: list(v) for k, v in self.providers.items()},
            "hooks": {k: len(v) for k, v in self.hooks.items()},
            "listeners": {k: len(v) for k, v in self.listeners.items()},
        }


# 装饰器只记录类；客户端在 discover 时按当时的运行环境实例化。
_DECLARATIONS: list[tuple[str, dict[str, Any], type]] = []
# 外部扩展的模块名：只有它们的构造失败会被隔离。
_EXTERNAL_MODULES: set[str] = set()


def register(kind: str, **kw: Any) -> Callable[[type], type]:
    """声明式注册。

    - ``kind="provider"``：需再给 ``ptype``（source/parser/decision/storage/notify）
    - ``kind="hook"``：需给 ``stage`` 与可选 ``order``
    - ``kind="event"``：需给 ``event``
    这些参数也可以直接作为类属性写在类里；装饰器参数优先。
    """

    def deco(cls: type) -> type:
        # 同一个模块被再次导入（如外部扩展重新加载，或 sys.modules 被清掉后重新导入）时会再声明一次：
        # 用新导入的类替换原来那份，不能注册出两个同样的扩展（事件会处理两遍）
        same = (kind, cls.__module__, cls.__qualname__, repr(sorted(kw.items())))
        for index, (old_kind, old_kw, old_cls) in enumerate(_DECLARATIONS):
            if (old_kind, old_cls.__module__, old_cls.__qualname__, repr(sorted(old_kw.items()))) == same:
                _DECLARATIONS[index] = (kind, kw, cls)
                return cls
        _DECLARATIONS.append((kind, kw, cls))
        return cls

    return deco


def _merge_by_name(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同名扩展共用一个开关，在目录里只展示一项，slot 合并为逗号分隔。"""
    merged: dict[str, dict[str, Any]] = {}
    for item in items:
        if item['name'] in merged:
            merged[item['name']]['slot'] += f",{item['slot']}"
        else:
            merged[item['name']] = dict(item)
    return list(merged.values())


def _is_under(module: str, names: set[str]) -> bool:
    return any(module == name or module.startswith(name + ".") for name in names)


def _instantiate(registry: Registry, errors: list[dict[str, str]] | None = None,
                 active: set[str] | None = None) -> None:
    """active 为本次配置下的外部模块；之前其他配置加载过的外部扩展不会被实例化。"""
    for kind, kw, cls in _DECLARATIONS:
        if _is_under(cls.__module__, _EXTERNAL_MODULES) and not _is_under(cls.__module__, active or set()):
            continue
        try:
            obj = cls()
            # 允许装饰器参数覆盖/补齐类属性
            for k, v in kw.items():
                if k not in ("ptype",):
                    setattr(obj, k, v)
            if kind == "provider":
                registry.add_provider(kw["ptype"], obj)
            elif kind == "hook":
                registry.add_hook(obj)
            elif kind == "event":
                registry.add_listener(obj)
        except Exception as exc:  # noqa: BLE001
            # 内置扩展构造或声明有误是缺陷，照常抛出；外部扩展失败隔离。
            if not _is_under(cls.__module__, _EXTERNAL_MODULES):
                raise
            log.exception("外部扩展实例化失败：%s", cls.__name__)
            if errors is not None:
                errors.append({"source": f"{cls.__module__}.{cls.__name__}",
                               "error": f"{type(exc).__name__}: {exc}"[:300]})


def _load_external(errors: list[dict[str, str]], plugin_dirs: list[str | Path] | None) -> set[str]:
    """导入外部扩展目录（默认 data/plugins）与 entry point，返回本次配置涉及的模块名；同一文件在进程内只执行一次。"""
    active: set[str] = set()
    for directory in (plugin_dirs if plugin_dirs is not None else [paths.PLUGINS]):
        root = Path(directory).expanduser()
        if not root.is_dir():
            if plugin_dirs is not None:  # 默认目录没建就是没有外部扩展
                errors.append({"source": str(root), "error": "扩展目录不存在"})
            continue
        for path in sorted(root.iterdir()):
            if path.name.startswith(("_", ".")):
                continue
            target = path / "__init__.py" if path.is_dir() else path
            if not target.is_file() or target.suffix != ".py":
                continue
            digest = hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:8]
            module_name = f"reelay_ext_{digest}_{path.stem}"
            if module_name in sys.modules:
                active.add(module_name)
                continue
            try:
                spec = importlib.util.spec_from_file_location(
                    module_name, target,
                    submodule_search_locations=[str(path)] if path.is_dir() else None)
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                _EXTERNAL_MODULES.add(module_name)
                spec.loader.exec_module(module)
                active.add(module_name)
            except Exception as exc:  # noqa: BLE001 - 外部扩展失败隔离
                sys.modules.pop(module_name, None)
                log.exception("外部扩展加载失败：%s", path)
                errors.append({"source": str(path), "error": f"{type(exc).__name__}: {exc}"[:300]})
    try:
        from importlib.metadata import entry_points
        points = entry_points(group="reelay.plugins")
    except Exception:  # noqa: BLE001
        points = []
    for point in points:
        try:
            _EXTERNAL_MODULES.add(point.module)
            point.load()
            active.add(point.module)
        except Exception as exc:  # noqa: BLE001
            log.exception("entry point 扩展加载失败：%s", point.name)
            errors.append({"source": f"entry_point:{point.name}", "error": f"{type(exc).__name__}: {exc}"[:300]})
    return active


PLUGIN_PACKAGE = "reelay.plugins"


PROVIDER_PACKAGE = "reelay.providers"


@functools.cache
def builtin_settings() -> dict[str, Any]:
    """内置插件自己的设置模块 ``reelay/plugins/<名>/settings.py``（包名即插件名）。

    提供 ``DEFAULTS`` 与 ``normalize(section)``。读配置文件、管理台校验时还没有实例化注册表，
    所以按包路径查找：只导入确实包含 settings 模块的插件，避免提前执行其他内置插件的 ``__init__.py``。
    """
    return _settings_modules(PLUGIN_PACKAGE)


@functools.cache
def provider_sections() -> dict[str, tuple[dict[str, Any], Callable[[dict], None]]]:
    """内置 Provider 声明的系统配置段：``reelay/providers/<包>/settings.py`` 的 ``SECTIONS``
    （段名 → (默认值, normalize(section))），如 115 存储的 ``p115`` 请求治理。

    这些段写在配置文件的 ``system`` 下，与内核自己的系统配置并列；内核只负责合并默认值并调用 normalize，
    不认识段里的键。段名不能与内核的系统配置重名，也不能在多个 Provider 之间重复。
    """
    found: dict[str, tuple[dict[str, Any], Callable[[dict], None]]] = {}
    for package, module in _settings_modules(PROVIDER_PACKAGE).items():
        for name, spec in getattr(module, "SECTIONS", {}).items():
            if name in found:
                raise RuntimeError(f"系统配置段 {name} 被多个 Provider 声明（{package}）")
            found[name] = spec
    return found


def _settings_modules(package_name: str) -> dict[str, Any]:
    """package_name 下各子包自己的 ``settings`` 模块（子包名 → 模块）；没有 settings 的子包不导入。"""
    package = importlib.import_module(package_name)
    found: dict[str, Any] = {}
    for mod in pkgutil.iter_modules(package.__path__):
        if not mod.ispkg or mod.name.startswith("_"):
            continue
        finder_path = getattr(mod.module_finder, "path", None)
        if finder_path is not None:
            sub_dir = Path(finder_path) / mod.name
            if not any(sub.name == "settings" for sub in pkgutil.iter_modules([str(sub_dir)])):
                continue
        module = f"{package_name}.{mod.name}.settings"
        try:
            found[mod.name] = importlib.import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name != module:  # 没有设置模块是正常的；模块里自己缺依赖则要报出来
                raise
    return found


def discover(packages: tuple[str, ...] = (PROVIDER_PACKAGE, PLUGIN_PACKAGE),
             plugin_dirs: list[str | Path] | None = None) -> Registry:
    """导入内置包与外部扩展，触发 ``@register``，再统一实例化。plugin_dirs 默认只有 data/plugins。"""
    for pkg_name in packages:
        try:
            pkg = importlib.import_module(pkg_name)
        except ModuleNotFoundError:
            continue
        for mod in pkgutil.iter_modules(pkg.__path__):
            if mod.name.startswith("_"):
                continue
            importlib.import_module(f"{pkg_name}.{mod.name}")
    errors: list[dict[str, str]] = []
    active = _load_external(errors, plugin_dirs)
    registry = Registry()
    _instantiate(registry, errors, active)
    registry.load_errors = errors
    return registry
