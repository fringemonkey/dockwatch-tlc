"""Build and smoke-test the Windows beta from a project virtual environment."""

import hashlib
import importlib.metadata as md
from pathlib import Path
import subprocess
import sys
import zipfile
from app import logo

root = Path(__file__).resolve().parent
name = "Dockwatch-TLC"


def run(*args):
    subprocess.run(args, cwd=root, check=True, timeout=240)


run(sys.executable, "-m", "unittest", "-v")
logo().save(root / "app.ico")
run(
    sys.executable,
    "-m",
    "PyInstaller",
    "--clean",
    "--noconfirm",
    "--log-level",
    "WARN",
    "--windowed",
    "--onefile",
    "--name",
    name,
    "--icon",
    "app.ico",
    "--hidden-import",
    "pystray._win32",
    "app.py",
)
out = root / "dist"
exe = out / (name + ".exe")
run(exe, "--self-test")
bundle = out / (name + "-0.1.0-beta10-win64.zip")
with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as z:
    for f in [exe, root / "README.md", root / "LICENSE"]:
        z.write(f, f.name)
    for pkg in ["pillow", "pystray", "six", "pyinstaller"]:
        d = md.distribution(pkg)
        for f in d.files:
            if ".dist-info" in str(f) and f.name.lower().startswith(
                ("license", "copying")
            ):
                z.write(d.locate_file(f), "licenses/" + pkg + "-" + f.name)
    base = Path(sys.base_prefix)
    z.write(base / "LICENSE.txt", "licenses/Python.txt")
    z.write(root / "third_party" / "tcl-license.txt", "licenses/tcl8.6.txt")
    for dep in ["tk8.6"]:
        z.write(base / "tcl" / dep / "license.terms", "licenses/" + dep + ".txt")
    z.writestr(
        "SHA256.txt",
        hashlib.sha256(exe.read_bytes()).hexdigest() + "  " + exe.name + "\n",
    )
print(bundle, hashlib.sha256(bundle.read_bytes()).hexdigest())
