"""实际渲染资源的规范化指纹与已加载实现身份。"""
from __future__ import annotations

import hashlib
import importlib
import pkgutil
import struct
import sys
import threading
from dataclasses import dataclass, field
from types import CodeType, FunctionType
from typing import Any

from app.services.renderer.render_plan import ResourceIdentity, canonical_bytes, content_hash

_RENDERER_PACKAGE_NAMES = ("app.services.renderer", "app.conversion.docx_rules")
_RENDERER_MODULE_PREFIXES = tuple(f"{name}." for name in _RENDERER_PACKAGE_NAMES)
_PRELOAD_LOCK = threading.Lock()
_RENDERER_MODULES_PRELOADED = False


@dataclass(frozen=True, slots=True)
class RenderResourceInputs:
    """任务资源认证与单次渲染之间传递的私有输入字节。"""

    template_docx: bytes = field(repr=False)
    template_config: bytes | None = field(repr=False)
    symbol_rules: bytes = field(repr=False)
    logo: bytes | None = field(default=None, repr=False)


def normalized_resource_identity(*, template_content, config, logo_content, document_language):
    """渲染与声明对账共用同一规范化语义，避免比较文件 hash 与内容 hash。"""
    snapshot = config.model_dump(mode="json", exclude={"terminology", "sample_content", "language_overrides", "template_name", "output_filename"})
    snapshot["header"]["logo_path"] = None
    terminology = config.terminology
    rules = [{"source": rule.source, "pattern": rule.pattern, "replacement": rule.replacement,
        "priority": rule.priority, "apply_scope": rule.apply_scope, "enabled": rule.enabled,
        "regex_flags": rule.regex.flags if rule.regex is not None else None} for rule in terminology.rules] if terminology else []
    return ResourceIdentity(template_sha256=hashlib.sha256(template_content).hexdigest() if template_content is not None else None,
        effective_config_sha256=content_hash(snapshot), symbol_rules_sha256=content_hash(rules) if rules else None,
        logo_sha256=hashlib.sha256(logo_content).hexdigest() if logo_content is not None else None,
        document_language=document_language)


def _ensure_renderer_modules_loaded() -> None:
    """首次计算实现指纹前预加载渲染包全部子模块，避免惰性导入导致冷/热进程模块集合漂移。"""
    global _RENDERER_MODULES_PRELOADED
    if _RENDERER_MODULES_PRELOADED:
        return
    with _PRELOAD_LOCK:
        if _RENDERER_MODULES_PRELOADED:
            return
        for package_name in _RENDERER_PACKAGE_NAMES:
            package = importlib.import_module(package_name)
            package_path = getattr(package, "__path__", None)
            if package_path is None:
                continue
            for module_info in pkgutil.walk_packages(package_path, prefix=f"{package_name}."):
                if module_info.name not in sys.modules:
                    importlib.import_module(module_info.name)
        _RENDERER_MODULES_PRELOADED = True


def _canonical_code_const(value: Any) -> list[Any]:
    """将 CodeType.co_consts 常量转为带类型标签的确定性结构，隔离引用计数与哈希种子差异。"""
    if value is None:
        return ["none"]
    if value is Ellipsis:
        return ["ellipsis"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return ["int", value]
    if isinstance(value, float):
        return ["float", struct.pack("!d", value).hex()]
    if isinstance(value, complex):
        return ["complex", struct.pack("!d", value.real).hex(), struct.pack("!d", value.imag).hex()]
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, bytes):
        return ["bytes", value.hex()]
    if isinstance(value, bytearray):
        return ["bytearray", bytes(value).hex()]
    if isinstance(value, tuple):
        return ["tuple", [_canonical_code_const(item) for item in value]]
    if isinstance(value, frozenset):
        items = [_canonical_code_const(item) for item in value]
        items.sort(key=canonical_bytes)
        return ["frozenset", items]
    if isinstance(value, CodeType):
        return ["code", _canonical_code_payload(value)]
    raise TypeError(f"不支持的代码对象常量类型：{type(value).__qualname__}")


def _canonical_code_payload(code: CodeType) -> dict[str, Any]:
    """提取与执行语义等价且不含宿主路径和 marshal 引用表的规范化代码对象结构。"""
    return {
        "co_name": code.co_name,
        "co_qualname": code.co_qualname,
        "co_argcount": code.co_argcount,
        "co_posonlyargcount": code.co_posonlyargcount,
        "co_kwonlyargcount": code.co_kwonlyargcount,
        "co_nlocals": code.co_nlocals,
        "co_stacksize": code.co_stacksize,
        "co_flags": code.co_flags,
        "co_code": code.co_code.hex(),
        "co_exceptiontable": code.co_exceptiontable.hex(),
        "co_names": list(code.co_names),
        "co_varnames": list(code.co_varnames),
        "co_freevars": list(code.co_freevars),
        "co_cellvars": list(code.co_cellvars),
        "co_consts": [_canonical_code_const(item) for item in code.co_consts],
    }


def _code_object_sha256(code: CodeType) -> str:
    """计算单个 Python CodeType 的确定性 SHA-256，避免 CPython marshal v4 FLAG_REF 随引用计数漂移。"""
    return content_hash(_canonical_code_payload(code))


def renderer_implementation_identity() -> dict:
    """记录本进程已加载的实际 Python code，而非可在运行后改变的磁盘源码或 schema 号。"""
    _ensure_renderer_modules_loaded()
    loaded_modules = sorted(
        (
            (name, module)
            for name, module in tuple(sys.modules.items())
            if isinstance(name, str) and name.startswith(_RENDERER_MODULE_PREFIXES) and module is not None
        ),
        key=lambda item: item[0],
    )
    modules = {}
    for name, module in loaded_modules:
        codes = {}
        for symbol, value in sorted(vars(module).items()):
            if isinstance(value, FunctionType) and value.__module__ == name:
                codes[symbol] = _code_object_sha256(value.__code__)
            elif isinstance(value, type) and value.__module__ == name:
                for method_name, method in sorted(vars(value).items()):
                    method = method.__func__ if isinstance(method, (staticmethod, classmethod)) else method
                    if isinstance(method, FunctionType):
                        codes[symbol + "." + method_name] = _code_object_sha256(method.__code__)
        if codes:
            modules[name] = content_hash(codes)
    return {
        "schema_version": "renderer-python-code/v1",
        "implementation_sha256": content_hash(modules),
        "modules": modules,
    }
