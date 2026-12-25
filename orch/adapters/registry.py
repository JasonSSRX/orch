import hashlib
import importlib.util
import re
import sys
from pathlib import Path

from ..errors import OrchError
from ..security import redact
from .base import ADAPTER_API_VERSION, AgentAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter
from .generic import GenericAdapter
from .mock import MockAdapter
from .opencode import OpencodeAdapter
from .trae import TraeAdapter

BUILTIN_ADAPTERS = {
    "codex": CodexAdapter,
    "trae": TraeAdapter,
    "opencode": OpencodeAdapter,
    "dsh": DshAdapter,
    "mock": MockAdapter,
    "generic": GenericAdapter,
}
PLUGIN_KIND_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _plugin_path(kind, home=None):
    if not isinstance(kind, str) or not kind or ".." in kind:
        return None
    if not PLUGIN_KIND_RE.fullmatch(kind):
        return None
    if home is None or (isinstance(home, str) and not home.strip()):
        from ..config import orch_home
        base = orch_home()
    else:
        base = Path(home)
    try:
        base_resolved = base.resolve()
        if base_resolved == Path.cwd().resolve():
            return None
    except Exception:
        return None
    adapters_dir = base_resolved / "adapters"
    path = adapters_dir / f"{kind}.py"
    try:
        if path.resolve().parent != adapters_dir.resolve():
            return None
    except Exception:
        return None
    return path


def adapter_source(agent_config, home=None):
    kind = str((agent_config or {}).get("kind") or "")
    if kind == "generic":
        return "generic"
    if kind in BUILTIN_ADAPTERS:
        return "builtin"
    path = _plugin_path(kind, home)
    if path is not None and path.is_file():
        return "plugin"
    return "unknown"


def _plugin_error(kind, exc):
    return OrchError(
        "adapter_error",
        f"failed to load plugin adapter {kind}: {type(exc).__name__}: {redact(str(exc))}",
    )


def _plugin_module_name(kind, path):
    digest = hashlib.sha1(str(Path(path).resolve()).encode("utf-8")).hexdigest()[:10]
    safe_kind = re.sub(r"[^A-Za-z0-9_]", "_", kind)
    return f"orch_plugin_adapter_{safe_kind}_{digest}"


def _load_plugin(kind, path, config, cfg):
    spec = importlib.util.spec_from_file_location(_plugin_module_name(kind, path), str(path))
    if spec is None or spec.loader is None:
        raise OrchError(
            "adapter_error", f"failed to load plugin adapter {kind}: invalid module spec",
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        try:
            spec.loader.exec_module(module)
        except (Exception, SystemExit) as exc:
            raise _plugin_error(kind, exc) from exc
        version = getattr(module, "ADAPTER_API_VERSION", None)
        if not isinstance(version, int) or isinstance(version, bool) or version != ADAPTER_API_VERSION:
            raise OrchError(
                "adapter_api_incompatible",
                f"plugin adapter {kind} requires ADAPTER_API_VERSION == {ADAPTER_API_VERSION}",
            )
        cls = getattr(module, "ADAPTER_CLASS", None)
        if not isinstance(cls, type) or not issubclass(cls, AgentAdapter):
            raise OrchError(
                "adapter_error",
                f"plugin adapter {kind} ADAPTER_CLASS must be an AgentAdapter subclass",
            )
        try:
            adapter = cls(config, cfg)
        except (Exception, SystemExit) as exc:
            raise _plugin_error(kind, exc) from exc
        cls_kind = getattr(cls, "kind", "") or ""
        inst_kind = getattr(adapter, "kind", "") or ""
        if cls_kind:
            matched = cls_kind == kind
        elif inst_kind:
            matched = inst_kind == kind
        else:
            matched = str((getattr(adapter, "config", None) or {}).get("kind") or "") == kind
        if not matched:
            raise OrchError(
                "adapter_error",
                f"plugin adapter {kind} kind mismatch: {cls_kind or inst_kind}",
            )
        return adapter
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise


def create_adapter(agent_config, cfg=None, home=None):
    config = dict(agent_config or {})
    kind = str(config.get("kind") or "")
    cls = BUILTIN_ADAPTERS.get(kind)
    if cls is not None:
        return cls(config, cfg)
    path = _plugin_path(kind, home)
    if path is None or not path.is_file():
        raise OrchError("adapter_error", f"unknown adapter kind: {kind}")
    return _load_plugin(kind, path, config, cfg)
