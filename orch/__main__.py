import os
import sys


if sys.version_info < (3, 11):
    sys.stderr.write("orch: no usable Python 3.11+ interpreter found.\n")
    sys.stderr.write(
        "orch: install Python 3.11+ or set ORCH_PYTHON to a Python 3.11+ executable.\n"
    )
    if "ORCH_LAUNCHER" in os.environ and "ORCH_PYTHON" in os.environ:
        sys.stderr.write(
            'orch: ORCH_PYTHON="%s" is invalid: not found or version is below 3.11.\n'
            % os.environ.get("ORCH_PYTHON", "")
        )
    sys.exit(1)


from .cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
