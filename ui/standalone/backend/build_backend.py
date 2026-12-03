#!/usr/bin/env python3
"""Build the self-contained Kriya backend that ships INSIDE Kriya.app (owner GO 2026-12-03: "a standalone Kriya app ... without Python, backend-path or
JSON-file management"). Build-time only (run with the repository's .venv python); the result needs no Homebrew Python, developer virtualenv or checkout.

    build_backend.py --python-archive FILE --python-metadata-archive FILE --wheel FILE --wheelhouse DIR --out DIR

Every input is pinned by ui/standalone/backend/runtime.lock.json and refused if its bytes differ:
  * the relocatable CPython (python-build-standalone install_only archive) and its full archive (read only for PYTHON.json and the license texts);
  * the Kriya wheel (the accepted backend build: its commit/tree are checked against what the installed backend reports);
  * the hashed lock tests/certification/requirements.release.hashes.txt, installed WHOLE (the package set of every accepted backend venv), each file
    downloaded with ``pip download --require-hashes`` (a file is kept only when its sha256 is in the lock) and installed with ``--no-index --require-hashes``;
    the wheel's runtime closure is checked against it.

Output DIR (must not exist) is the directory mac-app.mjs copies to Kriya.app/Contents/Resources/kriya-backend:
  python/                 the interpreter with the backend installed in its own site-packages; bytecode precompiled (unchecked-hash), so nothing is
                          written at runtime; every build-machine console script removed
  python/bin/kriya        the ONE launcher (relocatable, isolated: -I -B)
  licenses/python/        python-build-standalone license texts; THIRD_PARTY.json the license metadata of every installed distribution
  BACKEND_MANIFEST.json   identity (Kriya commit/tree, wheel/lock/runtime digests) and the sha256 of EVERY file (symlinks by target): the host
                          verifies the bundle against it before it runs anything (ui/standalone/src/main/bundled_backend.ts)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from email.parser import Parser
from typing import Dict, List, Set

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import certification_python_wheels as cpw  # noqa: E402 - the hashed-lock tooling of PRD-034, after sys.path

MANIFEST_SCHEMA = 1
MANIFEST_NAME = "BACKEND_MANIFEST.json"
LAUNCHER = """#!/bin/sh
# Kriya backend launcher, bundled in Kriya.app (ui/standalone/backend/build_backend.py). Relocatable: it resolves its own directory. Isolated: -I (no PYTHON*
# environment, no user site-packages, no working directory on sys.path) and -B (never writes bytecode into the signed bundle). exec: the desktop's signals
# (quit, cancel) reach Python itself, never an intermediate shell.
here=$(cd -- "$(dirname -- "$0")" && pwd -P) || exit 70
exec "$here/python3.14" -I -B -c 'import sys; sys.argv[:2] = [sys.argv[1]]; from kriya.cli import main; sys.exit(main())' "$here/kriya" "$@"
"""


def fail(message: str) -> None:
    sys.exit(f"build_backend: REFUSED: {message}")


def sha256(path: str) -> str:
    return cpw.sha256_file(path)


def pinned(path: str, expected: str, what: str) -> None:
    actual = sha256(path)
    if actual != expected:
        fail(f"{what} {path} has sha256 {actual}, the lock pins {expected}")


def run(argv: List[str], **kwargs) -> str:
    done = subprocess.run(argv, check=False, capture_output=True, text=True, **kwargs)
    if done.returncode != 0:
        fail(f"{' '.join(argv)} exited {done.returncode}:\n{done.stdout}\n{done.stderr}")
    return done.stdout


def safe_extract(archive: str, dest: str, members: List[str] | None = None) -> None:
    """tarfile's 'data' filter: no absolute paths, no escaping links, no device files (the archive is a downloaded, untrusted input until verified)."""
    mode = "r:gz" if archive.endswith(".gz") else "r:"
    if archive.endswith(".zst"):
        # The full archive is zstd; the system tar reads it. Only the named members are extracted.
        run(["/usr/bin/tar", "-xf", archive, "-C", dest, *(members or [])])
        return
    with tarfile.open(archive, mode) as tar:
        tar.extractall(dest, filter="data")


def wheel_requires(wheel: str) -> List[str]:
    with zipfile.ZipFile(wheel) as archive:
        meta = [n for n in archive.namelist() if n.count("/") == 1 and n.endswith(".dist-info/METADATA")]
        message = Parser().parsestr(archive.read(meta[0]).decode("utf-8"))
    return message.get_all("Requires-Dist") or []


def runtime_closure(kriya_wheel: str, hashed: Dict[str, tuple], wheelhouse: str) -> Set[str]:
    """The normalized names the Kriya wheel needs at runtime: its Requires-Dist (extras off) and theirs, transitively, each resolved to the locked pin."""
    from packaging.requirements import Requirement  # noqa: PLC0415 - build-time only

    files = {cpw._project_of(name): os.path.join(wheelhouse, name) for name in os.listdir(wheelhouse) if name.endswith(".whl")}  # noqa: SLF001
    needed: Set[str] = set()
    pending = list(wheel_requires(kriya_wheel))
    while pending:
        requirement = Requirement(pending.pop())
        if requirement.marker is not None and not requirement.marker.evaluate({"extra": ""}):
            continue
        name = cpw.normalize(requirement.name)
        if name in needed:
            continue
        if name not in hashed:
            fail(f"the runtime needs {requirement}, which the hashed lock does not contain")
        if not requirement.specifier.contains(hashed[name][0], prereleases=True):
            fail(f"the runtime needs {requirement}; the lock pins {hashed[name][0]}")
        if name not in files:
            fail(f"no wheel for {name}=={hashed[name][0]} in {wheelhouse}")
        needed.add(name)
        pending.extend(wheel_requires(files[name]))
    return needed


def license_inventory(site_packages: str) -> List[Dict[str, object]]:
    rows = []
    for entry in sorted(os.listdir(site_packages)):
        if not entry.endswith(".dist-info"):
            continue
        meta_path = os.path.join(site_packages, entry, "METADATA")
        message = Parser().parsestr(open(meta_path, encoding="utf-8").read())
        classifiers = [c for c in message.get_all("Classifier") or [] if c.startswith("License ::")]
        license_text = (message.get("License") or "").strip()
        files = []
        for base, _dirs, names in os.walk(os.path.join(site_packages, entry)):
            files += [os.path.relpath(os.path.join(base, n), site_packages) for n in names if any(k in n.upper() for k in ("LICEN", "COPYING", "NOTICE"))]
        rows.append({"name": message.get("Name"), "version": message.get("Version"), "license_expression": message.get("License-Expression"),
                     "license": license_text.splitlines()[0][:200] if license_text else None, "classifiers": classifiers, "license_files": sorted(files)})
    return rows


def file_manifest(root: str) -> Dict[str, Dict[str, str]]:
    files: Dict[str, Dict[str, str]] = {}
    for base, dirs, names in os.walk(root):
        dirs.sort()
        for name in sorted(names) + [d for d in dirs if os.path.islink(os.path.join(base, d))]:
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root)
            if rel == MANIFEST_NAME:
                continue
            if os.path.islink(full):
                target = os.readlink(full)
                if os.path.isabs(target) or os.path.normpath(os.path.join(os.path.dirname(rel), target)).startswith(".."):
                    fail(f"symlink {rel} -> {target} leaves the bundle")
                files[rel] = {"symlink": target}
            elif os.path.isfile(full):
                files[rel] = {"sha256": sha256(full)}
            else:
                fail(f"{rel} is neither a file nor a symlink")
    return files


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for flag in ("--python-archive", "--python-metadata-archive", "--wheel", "--wheelhouse", "--out"):
        parser.add_argument(flag, required=True)
    args = parser.parse_args()
    lock = json.load(open(os.path.join(HERE, "runtime.lock.json"), encoding="utf-8"))
    out = os.path.abspath(args.out)
    if os.path.exists(out):
        fail(f"{out} already exists (a build never overwrites)")
    pinned(args.python_archive, lock["python"]["sha256"], "python archive")
    pinned(args.python_metadata_archive, lock["python"]["metadata_sha256"], "python metadata archive")
    pinned(args.wheel, lock["kriya_wheel"]["sha256"], "Kriya wheel")
    hashed_path = os.path.join(ROOT, lock["requirements"]["file"])
    pinned(hashed_path, lock["requirements"]["sha256"], "hashed lock")
    hashed = cpw.parse_hashed(open(hashed_path, encoding="utf-8").read())

    os.makedirs(out)
    safe_extract(args.python_archive, out)
    python_dir = os.path.join(out, "python")
    python = os.path.join(python_dir, "bin", "python3.14")
    reported = run([python, "-I", "-c", "import platform, sys; print(platform.python_version(), platform.machine(), sys.prefix)"]).split()
    if reported[:2] != [lock["python"]["version"], "arm64"]:
        fail(f"the extracted interpreter reports {reported}, expected {lock['python']['version']} arm64")
    bin_before = set(os.listdir(os.path.join(python_dir, "bin")))

    # Dependencies: download (hash-verified) every locked file for THIS interpreter and platform into the wheelhouse, compute the runtime closure, install it.
    wheelhouse = os.path.abspath(args.wheelhouse)
    os.makedirs(wheelhouse, exist_ok=True)
    run([python, "-I", "-m", "pip", "download", "--disable-pip-version-check", "--require-hashes", "--no-deps", "--only-binary", ":all:",
         "-r", hashed_path, "-d", wheelhouse])
    problems = [p for p in cpw.verify(hashed_path, wheelhouse) if not p.startswith("no file for")]
    if problems:
        fail("wheelhouse does not match the hashed lock:\n" + "\n".join(problems))
    # The WHOLE lock, exactly as every accepted backend venv was built (scripts/verify_release.sh installs requirements.txt with the dev extra): Kriya runs a
    # Python project's tests through its OWN interpreter when the project has none (kriya/tools/validate.py), so pytest and its plugins are part of the
    # backend's behaviour. The runtime closure is still computed: every runtime requirement of the wheel must be satisfied by the lock.
    closure = runtime_closure(args.wheel, hashed, wheelhouse)
    pip = [python, "-I", "-m", "pip", "--disable-pip-version-check", "install", "--no-index", "--no-compile", "--no-deps", "--only-binary", ":all:"]
    run(pip + ["--find-links", wheelhouse, "--require-hashes", "-r", hashed_path])
    run(pip + [args.wheel])
    run([python, "-I", "-m", "pip", "--disable-pip-version-check", "check"])
    site_packages = run([python, "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"]).strip()
    # The build path must not live on: a local-file install records it in direct_url.json.
    for entry in os.listdir(site_packages):
        direct = os.path.join(site_packages, entry, "direct_url.json")
        if entry.endswith(".dist-info") and os.path.exists(direct):
            os.remove(direct)
            record = os.path.join(site_packages, entry, "RECORD")
            lines = [ln for ln in open(record, encoding="utf-8").read().splitlines() if not ln.startswith(f"{entry}/direct_url.json,")]
            open(record, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    # Console scripts pip wrote carry the build machine's absolute interpreter path: remove every one; the bundle has exactly one entry point.
    for name in set(os.listdir(os.path.join(python_dir, "bin"))) - bin_before:
        os.remove(os.path.join(python_dir, "bin", name))
    launcher = os.path.join(python_dir, "bin", "kriya")
    with open(launcher, "w", encoding="utf-8") as handle:
        handle.write(LAUNCHER)
    os.chmod(launcher, 0o755)
    # Bytecode for everything, once, independent of file times (a copy that changes mtimes never makes Python want to rewrite it).
    run([python, "-I", "-m", "compileall", "-q", "-f", "-j", "0", "--invalidation-mode", "unchecked-hash", os.path.join(python_dir, "lib")])

    # Licenses: python-build-standalone's texts and PYTHON.json; every installed distribution's license metadata.
    meta_dir = tempfile.mkdtemp(prefix="kriya-backend-meta-")
    safe_extract(args.python_metadata_archive, meta_dir, ["python/PYTHON.json", "python/licenses"])
    os.makedirs(os.path.join(out, "licenses"))
    shutil.copytree(os.path.join(meta_dir, "python", "licenses"), os.path.join(out, "licenses", "python"))
    shutil.copy2(os.path.join(meta_dir, "python", "PYTHON.json"), os.path.join(out, "licenses", "python", "PYTHON.json"))
    with open(os.path.join(out, "licenses", "THIRD_PARTY.json"), "w", encoding="utf-8") as handle:
        json.dump(license_inventory(site_packages), handle, indent=1)

    version = run([launcher, "--version"], env={"PATH": "/usr/bin:/bin", "HOME": tempfile.mkdtemp(prefix="kriya-backend-home-")}).splitlines()[0]
    expected = f"commit {lock['kriya_wheel']['commit']}, tree {lock['kriya_wheel']['tree']}"
    if expected not in version:
        fail(f"the installed backend reports {version!r}, expected {expected!r}")
    files = file_manifest(out)
    listing = "\n".join(f"{path}\t{json.dumps(entry, sort_keys=True)}" for path, entry in sorted(files.items()))
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "kriya": {"version_line": version, "commit": lock["kriya_wheel"]["commit"], "tree": lock["kriya_wheel"]["tree"], "wheel_sha256": lock["kriya_wheel"]["sha256"]},
        "python": {"version": lock["python"]["version"], "release": lock["python"]["release"], "archive_sha256": lock["python"]["sha256"]},
        "requirements_sha256": lock["requirements"]["sha256"],
        "runtime_lock_sha256": sha256(os.path.join(HERE, "runtime.lock.json")),
        "distributions": sorted(f"{n}=={v}" for n, (v, _h) in hashed.items()),
        "runtime_closure": sorted(closure),
        "launcher": "python/bin/kriya",
        "files_sha256": hashlib.sha256(listing.encode("utf-8")).hexdigest(),
        "files": files,
    }
    with open(os.path.join(out, MANIFEST_NAME), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=1, sort_keys=True)
    print(json.dumps({"out": out, "version": version, "files": len(files), "files_sha256": manifest["files_sha256"],
                      "manifest_sha256": sha256(os.path.join(out, MANIFEST_NAME)), "distributions": manifest["distributions"]}, indent=1))


if __name__ == "__main__":
    main()
