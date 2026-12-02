from __future__ import annotations

import ast
import os
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "aether"


def python_files() -> list[Path]:
    return sorted(SRC.rglob("*.py"))


def test_no_source_module_imports_test_code() -> None:
    offenders: list[str] = []
    for path in python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                head = name.split(".")[0]
                if head in {"tests", "fakes", "software_vault", "reference_wire", "pytest"}:
                    offenders.append(f"{path.relative_to(ROOT)} imports {name}")
    assert offenders == []


def test_no_test_double_or_fixtures_are_packaged() -> None:
    assert not list(SRC.rglob("software_vault.py"))
    assert not list(SRC.rglob("reference_wire.py"))
    assert not list(SRC.rglob("vectors"))
    assert not list(SRC.rglob("*.json")) or all(
        path.name in {"policy.v1.json", "use_cases.v1.json"} for path in SRC.rglob("*.json")
    )


def test_no_software_vault_switch_in_source() -> None:
    needles = ("AETHER_VAULT_FAKE", "AETHER_VAULT_SOFTWARE", "AETHER_TEST_VAULT", "SoftwareVault")
    offenders = [
        f"{path.relative_to(ROOT)}: {needle}"
        for path in python_files()
        for needle in needles
        if needle in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_vault_package_is_the_only_wire_definition() -> None:
    # The schema must not grow a second copy of the constants in tests or scripts.
    duplicates = [
        path.relative_to(ROOT)
        for path in ROOT.rglob("schema.py")
        if path.is_file() and "src/aether/vault" not in path.as_posix() and ".git" not in path.parts
    ]
    assert duplicates == []


def test_release_apk_carries_the_panel_and_no_test_code() -> None:
    apk = os.environ.get("AETHER_TEST_ANDROID_APK", "")
    if not apk or not Path(apk).is_file():
        pytest.skip("set AETHER_TEST_ANDROID_APK to a built release APK")
    with zipfile.ZipFile(apk) as bundle:
        names = bundle.namelist()
        assert "assets/index.html" in names
        assert "assets/origin.js" in names
        assert "assets/theme.js" in names
        for name in ("policy.v1.json", "use_cases.v1.json"):
            assert bundle.read(f"assets/{name}") == (SRC / "vault" / name).read_bytes()
        panel = [
            name for name in names if name.startswith("assets/index-") and name.endswith(".js")
        ]
        assert panel
        assert not [
            name
            for name in names
            if "vectors" in name or name.endswith((".jks", ".p12", ".keystore"))
        ]
        bundle_bytes = bundle.read(panel[0])
    for needle in (b"aether_token", b"x-aether-token", b"apis.google.com", b"gsi/client"):
        assert needle not in bundle_bytes


def test_release_firebase_messaging_has_no_logcat_calls() -> None:
    from shutil import which
    from subprocess import PIPE, Popen

    apk = Path(os.environ.get("AETHER_TEST_ANDROID_APK", ""))
    if not apk.is_file():
        pytest.skip("set AETHER_TEST_ANDROID_APK to a built release APK")
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    dexdump = which("dexdump") or (Path(sdk) / "build-tools/35.0.0/dexdump" if sdk else None)
    if dexdump is None or not Path(dexdump).is_file():
        pytest.skip("set ANDROID_HOME to an SDK with build-tools 35.0.0")
    firebase_classes = set()
    log_callers = set()
    current = ""
    with Popen([dexdump, "-d", apk], stdout=PIPE, text=True, errors="replace") as process:
        assert process.stdout is not None
        for line in process.stdout:
            if line.startswith("  Class descriptor"):
                current = line.split("'")[1]
                if current.startswith("Lcom/google/firebase/messaging/"):
                    firebase_classes.add(current)
            elif current in firebase_classes and "invoke-" in line and "Landroid/util/Log;" in line:
                log_callers.add(current)
        assert process.wait() == 0
    assert "Lcom/google/firebase/messaging/TopicsSubscriber;" in firebase_classes
    assert not log_callers
