"""macOS menu-bar launcher and local wake-word listener for OpenUltron.

Starts and supervises OmniRoute (127.0.0.1:20128), the Ultron API backend
(127.0.0.1:8000), and the Vite HUD (127.0.0.1:5173) without requiring any
Terminal windows. Adopts services that are already running.

The local wake-word listener captures microphone audio strictly on-device with
faster-whisper and triggers when it hears "charge the Ultron" (or close
phonetic variants), then opens/focuses the Ultron HUD and responds out loud.
"""

from __future__ import annotations

import collections
import fcntl
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = Path.home() / ".openjarvis"
LOCK_FILE = CONFIG_DIR / "mac_app.lock"
LOG_FILE = CONFIG_DIR / "mac_app.log"
OMNI_LOG = CONFIG_DIR / "omniroute.log"
FRONTEND_LOG = CONFIG_DIR / "frontend.log"

OMNI_PORT = 20128
API_PORT = 8000
HUD_PORT = 5173
HUD_URL = f"http://127.0.0.1:{HUD_PORT}/ultron"

SR = 16000
CHUNK = 1280  # 80 ms frames

CHARGE_WAKE_RE = re.compile(
    r"\bcharge\b(?:\s+\w+){0,2}\s+"
    r"(?:ultron|ultrons|ultran|altron|all\s*tron|ul\s*tron|ultra\s*on)\b",
    re.I,
)

WAKE_REPLY = "Ultron is online, sir."


def _setup_logging() -> logging.Logger:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("ultron.mac")
    if not log.handlers:
        log.setLevel(logging.INFO)
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    return log


log = _setup_logging()


def _base_env() -> dict[str, str]:
    env = os.environ.copy()
    extra = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(Path.home() / ".local" / "bin"),
    ]
    current = env.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin").split(":")
    parts = [p for p in extra if p not in current] + current
    env["PATH"] = ":".join(parts)
    return env


def _find_bin(name: str) -> str | None:
    env = _base_env()
    found = shutil.which(name, path=env["PATH"])
    if found:
        return found
    for d in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")):
        cand = Path(d) / name
        if cand.exists() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _api_healthy(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{API_PORT}/health", timeout=timeout
        ) as resp:
            return resp.status == 200
    except Exception:
        return False


def _wait_until(fn, timeout: float = 45.0, interval: float = 0.5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return False


def open_hud() -> None:
    """Open or focus the native Ultron Tauri window, falling back to Chrome."""
    native_app = Path("/Applications/Ultron.app")
    if native_app.exists():
        r = subprocess.run(
            ["open", str(native_app)],
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode == 0:
            log.info("Opened/focused native Tauri app: %s", native_app)
            return
        log.warning(
            "Native Ultron.app launch failed: %s", (r.stderr or r.stdout).strip()
        )

    focus_script = """
if application "Google Chrome" is running then
  tell application "Google Chrome"
    repeat with w in windows
      set idx to 0
      repeat with t in tabs of w
        set idx to idx + 1
        try
          set u to URL of t
          if u starts with "http://127.0.0.1:5173" or u starts with "http://localhost:5173" then
            set active tab index of w to idx
            set index of w to 1
            activate
            return "focused"
          end if
        end try
      end repeat
    end repeat
  end tell
end if
return "not_open"
"""
    r = subprocess.run(
        ["osascript", "-e", focus_script],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode == 0 and r.stdout.strip() == "focused":
        log.info("Focused existing Ultron HUD window")
        return

    chrome = Path("/Applications/Google Chrome.app")
    if chrome.exists():
        r = subprocess.run(
            ["open", "-na", str(chrome), "--args", f"--app={HUD_URL}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode == 0:
            log.info("Opened Ultron HUD via Chrome --app=%s", HUD_URL)
            return
        log.warning("Chrome --app launch failed: %s", (r.stderr or r.stdout).strip())
    webbrowser.open(HUD_URL)
    log.info("Opened Ultron HUD via default browser: %s", HUD_URL)


def speak_greeting(text: str = WAKE_REPLY) -> None:
    """Speak a brief response using macOS `say` (non-blocking)."""
    if sys.platform != "darwin":
        return

    def _run() -> None:
        try:
            subprocess.run(["say", text], check=False, timeout=10)
        except Exception:
            log.warning("say failed", exc_info=True)

    threading.Thread(target=_run, daemon=True).start()


def _kill_group(proc: subprocess.Popen[Any] | None, name: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=5)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass
    log.info("Stopped managed process %s", name)


class ServiceManager:
    """Starts and monitors OmniRoute, Ultron backend, and Vite frontend."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.omni_proc: subprocess.Popen[Any] | None = None
        self.fe_proc: subprocess.Popen[Any] | None = None
        self._omni_fh: Any = None
        self._fe_fh: Any = None
        self.started_api = False

    def status(self) -> dict[str, bool]:
        return {
            "omni": _port_open(OMNI_PORT),
            "api": _api_healthy(timeout=0.8),
            "hud": _port_open(HUD_PORT),
        }

    def status_line(self) -> str:
        st = self.status()
        mark = lambda ok: "✓" if ok else "✗"
        return f"OmniRoute {mark(st['omni'])} · Backend {mark(st['api'])} · UI {mark(st['hud'])}"

    def ensure_all(self) -> dict[str, bool]:
        with self._lock:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            env = _base_env()

            if not _port_open(OMNI_PORT):
                omni = _find_bin("omniroute")
                if omni:
                    log.info("Starting OmniRoute via %s", omni)
                    oenv = env.copy()
                    oenv["OMNIROUTE_SERVER_HOST"] = "127.0.0.1"
                    self._omni_fh = open(OMNI_LOG, "a", encoding="utf-8")
                    self.omni_proc = subprocess.Popen(
                        [omni, "--no-open"],
                        env=oenv,
                        stdin=subprocess.DEVNULL,
                        stdout=self._omni_fh,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                else:
                    log.warning("omniroute binary not found on PATH")
            else:
                log.info("Adopting existing OmniRoute on %d", OMNI_PORT)

            if not _api_healthy():
                uv = _find_bin("uv")
                if uv:
                    log.info("Starting Ultron backend via %s", uv)
                    r = subprocess.run(
                        [
                            uv,
                            "run",
                            "--extra",
                            "desktop",
                            "ultron",
                            "start",
                            "--port",
                            str(API_PORT),
                        ],
                        cwd=REPO_ROOT,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    if r.returncode != 0:
                        log.warning(
                            "ultron start returned %d: %s",
                            r.returncode,
                            (r.stderr or r.stdout).strip()[:400],
                        )
                    else:
                        self.started_api = True
                else:
                    log.warning("uv binary not found on PATH")
            else:
                log.info("Adopting existing Ultron backend on %d", API_PORT)

            if not _port_open(HUD_PORT):
                npm = _find_bin("npm")
                frontend_dir = REPO_ROOT / "frontend"
                if npm and frontend_dir.exists():
                    log.info("Starting Vite HUD via %s", npm)
                    fenv = env.copy()
                    fenv["VITE_API_URL"] = ""
                    fenv["OPENJARVIS_VITE_PROXY_TARGET"] = f"http://127.0.0.1:{API_PORT}"
                    self._fe_fh = open(FRONTEND_LOG, "a", encoding="utf-8")
                    self.fe_proc = subprocess.Popen(
                        [
                            npm,
                            "run",
                            "dev",
                            "--",
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(HUD_PORT),
                            "--strictPort",
                        ],
                        cwd=frontend_dir,
                        env=fenv,
                        stdin=subprocess.DEVNULL,
                        stdout=self._fe_fh,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                else:
                    log.warning("npm or frontend directory missing")
            else:
                log.info("Adopting existing Vite HUD on %d", HUD_PORT)

        _wait_until(lambda: _port_open(HUD_PORT), timeout=30.0)
        _wait_until(lambda: _api_healthy(timeout=1.0), timeout=30.0)
        st = self.status()
        log.info("Service check: %s", st)
        return st

    def stop_managed(self, *, stop_all: bool = False) -> None:
        with self._lock:
            _kill_group(self.fe_proc, "frontend")
            self.fe_proc = None
            if stop_all or self.started_api:
                uv = _find_bin("uv")
                if uv:
                    subprocess.run(
                        [uv, "run", "ultron", "stop"],
                        cwd=REPO_ROOT,
                        env=_base_env(),
                        capture_output=True,
                        timeout=20,
                        check=False,
                    )
                self.started_api = False
            if stop_all:
                _kill_group(self.omni_proc, "omniroute")
                self.omni_proc = None
            elif self.omni_proc is not None:
                _kill_group(self.omni_proc, "omniroute")
                self.omni_proc = None
            for attr in ("_omni_fh", "_fe_fh"):
                fh = getattr(self, attr, None)
                if fh is not None:
                    try:
                        fh.close()
                    except Exception:
                        pass
                    setattr(self, attr, None)

    def restart_backend_and_ui(self) -> None:
        log.info("Restarting Ultron backend and frontend")
        with self._lock:
            _kill_group(self.fe_proc, "frontend")
            self.fe_proc = None
        uv = _find_bin("uv")
        if uv:
            subprocess.run(
                [uv, "run", "ultron", "stop"],
                cwd=REPO_ROOT,
                env=_base_env(),
                capture_output=True,
                timeout=20,
                check=False,
            )
        time.sleep(0.5)
        self.ensure_all()


class WakeListener:
    """Offline on-device listener for 'charge the Ultron' using faster-whisper."""

    def __init__(self, on_wake, on_state=None) -> None:
        self._on_wake = on_wake
        self._on_state = on_state
        self.enabled = threading.Event()
        self.enabled.set()
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._cooldown_until = 0.0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="ultron-wake", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def set_enabled(self, on: bool) -> None:
        if on:
            self.enabled.set()
        else:
            self.enabled.clear()
        if self._on_state:
            self._on_state()

    def trigger_cooldown(self, seconds: float = 5.0) -> None:
        self._cooldown_until = time.time() + seconds

    def _run(self) -> None:
        try:
            import numpy as np
            import sounddevice as sd
            from faster_whisper import WhisperModel
        except Exception:
            log.warning("Wake listener dependencies missing", exc_info=True)
            return

        model_name = os.environ.get("ULTRON_MAC_WAKE_MODEL", "base")
        try:
            log.info("Loading local faster-whisper model '%s' (int8, cpu)", model_name)
            stt = WhisperModel(model_name, device="cpu", compute_type="int8")
            log.info("Wake listener ready for 'charge the Ultron'")
        except Exception:
            log.warning("Failed to load faster-whisper model", exc_info=True)
            return

        while not self.stop_event.is_set():
            if not self.enabled.is_set():
                time.sleep(0.3)
                continue
            try:
                with sd.InputStream(
                    samplerate=SR,
                    channels=1,
                    dtype="int16",
                    blocksize=CHUNK,
                ) as stream:
                    log.info("Microphone stream open; listening locally")
                    self._loop(stream, stt, np)
            except Exception:
                log.warning("Microphone error; retrying in 5 s", exc_info=True)
                time.sleep(5)

    def _loop(self, stream, stt, np) -> None:
        noise = 300.0
        pre: collections.deque = collections.deque(maxlen=6)
        while not self.stop_event.is_set() and self.enabled.is_set():
            data, _overflow = stream.read(CHUNK)
            chunk = data[:, 0]
            if time.time() < self._cooldown_until:
                pre.clear()
                continue
            level = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2)))
            if level > max(noise * 3.0, 500.0):
                frames = [*pre, chunk]
                pre.clear()
                quiet = 0
                # Up to ~3.2 s of speech, stopping after ~0.56 s of silence.
                while len(frames) < 40 and quiet < 7 and not self.stop_event.is_set():
                    d, _ = stream.read(CHUNK)
                    c = d[:, 0]
                    frames.append(c)
                    lv = float(np.sqrt(np.mean(c.astype(np.float32) ** 2)))
                    quiet = quiet + 1 if lv < max(noise * 1.8, 250.0) else 0
                audio = np.concatenate(frames).astype(np.float32) / 32768.0
                audio = np.concatenate([audio, np.zeros(SR // 4, np.float32)])
                try:
                    segs, _ = stt.transcribe(
                        audio,
                        language="en",
                        beam_size=3,
                        vad_filter=True,
                        initial_prompt="charge the Ultron, Ultron, hey Ultron",
                    )
                    heard = " ".join(s.text for s in segs).strip()
                except Exception:
                    log.warning("Transcribe error", exc_info=True)
                    continue
                if heard:
                    log.info("Wake check heard: %s", heard[:120])
                if heard and CHARGE_WAKE_RE.search(heard):
                    log.info("Wake phrase matched: %s", heard[:120])
                    self.trigger_cooldown(6.0)
                    try:
                        self._on_wake()
                    except Exception:
                        log.warning("Wake callback failed", exc_info=True)
            else:
                pre.append(chunk)
                noise = noise * 0.98 + level * 0.02


def _make_icon(color: str):
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    outer = {
        "ready": (220, 38, 38, 120),
        "paused": (160, 160, 160, 100),
        "starting": (245, 158, 11, 130),
    }.get(color, (220, 38, 38, 120))
    inner = {
        "ready": (255, 59, 48, 255),
        "paused": (130, 130, 130, 255),
        "starting": (251, 191, 36, 255),
    }.get(color, (255, 59, 48, 255))
    draw.ellipse((6, 6, 58, 58), fill=outer)
    draw.ellipse((15, 15, 49, 49), fill=inner)
    draw.ellipse((24, 24, 40, 40), fill=(255, 220, 220, 255))
    return img


class UltronMacApp:
    def __init__(self) -> None:
        self.services = ServiceManager()
        self.wake = WakeListener(on_wake=self._handle_wake, on_state=self._refresh_icon)
        self._icon: Any = None
        self._stop = threading.Event()

    def _handle_wake(self) -> None:
        threading.Thread(target=self._wake_sequence, daemon=True).start()

    def _wake_sequence(self) -> None:
        self.wake.trigger_cooldown(6.0)
        speak_greeting(WAKE_REPLY)
        self.services.ensure_all()
        open_hud()
        self._refresh_icon()

    def _refresh_icon(self) -> None:
        if self._icon is None:
            return
        st = self.services.status()
        if not self.wake.enabled.is_set():
            color = "paused"
        elif all(st.values()):
            color = "ready"
        else:
            color = "starting"
        try:
            self._icon.icon = _make_icon(color)
            self._icon.update_menu()
        except Exception:
            pass

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            time.sleep(5)
            self._refresh_icon()

    def _on_open_hud(self, icon=None, item=None) -> None:
        threading.Thread(target=self._ensure_and_open, daemon=True).start()

    def _ensure_and_open(self) -> None:
        self.services.ensure_all()
        open_hud()
        self._refresh_icon()

    def _on_toggle_wake(self, icon=None, item=None) -> None:
        self.wake.set_enabled(not self.wake.enabled.is_set())

    def _on_test_wake(self, icon=None, item=None) -> None:
        self._handle_wake()

    def _on_repair(self, icon=None, item=None) -> None:
        threading.Thread(target=self._repair_async, daemon=True).start()

    def _repair_async(self) -> None:
        self.services.ensure_all()
        self._refresh_icon()

    def _on_restart(self, icon=None, item=None) -> None:
        threading.Thread(target=self._restart_async, daemon=True).start()

    def _restart_async(self) -> None:
        self.services.restart_backend_and_ui()
        self._refresh_icon()

    def _on_open_logs(self, icon=None, item=None) -> None:
        subprocess.run(["open", str(CONFIG_DIR)], check=False)

    def _on_quit_keep(self, icon=None, item=None) -> None:
        self._stop.set()
        self.wake.stop()
        if self._icon is not None:
            self._icon.stop()

    def _on_quit_all(self, icon=None, item=None) -> None:
        self._stop.set()
        self.wake.stop()
        self.services.stop_managed(stop_all=True)
        if self._icon is not None:
            self._icon.stop()

    def run(self) -> None:
        import pystray

        log.info("UltronMacApp starting (repo=%s)", REPO_ROOT)
        threading.Thread(target=self._repair_async, daemon=True).start()
        self.wake.start()
        threading.Thread(target=self._poll_loop, daemon=True).start()

        menu = pystray.Menu(
            pystray.MenuItem("Open Ultron HUD", self._on_open_hud, default=True),
            pystray.MenuItem(
                lambda item: self.services.status_line(),
                None,
                enabled=False,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda item: (
                    "Voice Wake ('charge the Ultron'): ON"
                    if self.wake.enabled.is_set()
                    else "Voice Wake ('charge the Ultron'): OFF"
                ),
                self._on_toggle_wake,
            ),
            pystray.MenuItem("Test Wake Response", self._on_test_wake),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Start / Repair Services", self._on_repair),
            pystray.MenuItem("Restart Backend & UI", self._on_restart),
            pystray.MenuItem("Open Logs Folder", self._on_open_logs),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit Menu App (Keep Servers)", self._on_quit_keep),
            pystray.MenuItem("Quit Everything (Stop Servers)", self._on_quit_all),
        )
        self._icon = pystray.Icon("ultron", _make_icon("starting"), "Ultron", menu)
        self._icon.run()


def _acquire_single_instance():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_FILE, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def main() -> None:
    if sys.platform != "darwin":
        raise SystemExit("ultron_mac is for macOS only.")
    lock = _acquire_single_instance()
    if lock is None:
        log.info("Another UltronMacApp instance is running; opening HUD")
        open_hud()
        return
    try:
        UltronMacApp().run()
    finally:
        try:
            lock.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
