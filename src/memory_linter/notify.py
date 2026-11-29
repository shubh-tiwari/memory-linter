"""Native desktop notifications (macOS / Linux), fire-and-forget."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys


def notify(title: str, message: str, subtitle: str = "") -> bool:
    try:
        if sys.platform == "darwin" and shutil.which("osascript"):
            script = (
                f"display notification {json.dumps(message)} with title {json.dumps(title)}"
                + (f" subtitle {json.dumps(subtitle)}" if subtitle else "")
                + ' sound name "Funk"'
            )
            subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if shutil.which("notify-send"):
            body = f"{subtitle}\n{message}" if subtitle else message
            subprocess.Popen(
                ["notify-send", "-u", "critical", "-a", "memory-linter", title, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
    except OSError:
        pass
    print(f"[memory-linter] {title}: {subtitle} {message}", file=sys.stderr)
    return False
