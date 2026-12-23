"""One interactive Codex device grant. Only the initiating POST receives the challenge."""
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import threading

ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")
URL = re.compile(rb"https://(?:auth\.openai\.com|chatgpt\.com)/codex/device")
CODE = re.compile(rb"[A-Z0-9]{3,6}-[A-Z0-9]{3,6}")


class DeviceLogin:
    def __init__(self, meter, key):
        self.meter, self.key = meter, key
        self.home = Path(meter.home) / (".codex-" + key)
        self.lock = threading.Lock()
        self.running = False
        self.failed = False

    def begin(self):
        with self.lock:
            if self.running:
                return {"state": "busy"}
            self.running, self.failed = True, False
        reply = queue.Queue()
        threading.Thread(target=self.run, args=(reply,), daemon=True).start()
        try:
            return reply.get(timeout=20)
        except queue.Empty:
            return {"state": "failed"}

    def run(self, reply):
        proc = timer = None
        issued = success = False
        try:
            self.home.mkdir(mode=0o700, exist_ok=True)
            if self.home.is_symlink() or self.home.stat().st_mode & 0o077:
                return
            env = {"HOME": self.meter.home, "CODEX_HOME": str(self.home), "PATH": self.meter.path,
                   "LANG": "en_US.UTF-8", "NO_COLOR": "1", "RUST_LOG": "off"}
            proc = subprocess.Popen([str(self.meter.codex), "login", "--device-auth",
                                     "-c", 'cli_auth_credentials_store="file"'],
                                    env=env, cwd=self.home, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=True)
            def stop():
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            timer = threading.Timer(18, stop)
            timer.start()
            url = None
            for raw in proc.stdout:
                line = ANSI.sub(b"", raw).strip()
                if URL.fullmatch(line):
                    url = line.decode()
                elif url and CODE.fullmatch(line):
                    timer.cancel()
                    timer = threading.Timer(900, stop)
                    timer.start()
                    issued = True
                    reply.put({"state": "pending", "url": url, "challenge": line.decode()})
                    del line, raw
                    break
            proc.communicate()
            success = issued and proc.returncode == 0
            if success:
                self.meter.after_login()
        except (OSError, ValueError, subprocess.SubprocessError):
            success = False
        finally:
            if timer:
                timer.cancel()
            if proc:
                stop()
                proc.wait()
            with self.lock:
                self.running, self.failed = False, not success
            reply.put({"state": "failed"})
