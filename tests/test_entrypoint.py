#!/usr/bin/env python3
"""Run docker-entrypoint.sh's process handling (everything from cleanup() on) with a stand-in room:
the room's exit status must come through (also when the room fails while stopping), SIGTERM must reach
the room, a SIGTERM from before the room starts must keep it from starting, the log must be flushed, and
both logs must say how to stop the room here."""
import subprocess
import tempfile
import time
from pathlib import Path

source = (Path(__file__).resolve().parent.parent / "docker-entrypoint.sh").read_text()
tail = "EDEN_ROOM_NOW_FILE=\"$1.now\"\n" + source[source.index("cleanup() {"):]
with tempfile.TemporaryDirectory() as tmp:
    cases = [
        ("echo 'Room is open. Close with Q+Enter...'; exit 7", False, 7),
        ("sleep 30", True, 143),
        # a room that crashes while shutting down: its status, not the signal's 143
        ("trap 'exit 139' TERM; while :; do sleep 0.1; done", True, 139),
    ]
    for child, terminate, status in cases:
        script = Path(tmp) / "entrypoint.sh"
        script.write_text("#!/bin/bash\nset -euo pipefail\nEDEN_PID=\"\"\nSTOP_ASKED=\"\"\nLOG_FILE=\"$1\"\n"
                          f"CMD=(bash -c {child!r})\n" + tail)
        process = subprocess.Popen(["bash", str(script), str(Path(tmp) / "room.log")],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if terminate:
            time.sleep(0.2)
            process.terminate()
        output, _ = process.communicate(timeout=3)
        assert b"Eden Room Server stopped." in output, output
        assert process.returncode == status, process.returncode
        if not terminate:
            session_log = (Path(tmp) / "room.log").read_bytes()
            for log in (output, session_log):
                assert b"Room is open. Stop the process to close it cleanly.\n" in log, log
                assert b"Q+Enter" not in log, log
    # Stopped while the stats page starts: the room must not start any more.
    script = Path(tmp) / "early.sh"
    early = tail.replace("start_stats || ", "touch \"$1.up\"; sleep 1; start_stats || ", 1)
    assert early != tail, "the entrypoint no longer starts the stats page this way"
    script.write_text("#!/bin/bash\nset -euo pipefail\nEDEN_PID=\"\"\nSTOP_ASKED=\"\"\nLOG_FILE=\"$1\"\n"
                      "CMD=(sleep 30)\n" + early)
    log = Path(tmp) / "early.log"
    process = subprocess.Popen(["bash", str(script), str(log)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    while not Path(f"{log}.up").exists():
        time.sleep(0.01)
    process.terminate()
    output, _ = process.communicate(timeout=5)
    assert process.returncode == 0 and b"Starting eden-room" not in output, (process.returncode, output)
    assert b"Eden Room Server stopped." in output, output
print("entrypoint: exit status, SIGTERM handling and the room-open line passed")
