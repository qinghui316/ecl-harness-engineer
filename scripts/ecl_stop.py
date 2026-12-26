"""Project-local Stop command. Only a successful claim emits a continuation."""
import json
import sys
from pathlib import Path


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--register":
        from harness_runtime.hooks import register_checkout
        print(json.dumps(register_checkout(Path(sys.argv[2]), Path(__file__).resolve().parents[1])))
        return
    try:
        if len(sys.argv) != 3 or sys.argv[1] != "--agent":
            return
        root = Path(__file__).resolve().parents[1]
        if not (root / "state/evolution/pending.json").is_file():
            return
        from harness_runtime.hooks import stop
        response = stop(root, sys.argv[2], json.load(sys.stdin))
        if response:
            print(json.dumps(response))
    except Exception:
        # A host must never interpret a broken adapter as a request to continue.
        return


if __name__ == "__main__":
    main()
