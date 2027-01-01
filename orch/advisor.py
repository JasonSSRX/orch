import hashlib
import json
import shutil
import time
import tomllib
from pathlib import Path

from .config import enabled_agent_ids
from .errors import OrchError
from .security import minimal_env, redact, redact_obj
from .util import new_id, now_iso, now_ms, run_process, write_text
from .registration import make_registration_snapshot


class ProviderFailure(Exception):
    def __init__(self, reason, detail=""):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


def rule_advisor(task_context, enabled_agents=None, default_timeout_sec=None):
    agents = list(enabled_agents or [])
    default_agent = (task_context.get("project_stats") or {}).get("default_agent")
    ranking = []
    if default_agent and default_agent in agents:
        ranking.append(default_agent)
    for agent_id in sorted(agents):
        if agent_id not in ranking:
            ranking.append(agent_id)
    if default_timeout_sec is None:
        default_timeout_sec = (task_context.get("task") or {}).get("timeout_sec", 1800)
    return {
        "schema_version": 1,
        "agent_ranking": ranking,
        "timeout_hint_sec": int(default_timeout_sec),
        "risk_flags": [],
        "labels": [],
    }


def validate_advice(obj, enabled_agents):
    if not isinstance(obj, dict):
        return None, "response must be a JSON object"
    schema_version = obj.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        return None, "schema_version must be 1"
    ranking = obj.get("agent_ranking")
    if not isinstance(ranking, list):
        return None, "agent_ranking must be a list"
    enabled = set(enabled_agents or [])
    filtered = []
    for item in ranking:
        if not isinstance(item, str):
            return None, "agent_ranking must contain strings"
        if item in enabled and item not in filtered:
            filtered.append(item)
    if not filtered:
        return None, "agent_ranking has no enabled agents"
    advice = {"schema_version": 1, "agent_ranking": filtered}
    if "timeout_hint_sec" in obj:
        hint = obj["timeout_hint_sec"]
        if isinstance(hint, bool) or not isinstance(hint, int) or not (60 <= hint <= 86400):
            return None, "timeout_hint_sec must be an integer in 60..86400"
        advice["timeout_hint_sec"] = hint
    for key in ("risk_flags", "labels"):
        if key in obj:
            items = obj[key]
            if not isinstance(items, list) or len(items) > 20:
                return None, f"{key} must be a list with at most 20 items"
            for item in items:
                if not isinstance(item, str) or len(item) > 64:
                    return None, f"{key} items must be strings up to 64 chars"
            advice[key] = list(items)
        else:
            advice[key] = []
    return advice, None


def _valid_provider_id(provider_id):
    return bool(provider_id) and all(c.isalnum() or c in "_-." for c in provider_id) and ".." not in provider_id


def provider_config_path(home, provider_id):
    if not _valid_provider_id(provider_id):
        return None
    return Path(home) / "advisors" / f"{provider_id}.toml"


def resolve_provider_command(command, config_dir):
    if not isinstance(command, list) or not command:
        return [], ["command_missing"]
    resolved = []
    missing = []
    for index, token in enumerate(command):
        token = str(token)
        candidate = Path(token)
        if candidate.is_file():
            resolved.append(token)
            continue
        rel = Path(config_dir) / token
        if rel.is_file():
            resolved.append(str(rel))
            continue
        if index == 0:
            found = shutil.which(token)
            if found:
                resolved.append(found)
                continue
            missing.append(token)
            resolved.append(token)
        else:
            suffix = candidate.suffix.lower()
            if suffix in (".py", ".cmd", ".bat", ".sh", ".ps1") and not candidate.is_absolute():
                missing.append(token)
            resolved.append(token)
    return resolved, missing


def load_provider(home, provider_id):
    if provider_id == "rule":
        raise ProviderFailure("provider_unavailable", "rule is builtin")
    path = provider_config_path(home, provider_id)
    if path is None or not path.is_file():
        raise ProviderFailure("provider_unavailable", f"advisor config not found: {provider_id}")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ProviderFailure("provider_unavailable", f"invalid advisor config: {exc}")
    if str(data.get("kind") or "subprocess") != "subprocess":
        raise ProviderFailure("provider_unavailable", "unsupported advisor kind")
    argv, missing = resolve_provider_command(data.get("command"), path.parent)
    if missing:
        raise ProviderFailure("provider_unavailable", f"command not found: {missing}")
    model_version = "unknown"
    model_dir = data.get("model_dir")
    if model_dir:
        md = Path(model_dir)
        if not md.is_absolute():
            md = path.parent / md
        card_path = md / "model_card.json"
        if not card_path.is_file():
            raise ProviderFailure("provider_unavailable", "model_card.json missing")
        try:
            card = json.loads(card_path.read_text(encoding="utf-8"))
        except Exception:
            card = {}
        if isinstance(card, dict):
            version = card.get("version")
            name = card.get("name")
            if version is not None:
                model_version = str(version)
            elif name:
                model_version = str(name)
    return {
        "id": str(data.get("id") or provider_id),
        "argv": argv,
        "config_dir": str(path.parent),
        "model_version": model_version,
        "timeout_ms": data.get("timeout_ms"),
        "max_response_bytes": data.get("max_response_bytes"),
    }


def run_subprocess_provider(provider, request_bytes, timeout_ms, max_bytes):
    timeout_sec = max(0.05, float(timeout_ms) / 1000.0)
    try:
        code, stdout, _stderr, timed_out = run_process(
            provider["argv"], stdin_data=request_bytes,
            timeout=timeout_sec,
            env=minimal_env(),
            text=False,
            max_output_bytes=max(int(max_bytes) + 65536, 65536),
        )
    except OSError as exc:
        raise ProviderFailure("provider_unavailable", str(exc)[:200])
    if timed_out:
        raise ProviderFailure("timeout", f"provider timed out after {timeout_ms}ms")
    if code != 0:
        raise ProviderFailure("nonzero_exit", f"exit code {code}")
    raw = stdout or b""
    if len(raw) > int(max_bytes):
        raise ProviderFailure("invalid_response", f"response exceeds {max_bytes} bytes")
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise ProviderFailure("invalid_response", f"invalid json: {exc}")


def _parse_scope(raw):
    try:
        value = json.loads(raw) if raw else []
        return value if isinstance(value, list) else []
    except ValueError:
        return []


def decision_type_for(turn):
    turn_no = int(turn.get("turn_no") or 1)
    return "task_continue" if turn_no > 1 else "task_submit"


def build_request_context(conn, home, task, turn, project, prompt_text, decision_id):
    timeout_sec = int(task.get("timeout_sec") or 1800)
    recent = conn.execute(
        "SELECT COUNT(*) AS c FROM tasks WHERE project_id = ? AND id != ?",
        (project["id"], task["id"]),
    ).fetchone()["c"]
    return {
        "schema_version": 1,
        "request_id": decision_id,
        "decision_type": decision_type_for(turn),
        "feature_schema_version": 1,
        "task": {
            "project_id": project["id"],
            "project_type": project["kind"],
            "task_type": task["task_type"],
            "title": redact(task.get("title") or ""),
            "prompt_chars": len(prompt_text or ""),
            "prompt_sha256": hashlib.sha256((prompt_text or "").encode("utf-8")).hexdigest(),
            "parent_task_id": task.get("parent_task_id"),
            "requested_agent": task.get("agent_id"),
            "permission": task.get("permission"),
            "scope": [redact(item) for item in _parse_scope(task.get("change_scope"))],
            "timeout_sec": timeout_sec,
            "priority": task.get("priority") or "normal",
            "attempt": int(turn.get("turn_no") or 1),
        },
        "project_stats": {
            "default_agent": project.get("default_agent"),
            "recent_task_count": int(recent),
        },
    }


def prepare_decision(conn, cfg, home, task, turn, project, prompt_text, explicit_timeout):
    advisor_cfg = cfg.get("advisor") or {}
    mode = str(advisor_cfg.get("mode") or "shadow").lower()
    if mode not in ("off", "shadow", "active"):
        mode = "shadow"
    decision_type = decision_type_for(turn)
    snapshot = make_registration_snapshot(task, turn, project, prompt_text, decision_type)
    if mode == "off":
        return {
            "decision_id": None, "applied_timeout": None, "applied_fields": [],
            "advice_status": "skipped", "mode": mode, "snapshot": snapshot,
            "decision_type": decision_type,
        }
    decision_id = new_id("dec")
    created_at = now_iso()
    created_ms = now_ms()
    ctx = build_request_context(conn, home, task, turn, project, prompt_text, decision_id)
    input_json = redact(json.dumps(ctx, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    input_hash = hashlib.sha256(input_json.encode("utf-8")).hexdigest()
    enabled = enabled_agent_ids(home)
    default_timeout = int(cfg.get("timeouts", {}).get("task_sec", 1800))
    rule_advice = rule_advisor(ctx, enabled, default_timeout)
    provider_id = str(advisor_cfg.get("provider") or "rule").strip() or "rule"
    effective = "rule"
    model_version = "rule-v1"
    advice = rule_advice
    advice_status = "ok"
    fallback_used = False
    fallback_reason = None
    latency_ms = 0
    if provider_id != "rule":
        started = time.monotonic()
        try:
            provider = load_provider(home, provider_id)
            max_bytes = int(provider.get("max_response_bytes") or advisor_cfg.get("max_response_bytes") or 4096)
            timeout_ms = int(provider.get("timeout_ms") or advisor_cfg.get("timeout_ms") or 1500)
            obj = run_subprocess_provider(provider, input_json.encode("utf-8"), timeout_ms, max_bytes)
            validated, error = validate_advice(obj, enabled)
            if error:
                raise ProviderFailure("invalid_response", error)
            advice = validated
            effective = provider_id
            model_version = provider.get("model_version", "unknown")
        except ProviderFailure as exc:
            advice_status = "fallback"
            fallback_used = True
            fallback_reason = exc.reason
        except Exception:
            advice_status = "fallback"
            fallback_used = True
            fallback_reason = "provider_unavailable"
        latency_ms = int((time.monotonic() - started) * 1000)
    advice = redact_obj(advice)
    applied_fields = []
    applied_timeout = None
    active_fields = advisor_cfg.get("active_fields") or []
    if mode == "active" and not explicit_timeout and "timeout_hint_sec" in active_fields:
        hint = advice.get("timeout_hint_sec")
        if isinstance(hint, int) and not isinstance(hint, bool) and 60 <= hint <= 86400:
            applied_fields = ["timeout_hint_sec"]
            applied_timeout = hint
    return {
        "decision_id": decision_id,
        "applied_timeout": applied_timeout,
        "applied_fields": applied_fields,
        "advice_status": advice_status,
        "effective_provider_id": effective,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "mode": mode,
        "snapshot": snapshot,
        "turn_run_dir": str(turn["run_dir"]),
        "decision_type": decision_type,
        "provider_id": provider_id,
        "model_version": model_version,
        "input_json": input_json,
        "input_hash": input_hash,
        "advice_json": redact(json.dumps(advice, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
        "advice": advice,
        "created_at": created_at,
        "created_ms": created_ms,
        "latency_ms": latency_ms,
    }


def persist_decision(conn, home, prepared):
    """Persist a prepared decision inside the caller's registration transaction."""
    decision_id = prepared.get("decision_id")
    if not decision_id:
        return prepared
    advisor_dir = Path(prepared["turn_run_dir"]) / "advisor"
    advisor_dir.mkdir(parents=True, exist_ok=True)
    write_text(advisor_dir / f"request_{decision_id}.json", prepared["input_json"] + "\n")
    response = {
        "schema_version": 1,
        "request_id": decision_id,
        "decision_id": decision_id,
        "decision_type": prepared["decision_type"],
        "provider_id": prepared["provider_id"],
        "effective_provider_id": prepared["effective_provider_id"],
        "model_version": prepared["model_version"],
        "mode": prepared["mode"],
        "advice_status": prepared["advice_status"],
        "fallback_used": prepared["fallback_used"],
        "fallback_reason": prepared["fallback_reason"],
        "advice": prepared["advice"],
        "applied_fields": prepared["applied_fields"],
        "latency_ms": prepared["latency_ms"],
        "created_at": prepared["created_at"],
    }
    write_text(
        advisor_dir / f"response_{decision_id}.json",
        redact(json.dumps(response, ensure_ascii=False, indent=2, sort_keys=True)) + "\n",
    )
    snapshot = prepared["snapshot"]
    conn.execute(
        "INSERT INTO advisor_decisions (id, task_id, turn_id, attempt, decision_type, provider_id,"
        " effective_provider_id, model_version, mode, input_json, input_hash, advice_json,"
        " advice_status, fallback_used, fallback_reason, applied_fields_json, latency_ms,"
        " created_at, created_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            decision_id, snapshot["task_id"], snapshot["turn_id"], int(snapshot["turn_no"]),
            prepared["decision_type"], prepared["provider_id"],
            prepared["effective_provider_id"], prepared["model_version"], prepared["mode"],
            prepared["input_json"], prepared["input_hash"], prepared["advice_json"],
            prepared["advice_status"], 1 if prepared["fallback_used"] else 0,
            prepared["fallback_reason"], json.dumps(prepared["applied_fields"], ensure_ascii=False),
            prepared["latency_ms"], prepared["created_at"], prepared["created_ms"],
        ),
    )
    return prepared


def evaluate_decision(conn, cfg, home, task, turn, project, prompt_text, explicit_timeout):
    prepared = prepare_decision(
        conn, cfg, home, task, turn, project, prompt_text, explicit_timeout,
    )
    return persist_decision(conn, home, prepared)
