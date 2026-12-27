"""Verify the current installer and exercise the installed daemon in a private directory."""

import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

from websockets.sync.server import serve

from build_installer import APP, ROOT

sys.path.insert(0, str(ROOT / "src"))
from autoclip.config import load_config
from autoclip.daemon_control import DaemonControl
from autoclip.diagnostics import installation


def verify_installer() -> Path:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    installer = ROOT / "dist" / f"{APP}-{version}-windows-x64-Setup.exe"
    with installer.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if installer.with_suffix(".exe.sha256").read_text(encoding="ascii").strip() != f"{digest}  {installer.name}":
        raise SystemExit("Installer checksum or filename mismatch")
    print(f"Verified {installer.name} SHA-256 {digest}", flush=True)
    return installer


def exercise(exe: Path, root: Path, env: dict[str, str]) -> None:
    config = root / "settings.toml"
    cfg = root / "game/csgo/cfg"
    cfg.mkdir(parents=True)
    raw = root / "recordings/fixture.mkv"
    raw.parent.mkdir()
    ready = threading.Event()
    saves = []

    def obs(ws):
        def send(op, **data):
            ws.send(json.dumps({"op": op, "d": data}))

        send(0, rpcVersion=1)
        if json.loads(ws.recv(timeout=10))["op"] != 1:
            raise ValueError("Missing OBS Identify")
        send(2, negotiatedRpcVersion=1)
        for message in ws:
            request = json.loads(message)["d"]
            kind = request["requestType"]
            send(7, requestType=kind, requestId=request["requestId"], requestStatus={"result": True, "code": 100},
                 responseData={"outputActive": True} if kind == "GetReplayBufferStatus" else {})
            if kind == "GetReplayBufferStatus":
                ready.set()
            if kind == "SaveReplayBuffer":
                saves.append(kind)
                raw.write_bytes(b"untrimmed smoke fixture")
                send(5, eventType="ReplayBufferSaved", eventData={"savedReplayPath": str(raw)})

    def run(command, *args):
        subprocess.run([exe, command, "--config", config, *args], env=env, cwd=root, check=True, timeout=20)

    with serve(obs, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config.write_text(f"[gsi]\nport={port}\n[obs]\nport={server.socket.getsockname()[1]}\n"
                          "[output]\noutput_dir='clips'\ntrim_mode='none'\n"
                          "[system]\ncs2_process_name='autoclip-smoke-game.exe'\n", encoding="utf-8")
        run("install-gsi", "--cs2-cfg-dir", cfg)
        options = load_config(config)
        if installation(cfg, options.gsi) != "correct":
            raise RuntimeError("Frozen GSI template failed validation")
        control = DaemonControl(options, config)
        with subprocess.Popen([exe, "run", "--config", config, "--log-file", root / "app.log"],
                              cwd=root, env=env) as process:
            try:
                if not ready.wait(15):
                    raise RuntimeError("Frozen OBS connection failed")
                # Sending the initial OBS reply precedes the client consuming it.
                deadline = time.monotonic() + 5
                while True:
                    status = control.inspect()
                    if not status.online or status.status["pid"] != process.pid:
                        raise RuntimeError(f"Frozen daemon failed identity check ({status.state})")
                    if status.status["ready"]:
                        break
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Frozen daemon did not become ready")
                    time.sleep(0.05)
                run("simulate")
                if control.inspect().status["gsi_packets"]:
                    raise RuntimeError("Dry run sent GSI packets")
                run("simulate", "--e2e")
                control.stop_service()
                if process.wait(timeout=5):
                    raise RuntimeError("Frozen daemon exited unsuccessfully")
            finally:
                if process.poll() is None:
                    process.kill()  # Only this smoke test's own child handle.
        run("uninstall-gsi", "--cs2-cfg-dir", cfg)
        if installation(cfg, options.gsi) != "missing":
            raise RuntimeError("Frozen GSI cleanup failed")
    thread.join(timeout=5)
    clips = list((root / "clips").glob("*_4K_2HS.mkv"))
    if len(saves) != 1 or len(clips) != 1 or clips[0].read_bytes() != raw.read_bytes():
        raise RuntimeError("Expected one shared, untrimmed 4K replay")
    print("Frozen daemon, GSI, simulated OBS, one archive and graceful exit verified", flush=True)


def main() -> None:
    installer = verify_installer()
    with tempfile.TemporaryDirectory(prefix="install-", dir=ROOT / "build") as directory:
        root = Path(directory)
        target = root / "Private install"
        exe = target / f"{APP}.exe"
        env = dict(os.environ, APPDATA=directory, LOCALAPPDATA=directory, TEMP=directory, TMP=directory,
                   PYTHONPATH="", NO_PROXY="127.0.0.1,localhost")
        env.pop("OBS_WEBSOCKET_PASSWORD", None)
        # NSIS requires /D to be last and unquoted, even when the path contains spaces.
        command = subprocess.list2cmdline([str(installer), "/S", "/NOINTEGRATION"]) + f" /D={target}"
        subprocess.run(command, env=env, cwd=root, check=True, timeout=60)
        if not exe.is_file() or not (target / "_internal").is_dir():
            raise RuntimeError("Private installation missing")
        try:
            exercise(exe, root, env)
            subprocess.run(command, env=env, cwd=root, check=True, timeout=60)
            subprocess.run([exe, "simulate", "--config", root / "settings.toml"],
                           env=env, cwd=root, check=True, timeout=20)
        finally:
            # NSIS relaunches the uninstaller from a temporary copy.
            subprocess.run([target / "Uninstall.exe", "/S"], env=env, cwd=root, check=True, timeout=30)
            deadline = time.monotonic() + 30
            while target.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            if target.exists():
                raise RuntimeError("Uninstaller left application files behind")
        for path in ("settings.toml", "recordings/fixture.mkv", "clips/highlights.jsonl"):
            if not (root / path).is_file():
                raise RuntimeError(f"Missing user data after uninstall: {path}")
    print("Isolated install, upgrade, uninstall and data preservation verified")


if __name__ == "__main__":
    main()
