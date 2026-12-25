import datetime
import hashlib
import json
import tomllib
from pathlib import Path

from . import db
from .advisor import (
    ProviderFailure, load_provider, provider_config_path, resolve_provider_command,
    rule_advisor, run_subprocess_provider, validate_advice,
)
from .config import enabled_agent_ids
from .errors import OrchError
from .security import redact
from .util import write_text


def _parse_json(raw, default):
    try:
        value = json.loads(raw) if raw else default
        return value
    except ValueError:
        return default


def advisor_status(conn, cfg, home):
    advisor_cfg = cfg.get("advisor") or {}
    total = conn.execute("SELECT COUNT(*) AS c FROM advisor_decisions").fetchone()["c"]
    fallback = conn.execute(
        "SELECT COUNT(*) AS c FROM advisor_decisions WHERE fallback_used = 1"
    ).fetchone()["c"]
    last = db.fetchone(
        conn, "SELECT effective_provider_id, model_version FROM advisor_decisions"
        " ORDER BY created_ms DESC, id DESC LIMIT 1",
    )
    configured_provider = str(advisor_cfg.get("provider") or "rule")
    effective_provider = last["effective_provider_id"] if last else (
        "rule" if configured_provider == "rule" else configured_provider
    )
    model_version = last["model_version"] if last else (
        "rule-v1" if configured_provider == "rule" else "unknown"
    )
    if not last and configured_provider != "rule":
        try:
            model_version = load_provider(home, configured_provider).get("model_version", "unknown")
        except ProviderFailure:
            model_version = "unknown"
    active_fields = list(advisor_cfg.get("active_fields") or [])
    ignored = [f for f in active_fields if f != "timeout_hint_sec"]
    return {
        "config": {
            "provider": configured_provider,
            "mode": advisor_cfg.get("mode", "shadow"),
            "timeout_ms": advisor_cfg.get("timeout_ms", 1500),
            "max_response_bytes": advisor_cfg.get("max_response_bytes", 4096),
            "active_fields": active_fields,
            "ignored_active_fields": ignored,
        },
        "effective_provider": effective_provider,
        "effective_provider_id": effective_provider,
        "effective_model_version": model_version,
        "model_version": model_version,
        "decisions_total": total,
        "fallback_count": fallback,
    }


def list_decisions(conn, task_id=None):
    if task_id:
        rows = db.fetchall(
            conn, "SELECT * FROM advisor_decisions WHERE task_id = ? ORDER BY created_ms, id", (task_id,),
        )
    else:
        rows = db.fetchall(conn, "SELECT * FROM advisor_decisions ORDER BY created_ms, id")
    decisions = []
    for row in rows:
        item = dict(row)
        item["input"] = _parse_json(row["input_json"], {})
        item["advice"] = _parse_json(row["advice_json"], {})
        item["applied_fields"] = _parse_json(row["applied_fields_json"], [])
        item["fallback_used"] = bool(row["fallback_used"])
        decisions.append(item)
    return {"decisions": decisions, "count": len(decisions)}


def _synthetic_request(cfg, enabled):
    default_agent = enabled[0] if enabled else None
    return {
        "schema_version": 1,
        "request_id": "dec_check",
        "decision_type": "task_submit",
        "feature_schema_version": 1,
        "task": {
            "project_id": "proj_check",
            "project_type": "git",
            "task_type": "edit",
            "title": "advisor-check",
            "prompt_chars": 0,
            "prompt_sha256": hashlib.sha256(b"").hexdigest(),
            "parent_task_id": None,
            "requested_agent": default_agent,
            "permission": "read-only",
            "scope": [],
            "timeout_sec": int(cfg.get("timeouts", {}).get("task_sec", 1800)),
            "priority": "normal",
            "attempt": 1,
        },
        "project_stats": {"default_agent": default_agent, "recent_task_count": 0},
    }


def check_provider(cfg, home, provider_id):
    enabled = enabled_agent_ids(home)
    checks = []
    synthetic = _synthetic_request(cfg, enabled)
    if provider_id == "rule":
        advice = rule_advisor(synthetic, enabled, int(cfg.get("timeouts", {}).get("task_sec", 1800)))
        validated, error = validate_advice(advice, enabled)
        checks.append({"name": "rule_response", "ok": validated is not None, "detail": error or "schema valid"})
        ok = all(item["ok"] for item in checks)
        return {"ok": ok, "provider": "rule", "checks": checks, "error": None if ok else error, "model_version": "rule-v1"}
    path = provider_config_path(home, provider_id)
    if path is None or not path.is_file():
        detail = f"config not found: advisors/{provider_id}.toml"
        checks.append({"name": "config", "ok": False, "detail": detail})
        return {"ok": False, "provider": provider_id, "checks": checks, "error": detail, "model_version": "unknown"}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        config_ok = str(data.get("kind") or "subprocess") == "subprocess" and isinstance(data.get("command"), list)
        checks.append({"name": "config", "ok": config_ok, "detail": "config parsed" if config_ok else "invalid kind/command"})
    except Exception as exc:
        checks.append({"name": "config", "ok": False, "detail": f"invalid toml: {exc}"})
        return {"ok": False, "provider": provider_id, "checks": checks, "error": f"invalid toml: {exc}", "model_version": "unknown"}
    argv, missing = resolve_provider_command(data.get("command"), path.parent)
    checks.append({
        "name": "command", "ok": not missing,
        "detail": "command resolved" if not missing else f"missing: {missing}",
    })
    model_card_ok = True
    model_dir = data.get("model_dir")
    if model_dir:
        md = Path(model_dir)
        if not md.is_absolute():
            md = path.parent / md
        model_card_ok = (md / "model_card.json").is_file()
    checks.append({
        "name": "model_card", "ok": model_card_ok,
        "detail": "ok" if model_card_ok else "model_card.json missing",
    })
    if not config_ok or missing or not model_card_ok:
        error = "config/command/model_card check failed"
        return {"ok": False, "provider": provider_id, "checks": checks, "error": error, "model_version": "unknown"}
    try:
        provider = load_provider(home, provider_id)
        advisor_cfg = cfg.get("advisor") or {}
        max_bytes = int(provider.get("max_response_bytes") or advisor_cfg.get("max_response_bytes") or 4096)
        timeout_ms = int(provider.get("timeout_ms") or advisor_cfg.get("timeout_ms") or 1500)
        request_bytes = json.dumps(synthetic, ensure_ascii=False, sort_keys=True).encode("utf-8")
        obj = run_subprocess_provider(provider, request_bytes, timeout_ms, max_bytes)
        validated, error = validate_advice(obj, enabled)
        checks.append({
            "name": "response", "ok": validated is not None,
            "detail": "schema valid" if validated is not None else error,
        })
        ok = all(item["ok"] for item in checks)
        return {
            "ok": ok, "provider": provider_id, "checks": checks,
            "error": None if ok else error, "model_version": provider.get("model_version", "unknown"),
        }
    except ProviderFailure as exc:
        detail = f"{exc.reason}: {exc.detail}"
        checks.append({"name": "response", "ok": False, "detail": detail})
        return {"ok": False, "provider": provider_id, "checks": checks, "error": detail, "model_version": "unknown"}


def export_decisions(conn, home, out_path, since=None):
    if since:
        try:
            datetime.date.fromisoformat(since)
        except ValueError:
            raise OrchError("invalid_argument", f"invalid --since date: {since}")
    sql = (
        "SELECT d.*, t.status AS task_status, t.agent_id AS actual_agent_id,"
        " t.task_type AS task_type, t.project_id AS project_id,"
        " t.verify_status AS task_verify_status, t.conflict_files AS task_conflict_files,"
        " t.kind AS task_kind,"
        " COALESCE(tr.status, t.status) AS outcome_status,"
        " COALESCE(tr.exit_code, t.exit_code) AS outcome_exit_code,"
        " COALESCE(tr.duration_ms, t.duration_ms) AS outcome_duration_ms,"
        " COALESCE(tr.error_code, t.error_code) AS outcome_error_code"
        " FROM advisor_decisions d LEFT JOIN tasks t ON t.id = d.task_id"
        " LEFT JOIN task_turns tr ON tr.id = d.turn_id"
        " ORDER BY d.created_ms, d.id"
    )
    rows = db.fetchall(conn, sql)
    lines = []
    for row in rows:
        if since and str(row["created_at"])[:10] < since:
            continue
        conflict_files = _parse_json(row.get("task_conflict_files"), [])
        task_status = row.get("task_status")
        outcome_status = row.get("outcome_status")
        verify_status = row.get("task_verify_status")
        if verify_status == "passed":
            verify_passed = True
        elif verify_status == "failed":
            verify_passed = False
        elif task_status == "verified":
            verify_passed = True
        else:
            verify_passed = None
        conflict_flag = bool(conflict_files) or task_status == "needs_integration"
        human_intervention = bool(conflict_flag) or outcome_status in (
            "needs_integration", "failed", "timeout",
        )
        record = {
            "decision_id": row["id"],
            "decision_type": row["decision_type"],
            "created_at": row["created_at"],
            "task_id": row["task_id"],
            "turn_id": row["turn_id"],
            "attempt": row["attempt"],
            "provider_id": row["provider_id"],
            "effective_provider_id": row["effective_provider_id"],
            "model_version": row["model_version"],
            "mode": row["mode"],
            "input": _parse_json(row["input_json"], {}),
            "advice": _parse_json(row["advice_json"], {}),
            "advice_status": row["advice_status"],
            "fallback_used": bool(row["fallback_used"]),
            "fallback_reason": row["fallback_reason"],
            "applied_fields": _parse_json(row["applied_fields_json"], []),
            "actual_agent_id": row.get("actual_agent_id"),
            "task_type": row.get("task_type"),
            "project_id": row.get("project_id"),
            "outcome": {
                "status": outcome_status,
                "exit_code": row.get("outcome_exit_code"),
                "duration_ms": row.get("outcome_duration_ms"),
                "retry_count": max(0, int(row.get("attempt") or 1) - 1),
                "verify_passed": verify_passed,
                "conflict_flag": conflict_flag,
                "human_intervention": human_intervention,
                "tokens_used": None,
                "error_code": row.get("outcome_error_code"),
            },
        }
        lines.append(redact(json.dumps(record, ensure_ascii=False, sort_keys=True)))
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    write_text(out, ("\n".join(lines) + "\n") if lines else "")
    return {"out": str(out.resolve()), "rows": len(lines)}
