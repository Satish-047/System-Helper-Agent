"""Fetch the Python that ships inside the Windows build.

The Windows installer cannot use the local virtual environment, so this
downloads python.org's embeddable package for 64-bit Windows into
runtime/win-python and installs the backend's one dependency, requests,
as Windows wheels. It runs on macOS, Linux, or Windows.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

VERSION = "3.15.2"
PACKAGES = ["requests"]

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "runtime" / "win-python"
URL = f"https://www.python.org/ftp/python/{VERSION}/python-{VERSION}-embed-amd64.zip"


def main() -> int:
    major, minor = VERSION.split(".")[:2]
    if TARGET.exists():
        shutil.rmtree(TARGET)
    TARGET.mkdir(parents=True)

    print(f"Downloading {URL}")
    with urllib.request.urlopen(URL, timeout=120) as response:
        archive = zipfile.ZipFile(io.BytesIO(response.read()))
    archive.extractall(TARGET)

    site_packages = TARGET / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    subprocess.run(
        [
            sys.executable, "-m", "pip", "install",
            "--target", str(site_packages),
            "--platform", "win_amd64",
            "--python-version", f"{major}.{minor}",
            "--implementation", "cp",
            "--only-binary=:all:",
            "--no-compile",
            *PACKAGES,
        ],
        check=True,
    )

    # The ._pth file is the whole import path for this Python. Add the
    # installed packages to it.
    pth = TARGET / f"python{major}{minor}._pth"
    if not pth.is_file():
        raise SystemExit(f"{pth.name} is missing from the embeddable package")
    pth.write_text(f"python{major}{minor}.zip\n.\nLib\\site-packages\n", encoding="utf-8")

    print(f"Windows Python {VERSION} is ready in {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
