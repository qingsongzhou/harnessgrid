"""Read plan limits only. Never send a model prompt or persist CLI transcripts."""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone


def codex_windows(limits):
    windows = []
    for key in ("primary", "secondary"):
        item = limits.get(key) or {}
        used = item.get("usedPercent")
        minutes = item.get("windowDurationMins")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        reset = item.get("resetsAt")
        windows.append({
            "window": {300: "5h", 10080: "weekly"}.get(minutes, f"{minutes}m" if minutes else key),
            "remaining_fraction": (100 - used) / 100,
            "reset_time": datetime.fromtimestamp(reset, timezone.utc).isoformat() if reset else None,
        })
    return windows


def read_codex(timeout):
    with subprocess.Popen(["codex", "app-server"], cwd=Path.home(), text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            def rpc(method, request_id=None, **params):
                msg = dict(method=method, params=params)
                if request_id:
                    msg["id"] = request_id
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()
                if request_id:
                    for line in proc.stdout:
                        response = json.loads(line)
                        if response.get("id") == request_id:
                            return response.get("result") or {}
                    raise EOFError

            rpc("initialize", 1, clientInfo={"name": "harnessgrid", "version": "1"})
            rpc("initialized")
            return codex_windows(rpc("account/rateLimits/read", 2).get("rateLimits") or {})
        finally:
            timer.cancel()
            proc.kill()


def grok_windows(screen):
    # Only the plan tab has this label and meter. Context and session usage are unrelated.
    match = re.search(r"Weekly\s*limit(?:\s*\([^)]{1,80}\))?[\s│█░]+(\d{1,3})%\s*│*\s*Resets:\s*([A-Za-z]+ \d+, \d\d?:\d\d)", screen)
    if not match or int(match[1]) > 100:
        return []
    now = datetime.now()
    reset = datetime.strptime(f"{now.year} {match[2]}", "%Y %B %d, %H:%M")
    if now.month == 12 and reset.month == 1:
        reset = reset.replace(year=now.year + 1)
    return [{"window": "weekly", "remaining_fraction": (100-int(match[1])) / 100,
             "reset_time": reset.astimezone(timezone.utc).isoformat()}]


def read_grok(timeout):
    """A daemon thread may disappear before its finally block can close the dashboard."""
    if timeout <= 0:
        return []
    # A short-lived independent owner watches this process, including abrupt host
    # exits. Never send the dashboard transcript across the process boundary.
    cmd = [sys.executable, "-I", "-S", str(Path(__file__).resolve()), str(os.getpid()), str(timeout)]
    with subprocess.Popen(cmd, cwd=Path.home(), start_new_session=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as owner:
        try:
            data, _ = owner.communicate(timeout=timeout + 2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(owner.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            return []
        return json.loads(data) if owner.returncode == 0 and data else []


def _read_grok_dashboard(parent_pid, timeout):
    # Shell-only Grok installations expose plan usage exclusively through /usage.
    import fcntl
    import pty
    import select
    import struct
    import termios

    if os.getppid() != parent_pid:
        return []
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 45, 130, 0, 0))
        with subprocess.Popen(["grok", "dashboard"], cwd=Path.home(),
                              stdin=slave, stdout=slave, stderr=slave) as proc:
            try:
                deadline = time.monotonic() + timeout
                phase = 0
                buf = b""
                while os.getppid() == parent_pid and time.monotonic() < deadline and proc.poll() is None:
                    if not select.select([master], [], [], .15)[0]:
                        continue
                    buf = (buf + os.read(master, 16384))[-131072:]
                    screen = re.sub(r"\x1b(?:\[[0-9;?<>:]*[ -/]*[@-~]|\][^\x1b\x07]*(?:\x07|\x1b\\))",
                                    "", buf.decode(errors="ignore"))
                    if re.search(r"(?i)trust this|sign in to|trust folder", screen):
                        return []
                    if phase == 0 and "shortcuts" in screen and "prompt" in screen:
                        os.write(master, b"/usage")
                        phase, buf = 1, b""
                    elif phase == 1 and re.search(r"/usage\s*View usage", screen):
                        os.write(master, b"\r")
                        phase, buf = 2, b""
                    elif phase == 2 and (windows := grok_windows(screen)):
                        return windows
                return []
            finally:
                proc.kill()
    finally:
        os.close(master)
        os.close(slave)


if __name__ == "__main__":
    print(json.dumps(_read_grok_dashboard(int(sys.argv[1]), float(sys.argv[2]))))
