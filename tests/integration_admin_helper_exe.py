"""End-to-end test for the built executable's `--admin-helper` path.

Run as:  python integration_admin_helper_exe.py <path-to-DirtForever[.exe]>

This is the test that would have caught the Win11 (and silent Win10) bug:
the prior elevation flow re-launched DirtForever.exe with a `.py` helper
path as argv, and the PyInstaller bootloader silently ignored it — the
elevated child opened a second GUI instead of writing hosts. By driving
the *built* binary (not a source-mode subprocess) we exercise the real
bootloader path that ships to users.

Driven directly (not through pytest) so it can run from a CI step with
minimal setup. Exits non-zero on any failure.
"""
from __future__ import annotations

import hashlib
import os
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path


REDIRECT_DOMAINS = [
    "prod.egonet.codemasters.com",
    "qa.egonet.codemasters.com",
    "terms.codemasters.com",
    "aurora.codemasters.local",
]


def _run(exe: Path, op: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(exe), "--admin-helper", op],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _sha1(pem: bytes) -> str:
    return hashlib.sha1(ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))).hexdigest()


def _root_store() -> set[str]:
    """SHA-1 thumbprints in LocalMachine\\Root, read with certutil so the
    check does not depend on the crypt32 code it is checking."""
    out = subprocess.run(
        ["certutil", "-store", "Root"], capture_output=True, text=True, timeout=60,
    ).stdout
    return {
        line.split(":", 1)[1].replace(" ", "").strip().lower()
        for line in out.splitlines() if "(sha1):" in line
    }


def _check_windows_cert_trust(exe: Path, env: dict[str, str]) -> list[str]:
    """Drive the cert through the real LocalMachine\\Root store. Needs admin,
    which GitHub's windows runners have. Returns the failed expectations.

    Run on a PC with DirtForever installed, this also drops that install's cert
    from the store; its next START adds it back.
    """
    # The paths are read from the environment at import time.
    os.environ.update(env)
    root = Path(__file__).resolve().parent.parent
    sys.path[:0] = [str(root), str(root / "tests")]
    import dirtforever as df
    from legacy_cert import write_legacy_cert

    failures: list[str] = []

    def expect(ok: bool, what: str) -> None:
        print(f"[integration] {'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            failures.append(what)

    others = _root_store()
    expect(len(others) > 0, "the Root store can be read with certutil")

    # An upgrade from v1.9.15: its CA is trusted and its files are on disk.
    write_legacy_cert(df.CERT_PATH, df.KEY_PATH)
    legacy = _sha1(df.CERT_PATH.read_bytes())
    subprocess.run(["certutil", "-addstore", "Root", str(df.CERT_PATH)],
                   check=True, capture_output=True, timeout=60)
    expect(legacy in _root_store(), "legacy CA is trusted before the upgrade")
    expect(df.cert_trusted(), "cert_trusted() sees the cert on disk")

    df.generate_cert()
    current = _sha1(df.CERT_PATH.read_bytes())
    expect(not df.cert_trusted(), "cert_trusted() is False for the new cert before START")
    rc = _run(exe, "start", env).returncode
    store = _root_store()
    expect(rc == df.ADMIN_HELPER_OK, f"start exits 0 (got {rc})")
    expect(current in store, "start trusts the new cert")
    expect(df.cert_trusted(), "cert_trusted() is True after START")
    expect(legacy not in store, "start removes the legacy CA")
    expect(others <= store, "start leaves every other root cert alone")

    rc = _run(exe, "stop", env).returncode
    expect(rc == df.ADMIN_HELPER_OK and current in _root_store(), "stop keeps the cert")

    rc = _run(exe, "uninstall", env).returncode
    store = _root_store()
    expect(rc == df.ADMIN_HELPER_OK, f"uninstall exits 0 (got {rc})")
    expect(current not in store, "uninstall removes the cert")
    expect(others <= store, "uninstall leaves every other root cert alone")

    # A CA on disk must not make it into the store, whoever put it there.
    write_legacy_cert(df.CERT_PATH, df.KEY_PATH)
    rc = _run(exe, "start", env).returncode
    expect(rc == df.ADMIN_HELPER_CERT_FAILED, f"start reports a CA cert as failed (got {rc})")
    expect(_sha1(df.CERT_PATH.read_bytes()) not in _root_store(), "start refuses to trust a CA")

    _run(exe, "uninstall", env)
    return failures


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <path-to-built-binary>", file=sys.stderr)
        return 2

    exe = Path(sys.argv[1]).resolve()
    if not exe.is_file():
        print(f"built binary not found: {exe}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        hosts = tmp / "hosts"
        hosts.write_text(
            "127.0.0.1 localhost\n"
            "::1 localhost\n"
            "127.0.1.1 ci-runner\n",
            encoding="utf-8",
        )
        cfg = tmp / "cfg"
        cfg.mkdir()

        env = {
            **os.environ,
            "DIRTFOREVER_HOSTS_FILE": str(hosts),
            "XDG_CONFIG_HOME": str(cfg),
            "APPDATA": str(cfg),
        }

        print(f"[integration] start: {exe} --admin-helper start")
        result = _run(exe, "start", env)
        print(f"  exit={result.returncode}")
        if result.stdout:
            print(f"  stdout: {result.stdout.strip()}")
        if result.stderr:
            print(f"  stderr: {result.stderr.strip()}")
        if result.returncode != 0:
            print("FAIL: --admin-helper start exited non-zero", file=sys.stderr)
            return 1

        content = hosts.read_text(encoding="utf-8")
        print(f"[integration] hosts after start:\n{content}")
        if "# BEGIN DIRTFOREVER" not in content:
            print("FAIL: BEGIN marker missing — bootloader probably ignored argv", file=sys.stderr)
            return 1
        if "# END DIRTFOREVER" not in content:
            print("FAIL: END marker missing", file=sys.stderr)
            return 1
        for domain in REDIRECT_DOMAINS:
            if domain not in content:
                print(f"FAIL: missing redirect domain {domain}", file=sys.stderr)
                return 1
        if "127.0.0.1 localhost" not in content:
            print("FAIL: original hosts entries were clobbered", file=sys.stderr)
            return 1

        print(f"[integration] stop: {exe} --admin-helper stop")
        result = _run(exe, "stop", env)
        print(f"  exit={result.returncode}")
        if result.returncode != 0:
            print("FAIL: --admin-helper stop exited non-zero", file=sys.stderr)
            return 1

        content = hosts.read_text(encoding="utf-8")
        if "BEGIN DIRTFOREVER" in content:
            print("FAIL: BEGIN marker still present after stop", file=sys.stderr)
            return 1
        if "127.0.0.1 localhost" not in content:
            print("FAIL: original hosts entries lost during stop", file=sys.stderr)
            return 1

        if sys.platform == "win32":
            failures = _check_windows_cert_trust(exe, env)
            if failures:
                print("FAIL: " + "; ".join(failures), file=sys.stderr)
                return 1

    print("OK: built binary correctly handles --admin-helper start/stop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
