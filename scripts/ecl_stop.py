"""Project-local Stop command. Only a successful claim emits a continuation."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


def emit(payload):
    # Pipes on Windows can use different code pages in the caller and the child.
    sys.stdout.buffer.write((json.dumps(payload, ensure_ascii=True) + "\n").encode("ascii"))
    sys.stdout.buffer.flush()


def record_error(root, agent, step, exc):
    try:
        # Never log event bodies, messages, or command arguments.
        trace = exc.__traceback__
        while trace.tb_next:
            trace = trace.tb_next
        entry = {"at": datetime.now(timezone.utc).isoformat(), "agent": agent,
                 "step": step, "error": type(exc).__name__,
                 "source": f"{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}"}
        with (root / "state/evolution/stop-errors.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--register":
        from harness_runtime.hooks import register_checkout
        emit(register_checkout(Path(sys.argv[2]), Path(__file__).resolve().parents[1]))
        return
    if len(sys.argv) != 3 or sys.argv[1] != "--agent":
        return
    root = None
    agent = sys.argv[2]
    step = "load"
    try:
        root = Path(__file__).resolve().parents[1]
        if not (root / "state/evolution/pending.json").is_file():
            return
        from harness_runtime.hooks import stop
        from harness_runtime.transactions import LockBusy
        step = "input"
        event = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        step = "claim"
        try:
            response = stop(root, agent, event)
        except LockBusy:
            return
        if response:
            step = "output"
            emit(response)
    except Exception as exc:
        record_error(root, agent, step, exc)


if __name__ == "__main__":
    main()
