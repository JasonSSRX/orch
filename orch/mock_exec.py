import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--permission", default="workspace-write")
    parser.add_argument("--resume", default="")
    args = parser.parse_args()
    prompt = sys.stdin.read() if not sys.stdin.isatty() else ""
    permission = args.permission
    session_id = args.resume or ("mock-" + uuid.uuid4().hex)
    emit({"type": "session", "session_id": session_id})

    final_message = "OK"
    exit_code = 0
    secret_echo = None
    cwd = Path.cwd().resolve()
    for raw_line in prompt.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        command = parts[0]
        if command == "MOCK_WRITE" and len(parts) >= 3:
            rel_path, text = parts[1], parts[2]
            target = (cwd / rel_path).resolve()
            try:
                target.relative_to(cwd)
            except ValueError:
                emit({"type": "error", "message": f"path_outside_cwd:{rel_path}"})
                exit_code = 2
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        elif command == "MOCK_SLEEP" and len(parts) >= 2:
            try:
                seconds = float(parts[1])
            except ValueError:
                seconds = 0
            deadline = time.monotonic() + max(0.0, seconds)
            while time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        elif command == "MOCK_EXIT" and len(parts) >= 2:
            try:
                exit_code = int(parts[1])
            except ValueError:
                exit_code = 2
        elif command == "MOCK_BAD_JSON":
            print("{not-json", flush=True)
        elif command == "MOCK_ECHO_SECRET":
            secret = os.environ.get("DEEPSEEK_API_KEY", "")
            emit({"type": "message", "text": f"SECRET={secret}"})
            secret_echo = secret
        elif command == "MOCK_FINAL":
            final_message = line.split(None, 1)[1] if len(parts) >= 2 else ""
    if secret_echo is not None:
        final_message = f"{final_message} SECRET={secret_echo}"
    emit({"type": "assistant", "message": {"content": [{"type": "text", "text": final_message}]}})
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
