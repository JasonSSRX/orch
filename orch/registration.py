import hashlib
import json


REGISTRATION_FIELDS = (
    "title", "task_type", "parent_task_id", "agent_id", "permission",
    "change_scope", "timeout_sec", "priority",
)


def _value(record, key):
    try:
        return record[key]
    except (KeyError, TypeError, IndexError):
        return None


def _scope_value(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def make_registration_snapshot(task, turn, project, prompt_text, decision_type):
    values = {}
    for field in REGISTRATION_FIELDS:
        value = _value(task, field)
        values[field] = _scope_value(value) if field == "change_scope" else value
    return {
        "task_id": _value(task, "id"),
        "turn_id": _value(turn, "id"),
        "turn_no": int(_value(turn, "turn_no") or 1),
        "decision_type": decision_type,
        "prompt_sha256": hashlib.sha256((prompt_text or "").encode("utf-8")).hexdigest(),
        "project_id": _value(project, "id"),
        "project_kind": _value(project, "kind"),
        "task": values,
    }


def snapshots_match(expected, actual):
    return expected == actual
