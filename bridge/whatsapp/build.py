"""Native WhatsApp wheel payload. Compile only from the locked, vendored sources."""

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface
from packaging.tags import platform_tags

VERSION = "go1.27.5"
CHECKSUMS = {
    "darwin-amd64": "830cfc7aa9cac957f03908131bee2a0e0e5d5b22f1596e2b5dcdd8740e1ee597",
    "darwin-arm64": "fc3e42ad253316ca380b8c79650e5949a2070035240bcba14020400eef19d2b0",
    "linux-amd64": "174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91",
    "linux-arm64": "6646f0fca41f88090aef3ebbfc2b93a80b33c329f16f8a140302809eea0ebbdb",
    "windows-amd64": "d32fac0b088b92c35df5c230fd5e8a71f3b68c5196c5c53dd349cbcb989e1847",
    "windows-arm64": "b7e41817ec8dac63a69df507c489b0ea4d958e7fd14fd16e2cf3656b14abf2ef",
}


def target_platform():
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{arch}"


def compiler(tmp, env):
    target = target_platform()
    system = platform.system().lower()
    checksum = CHECKSUMS[target]
    go = shutil.which("go")
    if go and subprocess.check_output([go, "version"], env=env, text=True).split()[2] == VERSION:
        return go
    extension = ".zip" if system == "windows" else ".tar.gz"
    archive = tmp / (VERSION + "." + target + extension)
    with (
        urllib.request.urlopen("https://go.dev/dl/" + archive.name, timeout=60) as response,
        archive.open("wb") as file,
    ):
        shutil.copyfileobj(response, file)
    with archive.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != checksum:
            raise ValueError("Compiler checksum mismatch")
    if system == "windows":
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(tmp)
        return tmp / "go/bin/go.exe"
    with tarfile.open(archive) as bundle:
        bundle.extractall(tmp, filter="data")
    return tmp / "go/bin/go"


def build(root, tmp):
    env = dict(
        os.environ,
        CGO_ENABLED="0",
        GOMAXPROCS="2",
        GOTOOLCHAIN="local",
        GOWORK="off",
        GOENV="off",
        GOFLAGS="",
        GOOS="",
        GOARCH="",
    )
    env.pop("GOROOT", None)
    go = compiler(tmp, env)
    source = tmp / "source"
    source.mkdir()
    module = root / "bridge/whatsapp"
    for path in [
        *module.glob("*.go"),
        module / "go.mod",
        module / "go.sum",
        module / "build.py",
        module / "NOTICE.md",
        root / "LICENSE",
    ]:
        shutil.copyfile(path, source / path.name)

    def run(*args):
        subprocess.run([go, *args], cwd=source, env=env, check=True, timeout=300)

    run("mod", "download")
    run("mod", "verify")
    run("mod", "vendor")
    if any((source / f).read_bytes() != (module / f).read_bytes() for f in ("go.mod", "go.sum")):
        raise ValueError("Go dependency lock changed")
    binary = tmp / ("whatsapp-bridge.exe" if sys.platform == "win32" else "whatsapp-bridge")
    run("build", "-mod=vendor", "-buildvcs=false", "-trimpath", "-ldflags=-s -w", "-o", binary, ".")
    goroot = subprocess.check_output([go, "env", "GOROOT"], env=env, text=True).strip()
    shutil.copyfile(Path(goroot) / "LICENSE", source / "GO-LICENSE")
    archive = tmp / "whatsapp-source.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                entry = zipfile.ZipInfo(path.relative_to(source).as_posix())
                bundle.writestr(entry, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
    return binary, archive, source / "NOTICE.md"


class BridgeHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if target_platform() not in CHECKSUMS:
            self.app.display_warning("WhatsApp is unavailable on this platform.")
            return
        self.temp = tempfile.TemporaryDirectory()
        try:
            files = build(Path(self.root), Path(self.temp.name))
        except Exception:
            self.temp.cleanup()
            raise
        build_data["pure_python"] = False
        build_data["tag"] = f"py3-none-{next(platform_tags())}"
        include = "force_include_editable" if version == "editable" else "force_include"
        for path in files:
            build_data[include][str(path)] = "aether/connectors/whatsapp/" + path.name

    def finalize(self, version, build_data, artifact_path):
        if hasattr(self, "temp"):
            self.temp.cleanup()
