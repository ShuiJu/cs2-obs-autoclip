"""Build the Windows release locally or in GitHub Actions."""

import hashlib
import platform
import subprocess
import sys
import tomllib
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NSIS_URL = "https://downloads.sourceforge.net/project/nsis/NSIS%203/3.11/nsis-3.11.zip"
NSIS_SHA256 = "c7d27f780ddb6cffb4730138cd1591e841f4b7edb155856901cdf5f214394fa1"


def compiler() -> Path:
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    archive = build / "nsis-3.11.zip"
    if not archive.exists():
        with urllib.request.urlopen(NSIS_URL, timeout=60) as response:
            archive.write_bytes(response.read())
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != NSIS_SHA256:
            raise SystemExit(f"Invalid NSIS download. Check or remove {archive} before rebuilding.")
    with zipfile.ZipFile(archive) as source:
        source.extractall(build)
    return build / "nsis-3.11" / "makensis.exe"


def main() -> None:
    if sys.platform != "win32" or platform.machine() != "AMD64" or sys.maxsize <= 2**32:
        raise SystemExit("Use Windows x64 with 64-bit Python.")
    with (ROOT / "pyproject.toml").open("rb") as stream:
        version = tomllib.load(stream)["project"]["version"]
    makensis = compiler()
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "packaging/AutoClip.spec"],
                   cwd=ROOT, check=True)
    subprocess.run([makensis, "/INPUTCHARSET", "UTF8", f"/DVERSION={version}", "packaging/AutoClip.nsi"],
                   cwd=ROOT, check=True)
    installer = ROOT / "dist" / f"CS2-OBS-AutoClip-{version}-windows-x64-Setup.exe"
    with installer.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    installer.with_suffix(".exe.sha256").write_text(f"{digest}  {installer.name}\n", encoding="ascii")
    print(installer)


if __name__ == "__main__":
    main()
