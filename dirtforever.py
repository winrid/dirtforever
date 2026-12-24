"""DirtForever — DiRT Rally 2.0 community server with GUI.

A tkinter GUI with START / STOP buttons that handles cert generation,
hosts file management, and the game server lifecycle.

PyInstaller compiles this file into a single executable via build_exe.py.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform == "linux"

if IS_WIN:
    import ctypes

DR2_STEAM_APPID = 690790

GAME_DR2 = "dr2"
GAME_DR1 = "dr1"
# In the order the selector shows them.
GAMES = {GAME_DR2: "DiRT Rally 2.0", GAME_DR1: "DiRT Rally (2015)"}

# Cap elevation calls at 5 minutes — if polkit/UAC hangs, surface it as a
# failure in the GUI log instead of leaving the worker thread stuck forever.
ELEVATION_TIMEOUT_SECONDS = 300

UI_FONT = "Segoe UI" if IS_WIN else "DejaVu Sans"
MONO_FONT = "Consolas" if IS_WIN else "DejaVu Sans Mono"
# Wrap width for text inside the Advanced tab cards: the window is 440 wide,
# minus the tab's scrollbar, the card margins and the card padding.
ADV_WRAP = 350

def _read_version() -> str:
    """Read version from VERSION file (bundled or local)."""
    for base in [Path(getattr(sys, "_MEIPASS", "")), Path(__file__).parent]:
        vf = base / "VERSION"
        if vf.is_file():
            return vf.read_text().strip()
    return "dev"

VERSION = _read_version()

# ---------------------------------------------------------------------------
# Resource-path helpers (PyInstaller bundle detection)
# ---------------------------------------------------------------------------

def _bundle_root() -> Path:
    if hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).parent


def _data_dir() -> Path:
    return _bundle_root() / "data"


def _icon_path() -> Optional[Path]:
    """Return the path to the app icon PNG, or None if not found.

    Bundled builds carry it at the bundle root; in dev we fall back to the
    web/static logo so running from source shows the same icon.
    """
    for candidate in (
        _bundle_root() / "logo.png",
        Path(__file__).parent / "web" / "static" / "logo.png",
    ):
        if candidate.is_file():
            return candidate
    return None


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

if IS_WIN:
    APPDATA = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    DIRTFOREVER_DIR = APPDATA / "DirtForever"
    _DEFAULT_HOSTS = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "drivers" / "etc" / "hosts"
    HOSTS_NEWLINE = "\r\n"
else:
    _xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    DIRTFOREVER_DIR = Path(_xdg) / "dirtforever"
    _DEFAULT_HOSTS = Path("/etc/hosts")
    HOSTS_NEWLINE = "\n"

# Env override is honored on all platforms — used by CI integration tests so
# the elevation path can be exercised without touching the real system hosts
# file. Also useful for local dry-run testing.
HOSTS_FILE = Path(os.environ["DIRTFOREVER_HOSTS_FILE"]) if "DIRTFOREVER_HOSTS_FILE" in os.environ else _DEFAULT_HOSTS

CONFIG_PATH = DIRTFOREVER_DIR / "config.json"
CERTS_DIR = DIRTFOREVER_DIR / "certs"
CERT_PATH = CERTS_DIR / "dr2server-cert.pem"
KEY_PATH = CERTS_DIR / "dr2server-key.pem"
LOG_PATH = DIRTFOREVER_DIR / "debug.log"
CAPTURES_DIR = DIRTFOREVER_DIR / "captures"


class _TeeStream:
    """Forward writes to a file and (optionally) the original stream.

    Used to redirect sys.stdout / sys.stderr inside the PyInstaller --windowed
    build, where the original streams are None or point at NUL. The file is
    line-buffered so a crash still leaves us with everything up to the last
    newline.
    """

    def __init__(self, file_obj, original=None):
        self._file = file_obj
        self._original = original

    def write(self, data: str) -> int:
        try:
            if self._original is not None:
                self._original.write(data)
        except Exception:
            pass
        try:
            self._file.write(data)
            self._file.flush()
        except Exception:
            pass
        return len(data)

    def flush(self) -> None:
        for s in (self._original, self._file):
            if s is None:
                continue
            try:
                s.flush()
            except Exception:
                pass


_LOG_FILE = None  # set by _setup_file_logging() so log() can tee into it


def _setup_file_logging() -> None:
    """Open debug.log and redirect stdout/stderr into it.

    Called once at process start so PyInstaller --windowed builds (where
    sys.stdout is None) still leave a debuggable trail on disk.
    """
    global _LOG_FILE
    try:
        DIRTFOREVER_DIR.mkdir(parents=True, exist_ok=True)
        # Truncate per-launch so the file reflects the current session, not
        # months of accumulated history. The previous run is rotated to
        # debug.prev.log so we still have it if the user reports an issue
        # after restarting.
        if LOG_PATH.exists():
            try:
                prev = LOG_PATH.with_name(f"{LOG_PATH.stem}.prev{LOG_PATH.suffix}")
                if prev.exists():
                    prev.unlink()
                LOG_PATH.rename(prev)
            except OSError:
                pass
        _LOG_FILE = open(LOG_PATH, "w", encoding="utf-8", buffering=1)
    except OSError:
        _LOG_FILE = None
        return

    from datetime import datetime as _dt
    header = (
        f"=== DirtForever debug.log opened "
        f"{_dt.now().isoformat(timespec='seconds')} ===\n"
    )
    _LOG_FILE.write(header)
    _LOG_FILE.flush()

    sys.stdout = _TeeStream(_LOG_FILE, original=sys.stdout)
    sys.stderr = _TeeStream(_LOG_FILE, original=sys.stderr)

REDIRECT_DOMAINS = [
    "prod.egonet.codemasters.com",
    "qa.egonet.codemasters.com",
    "terms.codemasters.com",
    "aurora.codemasters.local",
]

HOSTS_BEGIN = "# BEGIN DIRTFOREVER"
HOSTS_END = "# END DIRTFOREVER"
SERVER_IP = "127.0.0.1"
DASHBOARD_URL = "https://dirtforever.net/dashboard"
API_URL = "https://dirtforever.net"


# ---------------------------------------------------------------------------
# Admin helpers
# ---------------------------------------------------------------------------

def is_admin() -> bool:
    if IS_WIN:
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.geteuid() == 0


def _self_invocation_args() -> list[str]:
    """Argv that re-launches this same program (for elevated helper calls).

    PyInstaller --onefile: sys.executable IS the app .exe, no script arg needed.
    Source mode: sys.executable is python.exe, so we need to pass our .py path.
    Critical: in PyInstaller mode the bootloader can't run a .py path passed as
    argv — that's the bug that left Win11 (and Win10, silently) without hosts
    configured, because the elevated child just re-opened the GUI instead of
    running the helper script.
    """
    # _is_pyinstaller_bundle is defined later; inline the same check here.
    if hasattr(sys, "_MEIPASS") or getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).resolve())]


def _windows_elevate_admin_helper(op: str, timeout: int = ELEVATION_TIMEOUT_SECONDS) -> int:
    """Re-launch ourselves with `--admin-helper <op>` via UAC.

    Uses ShellExecuteExW("runas") directly rather than spawning a PowerShell
    child with a bypassed execution policy to do it: that spawn pattern is a
    textbook malware heuristic and contributed to Defender flagging the exe
    (the literal command string is deliberately not written anywhere here).
    Returns the elevated child's exit code, or a nonzero value if the
    UAC prompt was declined / the launch failed. Raises TimeoutExpired if
    the child doesn't finish within `timeout`. Callers still verify the side
    effect (hosts_configured) rather than trusting the return code.
    """
    import ctypes.wintypes as wt

    invocation = _self_invocation_args() + ["--admin-helper", op]
    file_path = invocation[0]
    params = " ".join(f'"{a}"' for a in invocation[1:])

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("fMask", wt.ULONG),
            ("hwnd", wt.HWND),
            ("lpVerb", wt.LPCWSTR),
            ("lpFile", wt.LPCWSTR),
            ("lpParameters", wt.LPCWSTR),
            ("lpDirectory", wt.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wt.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wt.LPCWSTR),
            ("hkeyClass", wt.HKEY),
            ("dwHotKey", wt.DWORD),
            ("hIconOrMonitor", wt.HANDLE),
            ("hProcess", wt.HANDLE),
        ]

    SEE_MASK_NOCLOSEPROCESS = 0x40
    SEE_MASK_NOASYNC = 0x100
    SW_HIDE = 0
    WAIT_TIMEOUT = 0x102
    INFINITE = 0xFFFFFFFF

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wt.BOOL
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.GetExitCodeProcess.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    info.lpVerb = "runas"
    info.lpFile = file_path
    info.lpParameters = params
    info.lpDirectory = str(Path(file_path).parent)
    info.nShow = SW_HIDE

    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        # Typically ERROR_CANCELLED (1223): user declined the UAC prompt.
        return ctypes.get_last_error() or 1
    if not info.hProcess:
        return 1
    try:
        wait_ms = INFINITE if timeout is None else int(timeout * 1000)
        if kernel32.WaitForSingleObject(info.hProcess, wait_ms) == WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired([file_path, *invocation[1:]], timeout)
        code = wt.DWORD(1)
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        kernel32.CloseHandle(info.hProcess)


# Exit codes of the elevated `--admin-helper` child. The parent reads these
# via _windows_elevate_admin_helper to explain partial failures to the user.
ADMIN_HELPER_OK = 0
ADMIN_HELPER_BAD_OP = 1
ADMIN_HELPER_EXCEPTION = 2
ADMIN_HELPER_CERT_FAILED = 3   # hosts written, but cert trust install failed
ADMIN_HELPER_STALE_CERT = 4    # all done, but an old trusted cert could not be removed


def _run_admin_helper(op: str) -> int:
    """Entry point for the elevated subprocess. Performs the privileged
    work (cert trust + hosts edits) and returns an exit code.
    """
    try:
        if op == "start":
            # Hosts first: it's the part the game can't work without. A cert
            # failure is reported separately so the parent can say so.
            add_hosts()
            if IS_WIN and cert_exists():
                if not install_cert_trust():
                    return ADMIN_HELPER_CERT_FAILED
                if not remove_trusted_certs(keep=_cert_der()):
                    return ADMIN_HELPER_STALE_CERT
            return ADMIN_HELPER_OK
        if op == "stop":
            # The cert stays trusted: it is no use for anything but the
            # redirected domains, and START would only have to add it again.
            remove_hosts()
            return ADMIN_HELPER_OK
        if op == "uninstall":
            remove_hosts()
            if IS_WIN and not remove_trusted_certs():
                return ADMIN_HELPER_STALE_CERT
            return ADMIN_HELPER_OK
    except Exception:
        return ADMIN_HELPER_EXCEPTION
    return ADMIN_HELPER_BAD_OP


# ---------------------------------------------------------------------------
# TLS certificate
# ---------------------------------------------------------------------------

# The cert goes into a machine-wide trust store, so it can do as little as the
# job allows: it is not a CA (it cannot vouch for any other site), it is only
# good for TLS servers (an unrestricted trusted cert could also sign code), and
# it is short-lived. Versions up to v1.9.15 installed a 10-year CA instead, so
# anyone who copied the key could have impersonated any site to that PC.
CERT_ORG = "DirtForever"
CERT_VALID_DAYS = 365
CERT_RENEW_DAYS = 30


def generate_cert() -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    CERTS_DIR.mkdir(parents=True, exist_ok=True)
    hosts = REDIRECT_DOMAINS + ["localhost"]
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, CERT_ORG),
        x509.NameAttribute(NameOID.COMMON_NAME, hosts[0]),
    ])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=CERT_VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in hosts]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write_private_file(KEY_PATH, key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    CERT_PATH.write_bytes(cert.public_bytes(serialization.Encoding.PEM))


def _write_private_file(path: Path, data: bytes) -> None:
    """Write a file only its owner can read. Recreated rather than rewritten:
    the mode only applies at creation, and older versions left the key
    world-readable on Linux. (On Windows the profile's ACL covers it.)"""
    path.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as f:
        f.write(data)


def cert_exists() -> bool:
    return CERT_PATH.exists() and KEY_PATH.exists()


def _cert_is_restricted(cert) -> bool:
    """True if the cert can only ever act as a TLS server for its own names."""
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID

    try:
        constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        usages = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except (x509.ExtensionNotFound, ValueError):
        return False
    return not constraints.ca and list(usages) == [ExtendedKeyUsageOID.SERVER_AUTH]


def cert_problem() -> tuple[Optional[str], bool]:
    """Check the cert on disk. Returns (problem, usable).

    problem is None when the cert is fine, otherwise why it should be replaced.
    usable says whether the server can still run on it in the meantime.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    if not cert_exists():
        return "none exists yet", False
    try:
        cert = x509.load_pem_x509_certificate(CERT_PATH.read_bytes())
        key = serialization.load_pem_private_key(KEY_PATH.read_bytes(), password=None)
        matches = cert.public_key() == key.public_key()
    except Exception:
        return "the current one is unreadable", False
    if not matches:
        return "the current one does not match its key", False
    left = cert.not_valid_after_utc - datetime.now(timezone.utc)
    if left <= timedelta(0):
        return "the current one has expired", False
    if not _cert_is_restricted(cert):
        return "the current one is the old type that can vouch for any website", True
    if left <= timedelta(days=CERT_RENEW_DAYS):
        return f"the current one expires in {left.days} days", True
    return None, True


def _cert_der() -> Optional[bytes]:
    import ssl
    try:
        return ssl.PEM_cert_to_DER_cert(CERT_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _is_own_cert(der: bytes) -> bool:
    """True for a self-signed cert that some DirtForever version generated."""
    if CERT_ORG.encode() not in der:
        return False  # cheap: skips parsing everything else in the store
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    try:
        cert = x509.load_der_x509_certificate(der)
        orgs = [a.value for a in cert.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)]
        return cert.subject == cert.issuer and orgs == [CERT_ORG]
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Windows: cert trust in the machine Root store
# ---------------------------------------------------------------------------

@contextmanager
def _machine_root_store(readonly: bool = False):
    """Open the Windows machine Root store, yielding (crypt32, store).

    Uses crypt32 directly instead of shelling out to `certutil -addstore Root`,
    which is a common malware behavior that AV heuristics weigh against us.
    Anyone can open it readonly; writing needs elevation.
    """
    import ctypes.wintypes as wt

    class CERT_CONTEXT(ctypes.Structure):
        _fields_ = [
            ("dwCertEncodingType", wt.DWORD),
            ("pbCertEncoded", ctypes.c_void_p),
            ("cbCertEncoded", wt.DWORD),
            ("pCertInfo", ctypes.c_void_p),
            ("hCertStore", ctypes.c_void_p),
        ]

    PCERT_CONTEXT = ctypes.POINTER(CERT_CONTEXT)
    CERT_STORE_PROV_SYSTEM_W = 10
    # Same store `certutil -addstore Root` targets: HKLM, trusted for every
    # user on the machine (CertOpenSystemStore would pick the elevating
    # admin's per-user store, which isn't necessarily the player's).
    CERT_SYSTEM_STORE_LOCAL_MACHINE = 0x00020000
    CERT_STORE_READONLY_FLAG = 0x00008000

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    crypt32.CertOpenStore.argtypes = [
        ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.LPCWSTR,
    ]
    crypt32.CertOpenStore.restype = ctypes.c_void_p
    crypt32.CertCloseStore.argtypes = [ctypes.c_void_p, wt.DWORD]
    crypt32.CertCloseStore.restype = wt.BOOL
    crypt32.CertAddEncodedCertificateToStore.argtypes = [
        ctypes.c_void_p, wt.DWORD, ctypes.c_char_p, wt.DWORD, wt.DWORD, ctypes.c_void_p,
    ]
    crypt32.CertAddEncodedCertificateToStore.restype = wt.BOOL
    crypt32.CertEnumCertificatesInStore.argtypes = [ctypes.c_void_p, PCERT_CONTEXT]
    crypt32.CertEnumCertificatesInStore.restype = PCERT_CONTEXT
    crypt32.CertDuplicateCertificateContext.argtypes = [PCERT_CONTEXT]
    crypt32.CertDuplicateCertificateContext.restype = PCERT_CONTEXT
    crypt32.CertDeleteCertificateFromStore.argtypes = [PCERT_CONTEXT]
    crypt32.CertDeleteCertificateFromStore.restype = wt.BOOL

    flags = CERT_SYSTEM_STORE_LOCAL_MACHINE | (CERT_STORE_READONLY_FLAG if readonly else 0)
    store = crypt32.CertOpenStore(
        ctypes.c_void_p(CERT_STORE_PROV_SYSTEM_W), 0, None, flags, "ROOT",
    )
    if not store:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield crypt32, store
    finally:
        crypt32.CertCloseStore(store, 0)


def _store_certs(crypt32, store):
    """Yield (context, der) for every cert in the store. A context is only
    valid until the next one is fetched; duplicate it to keep it."""
    ctx = crypt32.CertEnumCertificatesInStore(store, None)
    while ctx:
        yield ctx, ctypes.string_at(ctx.contents.pbCertEncoded, ctx.contents.cbCertEncoded)
        ctx = crypt32.CertEnumCertificatesInStore(store, ctx)  # frees the previous one


def cert_trusted() -> bool:
    """True if the machine Root store holds the cert on disk. No elevation needed."""
    der = _cert_der()
    if der is None:
        return False
    try:
        with _machine_root_store(readonly=True) as (crypt32, store):
            # A full pass, not any(): running the loop out frees the last context.
            return sum(d == der for _, d in _store_certs(crypt32, store)) > 0
    except OSError:
        return False


def install_cert_trust() -> bool:
    """Trust the cert on disk machine-wide. Returns True on success.

    Must run elevated (the helper child is). The file is user-writable, so this
    refuses anything broader than the cert generate_cert() makes.
    """
    from cryptography import x509

    X509_ASN_ENCODING = 0x1
    CERT_STORE_ADD_REPLACE_EXISTING = 3

    der = _cert_der()
    if der is None:
        return False
    try:
        if not _cert_is_restricted(x509.load_der_x509_certificate(der)):
            return False
        with _machine_root_store() as (crypt32, store):
            return bool(crypt32.CertAddEncodedCertificateToStore(
                store, X509_ASN_ENCODING, der, len(der),
                CERT_STORE_ADD_REPLACE_EXISTING, None,
            ))
    except (OSError, ValueError):
        return False


def remove_trusted_certs(keep: Optional[bytes] = None) -> bool:
    """Drop every DirtForever cert from the machine Root store except `keep` (DER).

    Goes by what is in the store, not by the files on disk, so it also catches
    certs whose files are long gone. Must run elevated.
    """
    try:
        with _machine_root_store() as (crypt32, store):
            # Collect first: deleting while enumerating invalidates the walk.
            stale = [
                crypt32.CertDuplicateCertificateContext(ctx)
                for ctx, der in _store_certs(crypt32, store)
                if der != keep and _is_own_cert(der)
            ]
            # A list, so one failure does not stop the rest from being deleted.
            return all([crypt32.CertDeleteCertificateFromStore(ctx) for ctx in stale])
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Linux: cert trust into DR2's Proton prefix
# ---------------------------------------------------------------------------

def _find_dr2_proton_prefix() -> Optional[Path]:
    home = Path.home()
    candidates = [
        home / ".steam" / "steam" / "steamapps" / "compatdata" / str(DR2_STEAM_APPID) / "pfx",
        home / ".local" / "share" / "Steam" / "steamapps" / "compatdata" / str(DR2_STEAM_APPID) / "pfx",
        home / ".steam" / "root" / "steamapps" / "compatdata" / str(DR2_STEAM_APPID) / "pfx",
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return None


def _find_proton_wine() -> Optional[Path]:
    """Locate the newest Proton-bundled wine binary."""
    home = Path.home()
    roots = [
        home / ".steam" / "steam" / "steamapps" / "common",
        home / ".local" / "share" / "Steam" / "steamapps" / "common",
    ]
    matches: list[Path] = []
    for r in roots:
        if not r.is_dir():
            continue
        for entry in sorted(r.iterdir()):
            if not entry.name.startswith("Proton"):
                continue
            wine = entry / "files" / "bin" / "wine"
            if wine.is_file():
                matches.append(wine)
    if not matches:
        return None
    # Sort by parent dir name (e.g. "Proton 10.0") so newer Proton wins.
    matches.sort(key=lambda p: p.parent.parent.parent.name)
    return matches[-1]


def install_cert_into_dr2_prefix(cert_path: Path) -> tuple[bool, str]:
    """Trust the cert inside DR2's Proton/Wine prefix. Returns (ok, message)."""
    ok, msg = _dr2_prefix_certutil("-addstore", "Root", str(cert_path))
    return ok, f"Cert trusted {msg}." if ok else msg


def remove_cert_from_dr2_prefix() -> tuple[bool, str]:
    """Stop trusting the cert on disk inside DR2's prefix. Returns (ok, message).

    By thumbprint: every DirtForever cert has the same subject, so a name could
    match a different one than intended.
    """
    der = _cert_der()
    if der is None:
        return False, "the cert file is unreadable, so it cannot be looked up."
    ok, msg = _dr2_prefix_certutil("-delstore", "Root", hashlib.sha1(der).hexdigest())
    return ok, f"Cert removed {msg}." if ok else msg


def _dr2_prefix_certutil(*args: str) -> tuple[bool, str]:
    """Run `certutil <args>` inside DR2's Proton/Wine prefix. Returns (ok, message).

    The message says how it ran, or why not plus a copy-pasteable command.
    """
    command = " ".join(args)
    # Prefer protontricks-launch when available — it handles prefix discovery
    # and picks the correct Proton wine for this AppID automatically.
    if shutil.which("protontricks-launch"):
        try:
            result = subprocess.run(
                ["protontricks-launch", "--appid", str(DR2_STEAM_APPID), "certutil", *args],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode == 0:
                return True, "via protontricks-launch"
        except subprocess.TimeoutExpired:
            pass  # Fall through to the wine-direct path below.

    pfx = _find_dr2_proton_prefix()
    if pfx is None:
        manual = (
            "Could not locate DR2's Proton prefix at "
            "~/.steam/steam/steamapps/compatdata/690790/pfx. "
            "Launch DiRT Rally 2.0 once via Steam (Proton) to create it, then click START again. "
            f"Manual command:\n  WINEPREFIX=<dr2-pfx> wine certutil {command}"
        )
        return False, manual

    wine = _find_proton_wine()
    if wine is None:
        wine_path = shutil.which("wine")
        if wine_path:
            wine = Path(wine_path)
    if wine is None:
        manual = (
            "No Proton wine binary found under ~/.steam/.../common/Proton*/files/bin/wine "
            "and no system 'wine' on PATH. "
            f"Manual command:\n  WINEPREFIX={pfx} wine certutil {command}"
        )
        return False, manual

    env = os.environ.copy()
    env["WINEPREFIX"] = str(pfx)
    env["WINEDLLOVERRIDES"] = "mscoree=,mshtml="
    env.setdefault("WINEDEBUG", "-all")
    try:
        result = subprocess.run(
            [str(wine), "certutil", *args],
            env=env, capture_output=True, text=True, timeout=120,
        )
        if result.returncode == 0:
            return True, f"in {pfx} via {wine}"
        err = ((result.stderr or result.stdout or "").strip().splitlines() or [""])[-1]
    except (OSError, subprocess.TimeoutExpired) as exc:
        err = str(exc)
    manual = (
        f"wine certutil failed ({err}). Try manually:\n"
        f"  WINEPREFIX={pfx} '{wine}' certutil {command}"
    )
    return False, manual


# ---------------------------------------------------------------------------
# Hosts file
# ---------------------------------------------------------------------------

def _read_hosts() -> str:
    try:
        return HOSTS_FILE.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return HOSTS_FILE.read_text(encoding="latin-1")


def _strip_block(content: str) -> str:
    lines = content.splitlines(keepends=True)
    out, inside = [], False
    for line in lines:
        s = line.strip()
        if s == HOSTS_BEGIN:
            inside = True; continue
        if s == HOSTS_END:
            inside = False; continue
        if not inside:
            out.append(line)
    return "".join(out)


def hosts_configured() -> bool:
    try:
        content = _read_hosts()
    except OSError:
        return False
    return HOSTS_BEGIN in content and REDIRECT_DOMAINS[0] in content


def add_hosts() -> None:
    existing = _read_hosts()
    cleaned = _strip_block(existing).rstrip("\r\n")
    nl = HOSTS_NEWLINE
    block = [HOSTS_BEGIN] + [f"{SERVER_IP}\t{d}" for d in REDIRECT_DOMAINS] + [HOSTS_END]
    new = (cleaned + nl + nl + nl.join(block) + nl) if cleaned else (nl.join(block) + nl)
    HOSTS_FILE.write_bytes(new.encode("utf-8"))


def remove_hosts() -> None:
    existing = _read_hosts()
    cleaned = _strip_block(existing)
    HOSTS_FILE.write_bytes(cleaned.encode("utf-8"))


# ---------------------------------------------------------------------------
# Linux: port-443 capability via setcap
# ---------------------------------------------------------------------------

def _is_pyinstaller_bundle() -> bool:
    return hasattr(sys, "_MEIPASS") or getattr(sys, "frozen", False)


def _elevation_target_binary() -> Path:
    """The binary that needs cap_net_bind_service.

    For PyInstaller --onefile this is the bootloader ELF (sys.executable).
    For source runs (`python dirtforever.py`) this is the python interpreter.
    Either way: setcap on `sys.executable` is correct and scoped.
    """
    return Path(sys.executable).resolve()


def _system_python_for_helper() -> Optional[Path]:
    """A real Python interpreter to run the elevated helper script.

    sys.executable is unsuitable in PyInstaller mode because it's the bundled
    bootloader, not a python that can run an arbitrary .py file. Find the
    system python3 instead. In source mode sys.executable is fine.
    """
    if not _is_pyinstaller_bundle():
        return Path(sys.executable)
    for cand in ("python3", "python"):
        path = shutil.which(cand)
        if path:
            return Path(path)
    for cand in ("/usr/bin/python3", "/usr/local/bin/python3"):
        if Path(cand).is_file():
            return Path(cand)
    return None


def _relaunch_with_auto_start() -> None:
    """Re-exec ourselves so a freshly-granted cap_net_bind_service applies.

    File capabilities only attach to a process at execve() time, so a setcap
    we just performed via pkexec doesn't help the currently-running GUI. We
    pass DIRTFOREVER_AUTO_START so the new instance auto-clicks START.
    """
    env = {**os.environ, "DIRTFOREVER_AUTO_START": "1"}
    # Frozen: [exe]. Source: [python, dirtforever.py]. Passing sys.argv[1:]
    # alone would drop the script path and re-exec a bare interpreter.
    argv = [*_self_invocation_args(), *sys.argv[1:]]
    os.execve(argv[0], argv, env)


def has_port_capability(binary: Path) -> bool:
    getcap = shutil.which("getcap")
    if not getcap:
        return False
    result = subprocess.run([getcap, str(binary)], capture_output=True, text=True)
    return "cap_net_bind_service" in (result.stdout or "")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def selected_game(config: dict) -> str:
    game = config.get("game")
    return game if game in GAMES else GAME_DR2


def find_dr1_exe(config: dict) -> Optional[Path]:
    """DiRT Rally's drt.exe: the Steam install, or where the player said it is."""
    from dr2server import dr1_patch
    found = dr1_patch.find_exe()
    if found is None and config.get("dr1_exe_path"):
        picked = Path(config["dr1_exe_path"])
        found = picked if picked.is_file() else None
    return found


def patch_dr1_exe(config: dict, exe: Path, picked: bool):
    """``dr1_patch.patch``, remembering a drt.exe the player picked by hand.

    Only one that works is remembered. On Windows a remembered one that stops
    working is forgotten, so that the next START asks for the file again.
    """
    from dr2server import dr1_patch
    try:
        result = dr1_patch.patch(exe, CERTS_DIR, _write_private_file)
    except dr1_patch.UnsupportedExeError:
        # Linux has no file picker: there the player wrote the path by hand.
        if IS_WIN and config.get("dr1_exe_path") and Path(config["dr1_exe_path"]) == exe:
            del config["dr1_exe_path"]
            save_config(config)
        raise
    if picked:
        config["dr1_exe_path"] = str(exe)
        save_config(config)
    return result


def dr1_patched_message(exe: Path) -> str:
    """What to log after patching drt.exe."""
    from dr2server import dr1_patch
    backup = dr1_patch.backup_path(exe)
    if backup.is_file():
        return f"Patched {exe}. The original is kept as {backup.name}."
    # It was patched before, by another install, and the backup is gone.
    return (f"Patched {exe}. It was already patched before and there is no backup of the "
            "original. To get that back, use Steam's \"Verify integrity of game files\".")


def dr1_no_exe_message() -> str:
    """What to log on Linux when there is no drt.exe to patch."""
    from dr2server import dr1_patch
    folder = dr1_patch.find_install_dir()
    if folder is not None:
        return (f"No drt.exe in {folder}, so this looks like the native Linux version, which "
                "needs no patch. If you use Proton, let Steam finish installing the Windows "
                "version, then press Stop and START again.")
    return ("WARNING: DiRT Rally was not found in your Steam libraries, so nothing was patched. "
            "The native Linux version should work anyway. With Proton the game will not connect "
            "until drt.exe is patched: press Stop, close DirtForever, add "
            f"\"dr1_exe_path\": \"/full/path/to/drt.exe\" to {CONFIG_PATH}, then press START again.")


def undo_dr1_patch(config: dict) -> Optional[Path]:
    """Restore drt.exe and delete the certificate made for it.

    Returns the exe if it was restored, None when it was not patched. On an
    error the certificate stays, because the patched exe still relies on it.
    """
    from dr2server import dr1_patch
    exe = find_dr1_exe(config)
    restored = exe is not None and dr1_patch.restore(exe)
    dr1_patch.remove_certs(CERTS_DIR)
    return exe if restored else None


def save_config(config: dict) -> None:
    DIRTFOREVER_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Elevated helper-script content (Linux: invoked via pkexec).
# Windows uses the in-process `--admin-helper` re-launch path instead.
# ---------------------------------------------------------------------------


def _linux_admin_start_script(setcap_target: Path) -> str:
    """Helper Python script (run via pkexec) that:
       1. Grants cap_net_bind_service to setcap_target.
       2. Writes the /etc/hosts block.
    """
    return (
        "import subprocess\n"
        f"target = {str(setcap_target)!r}\n"
        "r = subprocess.run(['setcap', 'cap_net_bind_service=+ep', target], capture_output=True, text=True)\n"
        "print('setcap:', 'ok' if r.returncode == 0 else 'fail ' + (r.stderr or '').strip())\n"
        f"hosts = {str(HOSTS_FILE)!r}\n"
        "try:\n"
        "    content = open(hosts, encoding='utf-8').read()\n"
        "except UnicodeDecodeError:\n"
        "    content = open(hosts, encoding='latin-1').read()\n"
        "lines, out, inside = content.splitlines(True), [], False\n"
        "for l in lines:\n"
        "    s = l.strip()\n"
        f"    if s == {HOSTS_BEGIN!r}: inside = True; continue\n"
        f"    if s == {HOSTS_END!r}: inside = False; continue\n"
        "    if not inside: out.append(l)\n"
        "cleaned = ''.join(out).rstrip('\\n')\n"
        f"block = '\\n'.join([{HOSTS_BEGIN!r}] + "
        f"[{SERVER_IP!r} + '\\t' + d for d in {REDIRECT_DOMAINS!r}] + "
        f"[{HOSTS_END!r}])\n"
        "new = (cleaned + '\\n\\n' + block + '\\n') if cleaned else (block + '\\n')\n"
        "open(hosts, 'wb').write(new.encode('utf-8'))\n"
        "print('hosts: ok')\n"
    )


def _linux_admin_stop_script() -> str:
    return (
        f"hosts = {str(HOSTS_FILE)!r}\n"
        "try:\n"
        "    content = open(hosts, encoding='utf-8').read()\n"
        "except UnicodeDecodeError:\n"
        "    content = open(hosts, encoding='latin-1').read()\n"
        "lines, out, inside = content.splitlines(True), [], False\n"
        "for l in lines:\n"
        "    s = l.strip()\n"
        f"    if s == {HOSTS_BEGIN!r}: inside = True; continue\n"
        f"    if s == {HOSTS_END!r}: inside = False; continue\n"
        "    if not inside: out.append(l)\n"
        "open(hosts, 'wb').write(''.join(out).encode('utf-8'))\n"
        "print('ok')\n"
    )


def _linux_elevated_remove_hosts() -> bool:
    """Remove the /etc/hosts block via pkexec. False if no python3 can run it.
    Callers check hosts_configured() to see whether it worked."""
    helper_python = _system_python_for_helper()
    if helper_python is None:
        return False
    helper = DIRTFOREVER_DIR / "_admin_stop.py"
    helper.write_text(_linux_admin_stop_script(), encoding="utf-8")
    try:
        subprocess.run(
            ["pkexec", str(helper_python), str(helper)],
            capture_output=True, text=True,
            timeout=ELEVATION_TIMEOUT_SECONDS,
        )
    finally:
        helper.unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

def run_gui():
    import tkinter as tk
    from tkinter import filedialog, ttk, messagebox

    config = load_config()
    server_thread: Optional[threading.Thread] = None
    server_running = threading.Event()
    shutdown_flag = threading.Event()
    # Mutable holder so closures defined before the writer exists can still
    # reach it after server_worker() instantiates one.
    streaming_writer: dict = {"instance": None}
    # Same trick for the dispatcher — we need to flip verbose_logging on
    # the live instance when the user toggles the checkbox in the Logs tab.
    dispatcher_holder: dict = {"instance": None}

    # Colors (matched to dirtforever.net web theme)
    BG = "#08080C"
    BG_CARD = "#14141C"
    BG_ELEVATED = "#1A1A24"
    ACCENT = "#E8720C"
    ACCENT_BRIGHT = "#FF8C2E"
    GREEN = "#22C55E"
    RED = "#EF4444"
    TEXT = "#E8E4DF"
    MUTED = "#8A8992"
    BORDER = "#2A2A36"

    # --- Window setup ---
    root = tk.Tk()
    root.title(f"DirtForever v{VERSION}")
    root.resizable(False, False)
    root.configure(bg=BG)

    # Replace Tk's default feather icon with the DirtForever logo. Keep a
    # reference on `root` so the PhotoImage isn't garbage-collected; Tk
    # only holds a weak reference and the taskbar icon vanishes otherwise.
    icon_file = _icon_path()
    if icon_file is not None:
        try:
            root._app_icon = tk.PhotoImage(file=str(icon_file))
            root.iconphoto(True, root._app_icon)
        except tk.TclError:
            pass

    # Center on screen
    w, h = 440, 640
    x = (root.winfo_screenwidth() - w) // 2
    y = (root.winfo_screenheight() - h) // 2
    root.geometry(f"{w}x{h}+{x}+{y}")

    style = ttk.Style()
    try:
        style.theme_use("default")
    except tk.TclError:
        pass
    style.configure("TNotebook", background=BG, borderwidth=0)
    style.configure(
        "TNotebook.Tab",
        background=BG_ELEVATED,
        foreground=MUTED,
        padding=(14, 6),
        font=(UI_FONT, 9, "bold"),
        borderwidth=0,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", BG_CARD)],
        foreground=[("selected", ACCENT)],
    )

    # --- Update check (non-blocking) ---
    GOLD = "#F59E0B"
    update_bar = tk.Frame(root, bg=GOLD)
    update_label = tk.Label(update_bar, text="", font=(UI_FONT, 9, "bold"),
                            fg="#111", bg=GOLD, cursor="hand2")
    update_label.pack(padx=10, pady=4)

    def _check_for_updates():
        import urllib.request
        from dr2server import tls
        try:
            req = urllib.request.Request(
                "https://api.github.com/repos/winrid/dirtforever/releases/latest",
                headers={"Accept": "application/vnd.github.v3+json", "User-Agent": "DirtForever"},
            )
            with urllib.request.urlopen(req, timeout=5, context=tls.client_context()) as resp:
                data = json.loads(resp.read())
            remote_tag = data.get("tag_name", "").lstrip("v")
            # Link to the release page rather than a specific asset, so the
            # banner doesn't depend on asset naming (that coupling is what
            # made the exe -> zip switch invisible to older installs). Only
            # require that the release has *some* files, so a half-published
            # release whose build hasn't finished doesn't trigger it.
            dl_url = data.get("html_url", "")
            if not remote_tag or not dl_url or not data.get("assets"):
                return
            # Simple version compare (works for semver with same segment count)
            remote_parts = [int(x) for x in remote_tag.split(".")]
            local_parts = [int(x) for x in VERSION.split(".") if x.isdigit()]
            if remote_parts > local_parts:
                def show():
                    update_label.configure(
                        text=f"Update available: v{remote_tag}  —  click to download")
                    update_label.bind("<Button-1>", lambda e: webbrowser.open(dl_url))
                    update_bar.pack(fill="x", padx=20, pady=(5, 0), before=notebook)
                root.after(0, show)
        except Exception:
            pass  # Silent fail — update check is best-effort

    threading.Thread(target=_check_for_updates, daemon=True).start()

    # --- Tabbed layout ---
    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True)
    main_tab = tk.Frame(notebook, bg=BG)
    streaming_tab = tk.Frame(notebook, bg=BG)
    advanced_outer = tk.Frame(notebook, bg=BG)
    notebook.add(main_tab, text="Main")
    notebook.add(streaming_tab, text="Streaming")
    notebook.add(advanced_outer, text="Advanced")

    def _scrollable_body(outer: tk.Frame) -> tk.Frame:
        """Return a frame inside ``outer`` that scrolls vertically.

        The window has a fixed size, so a tab whose cards add up to more
        than the window height would otherwise cut off its bottom part
        (v1.9.8 hid the capture export button that way, #68)."""
        canvas = tk.Canvas(outer, bg=BG, highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        body = tk.Frame(canvas, bg=BG)
        window_id = canvas.create_window((0, 0), window=body, anchor="nw")
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        def _on_body_configure(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _on_canvas_configure(event):
            canvas.itemconfigure(window_id, width=event.width)

        body.bind("<Configure>", _on_body_configure)
        canvas.bind("<Configure>", _on_canvas_configure)

        def _on_wheel(event):
            # Windows and macOS (and X11 on Tk 9) report a signed delta;
            # X11 on Tk 8.6 reports Button-4 (up) / Button-5 (down).
            num = getattr(event, "num", None)
            delta = getattr(event, "delta", 0) or 0
            if num == 4 or delta > 0:
                step = -1
            elif num == 5 or delta < 0:
                step = 1
            else:
                return
            canvas.yview_scroll(step, "units")

        def _bind_wheel(_event=None):
            canvas.bind_all("<MouseWheel>", _on_wheel)
            canvas.bind_all("<Button-4>", _on_wheel)
            canvas.bind_all("<Button-5>", _on_wheel)

        def _unbind_wheel(_event=None):
            canvas.unbind_all("<MouseWheel>")
            canvas.unbind_all("<Button-4>")
            canvas.unbind_all("<Button-5>")

        canvas.bind("<Enter>", _bind_wheel)
        canvas.bind("<Leave>", _unbind_wheel)
        return body

    advanced_tab = _scrollable_body(advanced_outer)

    # --- Header ---
    header = tk.Frame(main_tab, bg=BG)
    header.pack(fill="x", padx=20, pady=(20, 5))
    tk.Label(header, text="DIRTFOREVER", font=(UI_FONT, 18, "bold"),
             fg=ACCENT, bg=BG).pack(side="left")
    tk.Label(header, text="Community Rally Server", font=(UI_FONT, 9),
             fg=MUTED, bg=BG).pack(side="left", padx=(10, 0), pady=(6, 0))

    # --- Game selector ---
    game_var = tk.StringVar(value=selected_game(config))
    game_frame = tk.Frame(main_tab, bg=BG)
    game_frame.pack(fill="x", padx=20, pady=(8, 0))
    game_buttons = []
    for column, (game_id, game_name) in enumerate(GAMES.items()):
        game_frame.columnconfigure(column, weight=1, uniform="game")
        button = tk.Radiobutton(
            game_frame, text=game_name, value=game_id, variable=game_var,
            indicatoron=False, font=(UI_FONT, 10, "bold"),
            bg=BG_ELEVATED, fg=TEXT, selectcolor=ACCENT,
            activebackground=BORDER, activeforeground=TEXT, disabledforeground=MUTED,
            relief="flat", offrelief="flat", bd=0, highlightthickness=0,
            cursor="hand2", pady=7,
        )
        button.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 5, 0))
        game_buttons.append(button)
    game_note = tk.Label(
        game_frame, font=(UI_FONT, 8), fg=MUTED, bg=BG, anchor="w", justify="left",
        wraplength=400,
        text=("START changes the certificate inside drt.exe so the game accepts this server. "
              "The original is kept next to it. Close the game first."),
    )

    def _show_game():
        for button in game_buttons:
            chosen = button.cget("value") == game_var.get()
            button.configure(fg="#111" if chosen else TEXT,
                             disabledforeground="#111" if chosen else MUTED)
        if game_var.get() == GAME_DR1:
            game_note.grid(row=1, column=0, columnspan=len(GAMES), sticky="w", pady=(5, 0))
        else:
            game_note.grid_remove()

    def _on_game_selected():
        config["game"] = game_var.get()
        save_config(config)
        _show_game()

    def _lock_game(locked: bool):
        """The server runs for one game, so no switching until Stop."""
        for button in game_buttons:
            button.configure(state="disabled" if locked else "normal")

    for button in game_buttons:
        button.configure(command=_on_game_selected)
    _show_game()

    # --- Token config ---
    token_frame = tk.Frame(main_tab, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
    token_frame.pack(fill="x", padx=20, pady=(10, 5))

    tk.Label(token_frame, text="GAME TOKEN", font=(UI_FONT, 8, "bold"),
             fg=MUTED, bg=BG_CARD).pack(anchor="w", padx=12, pady=(8, 2))

    token_input_frame = tk.Frame(token_frame, bg=BG_CARD)
    token_input_frame.pack(fill="x", padx=12, pady=(0, 8))

    token_var = tk.StringVar(value=config.get("game_token", ""))
    token_entry = tk.Entry(
        token_input_frame, textvariable=token_var, font=(MONO_FONT, 9),
        bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat",
        highlightbackground=BORDER, highlightthickness=1,
        show="•",
    )
    token_entry.pack(side="left", fill="x", expand=True, ipady=4)

    def toggle_token_visibility():
        if token_entry.cget("show") == "":
            token_entry.configure(show="•")
            show_btn.configure(text="Show")
        else:
            token_entry.configure(show="")
            show_btn.configure(text="Hide")

    def save_token():
        t = token_var.get().strip()
        config["game_token"] = t
        config.setdefault("api_url", API_URL)
        save_config(config)
        if not t:
            token_status_label.configure(text="No token", fg=ACCENT)
            return
        token_status_label.configure(text="Testing token...", fg=MUTED)
        save_btn.configure(state="disabled")

        def verify():
            from dr2server.api_client import DirtForeverClient
            client = DirtForeverClient(base_url=config.get("api_url", API_URL), api_token=t)
            username = client.test_token()
            if username:
                root.after(0, lambda u=username: token_status_label.configure(
                    text=f"\u2713 Token working \u2014 linked to {u}", fg=GREEN))
            else:
                root.after(0, lambda: token_status_label.configure(
                    text="\u2717 Token invalid or server unreachable", fg=RED))
            root.after(0, lambda: save_btn.configure(state="normal"))

        threading.Thread(target=verify, daemon=True).start()

    save_btn = tk.Button(
        token_input_frame, text="Save", font=(UI_FONT, 8, "bold"),
        bg=ACCENT, fg="#111", activebackground=ACCENT_BRIGHT, activeforeground="#111",
        relief="flat", cursor="hand2", padx=10, pady=2,
        command=save_token,
    )
    save_btn.pack(side="right", padx=(5, 0))

    show_btn = tk.Button(
        token_input_frame, text="Show", font=(UI_FONT, 8, "bold"),
        bg=BG_ELEVATED, fg=TEXT, activebackground=BORDER, activeforeground=TEXT,
        relief="flat", cursor="hand2", padx=10, pady=2,
        command=toggle_token_visibility,
    )
    show_btn.pack(side="right", padx=(5, 0))

    token_status_label = tk.Label(token_frame, text="", font=(UI_FONT, 8), fg=MUTED, bg=BG_CARD)
    token_status_label.pack(anchor="w", padx=12, pady=(0, 6))

    if config.get("game_token"):
        token_status_label.configure(text="Token configured", fg=GREEN)
    else:
        token_status_label.configure(text="Get token at dirtforever.net/dashboard", fg=MUTED)

    # --- Status ---
    status_frame = tk.Frame(main_tab, bg=BG_CARD, highlightbackground=BORDER, highlightthickness=1)
    status_frame.pack(fill="x", padx=20, pady=5)

    status_dot = tk.Label(status_frame, text="\u25cf", font=(UI_FONT, 14),
                          fg=MUTED, bg=BG_CARD)
    status_dot.pack(side="left", padx=(15, 5), pady=10)

    status_label = tk.Label(status_frame, text="Stopped", font=(UI_FONT, 12, "bold"),
                            fg=TEXT, bg=BG_CARD)
    status_label.pack(side="left", pady=10)

    status_detail = tk.Label(status_frame, text="", font=(UI_FONT, 9),
                             fg=MUTED, bg=BG_CARD)
    status_detail.pack(side="right", padx=15, pady=10)

    # --- Log area ---
    log_frame = tk.Frame(main_tab, bg=BG)
    log_frame.pack(fill="both", expand=True, padx=20, pady=(5, 5))

    log_text = tk.Text(log_frame, height=5, bg=BG, fg=MUTED,
                       font=(MONO_FONT, 8), relief="flat", wrap="word",
                       state="disabled", borderwidth=0)
    log_text.pack(fill="both", expand=True)

    def log(msg: str):
        log_text.configure(state="normal")
        log_text.insert("end", msg + "\n")
        log_text.see("end")
        log_text.configure(state="disabled")
        if _LOG_FILE is not None:
            try:
                from datetime import datetime as _dt
                _LOG_FILE.write(f"[GUI {_dt.now().strftime('%H:%M:%S')}] {msg}\n")
                _LOG_FILE.flush()
            except Exception:
                pass

    # --- Buttons ---
    btn_frame = tk.Frame(main_tab, bg=BG)
    btn_frame.pack(fill="x", padx=20, pady=(5, 8))

    easy_setup_var = tk.BooleanVar(value=config.get("easy_setup", True))
    easy_cb = tk.Checkbutton(
        btn_frame, text="Easy Setup Mode (Requires Admin)",
        variable=easy_setup_var,
        bg=BG, fg=TEXT, activebackground=BG, activeforeground=TEXT,
        selectcolor=BG_ELEVATED, font=(UI_FONT, 9),
        highlightthickness=0, bd=0, anchor="w",
    )
    easy_cb.pack(fill="x", pady=(0, 2))

    manual_link = tk.Label(
        btn_frame, text="Manual setup instructions \u2192",
        font=(UI_FONT, 8, "underline"),
        fg=ACCENT, bg=BG, cursor="hand2", anchor="w",
    )
    manual_link.bind(
        "<Button-1>",
        lambda e: webbrowser.open("https://dirtforever.net/install#manual"),
    )

    def _update_easy_setup():
        if easy_setup_var.get():
            manual_link.pack_forget()
        else:
            manual_link.pack(fill="x", pady=(0, 5), before=start_btn)
        config["easy_setup"] = easy_setup_var.get()
        save_config(config)

    easy_cb.configure(command=_update_easy_setup)

    start_btn = tk.Button(
        btn_frame, text="START", font=(UI_FONT, 11, "bold"),
        bg=GREEN, fg="#111", activebackground="#1a9e4a", activeforeground="#111",
        relief="flat", cursor="hand2", padx=20, pady=10,
    )
    start_btn.pack(fill="x", pady=(0, 5))

    # Show link below checkbox if starting unchecked
    if not easy_setup_var.get():
        manual_link.pack(fill="x", pady=(0, 5), before=start_btn)

    stop_btn = tk.Button(
        btn_frame, text="STOP", font=(UI_FONT, 10, "bold"),
        bg=BG_ELEVATED, fg=MUTED, activebackground="#333", activeforeground=TEXT,
        relief="flat", cursor="hand2", padx=20, pady=8,
        state="disabled",
    )
    stop_btn.pack(fill="x")

    # --- Footer ---
    footer = tk.Frame(main_tab, bg=BG)
    footer.pack(fill="x", padx=20, pady=(0, 12))

    dash_link = tk.Label(footer, text="dirtforever.net/dashboard", font=(UI_FONT, 8, "underline"),
                         fg=ACCENT, bg=BG, cursor="hand2")
    dash_link.pack(side="right")
    dash_link.bind("<Button-1>", lambda e: webbrowser.open(DASHBOARD_URL))

    # --- Streaming tab ---
    # Overlay output folder. Defaults to ~/dirtforever, but the user can
    # repoint it on this tab; the choice is persisted in config.json under
    # "streaming_output_dir" so it survives restarts.
    DEFAULT_OVERLAY_DIR = Path.home() / "dirtforever"
    _saved_overlay_dir = str(config.get("streaming_output_dir") or "").strip()
    streaming_dir_var = tk.StringVar(
        value=_saved_overlay_dir or str(DEFAULT_OVERLAY_DIR))

    def _overlay_dir() -> Path:
        val = (streaming_dir_var.get() or "").strip()
        return Path(val).expanduser() if val else DEFAULT_OVERLAY_DIR

    stream_header = tk.Frame(streaming_tab, bg=BG)
    stream_header.pack(fill="x", padx=20, pady=(20, 5))
    tk.Label(stream_header, text="OBS / SimHub", font=(UI_FONT, 16, "bold"),
             fg=ACCENT, bg=BG).pack(side="left")
    tk.Label(stream_header, text="Live overlay text files", font=(UI_FONT, 9),
             fg=MUTED, bg=BG).pack(side="left", padx=(10, 0), pady=(5, 0))

    stream_card = tk.Frame(streaming_tab, bg=BG_CARD,
                           highlightbackground=BORDER, highlightthickness=1)
    stream_card.pack(fill="x", padx=20, pady=(10, 5))

    streaming_enabled_var = tk.BooleanVar(
        value=bool(config.get("streaming_enabled", False)))
    enable_cb = tk.Checkbutton(
        stream_card, text="Generate overlay files while server is running",
        variable=streaming_enabled_var,
        bg=BG_CARD, fg=TEXT, activebackground=BG_CARD, activeforeground=TEXT,
        selectcolor=BG_ELEVATED, font=(UI_FONT, 10),
        highlightthickness=0, bd=0, anchor="w",
    )
    enable_cb.pack(fill="x", padx=12, pady=(10, 4))

    interval_row = tk.Frame(stream_card, bg=BG_CARD)
    interval_row.pack(fill="x", padx=12, pady=(2, 8))
    tk.Label(interval_row, text="Update interval (seconds, min 2):",
             font=(UI_FONT, 9), fg=TEXT, bg=BG_CARD).pack(side="left")
    streaming_interval_var = tk.IntVar(
        value=max(2, int(config.get("streaming_interval_seconds", 5) or 5)))
    interval_spin = tk.Spinbox(
        interval_row, from_=2, to=60, increment=1, width=5,
        textvariable=streaming_interval_var,
        font=(MONO_FONT, 10), bg=BG, fg=TEXT, insertbackground=TEXT,
        relief="flat", highlightbackground=BORDER, highlightthickness=1,
        buttonbackground=BG_ELEVATED,
    )
    interval_spin.pack(side="left", padx=(8, 0), ipady=2)

    # Exit behavior: what happens to the overlay files when the server stops.
    # "clear" blanks them in place (OBS flags missing files as an error on
    # startup, see issue #36), "delete" removes them. Persisted in config.json
    # under "streaming_exit_behavior"; default is "clear".
    from dr2server.streaming import DEFAULT_EXIT_BEHAVIOR, EXIT_BEHAVIOR_DELETE

    _EXIT_BEHAVIOR_LABELS = {
        DEFAULT_EXIT_BEHAVIOR: "Clear files (leave them blank)",
        EXIT_BEHAVIOR_DELETE: "Delete files",
    }
    _EXIT_LABEL_TO_VALUE = {v: k for k, v in _EXIT_BEHAVIOR_LABELS.items()}
    _saved_exit = str(config.get("streaming_exit_behavior") or "").strip()
    if _saved_exit not in _EXIT_BEHAVIOR_LABELS:
        _saved_exit = DEFAULT_EXIT_BEHAVIOR
    streaming_exit_var = tk.StringVar(value=_EXIT_BEHAVIOR_LABELS[_saved_exit])

    def _exit_behavior() -> str:
        return _EXIT_LABEL_TO_VALUE.get(
            streaming_exit_var.get(), DEFAULT_EXIT_BEHAVIOR)

    exit_row = tk.Frame(stream_card, bg=BG_CARD)
    exit_row.pack(fill="x", padx=12, pady=(0, 10))
    tk.Label(exit_row, text="When the server stops:",
             font=(UI_FONT, 9), fg=TEXT, bg=BG_CARD).pack(side="left")
    exit_menu = tk.OptionMenu(
        exit_row, streaming_exit_var, *_EXIT_BEHAVIOR_LABELS.values())
    exit_menu.configure(
        font=(UI_FONT, 9), bg=BG_ELEVATED, fg=TEXT,
        activebackground=BORDER, activeforeground=TEXT,
        relief="flat", cursor="hand2",
        highlightthickness=1, highlightbackground=BORDER,
    )
    exit_menu["menu"].configure(
        font=(UI_FONT, 9), bg=BG_ELEVATED, fg=TEXT,
        activebackground=ACCENT, activeforeground="#111",
    )
    exit_menu.pack(side="left", padx=(8, 0))

    path_card = tk.Frame(streaming_tab, bg=BG_CARD,
                         highlightbackground=BORDER, highlightthickness=1)
    path_card.pack(fill="x", padx=20, pady=5)
    tk.Label(path_card, text="OUTPUT FOLDER", font=(UI_FONT, 8, "bold"),
             fg=MUTED, bg=BG_CARD).pack(anchor="w", padx=12, pady=(8, 2))
    path_row = tk.Frame(path_card, bg=BG_CARD)
    path_row.pack(fill="x", padx=12, pady=(0, 8))
    tk.Label(path_row, textvariable=streaming_dir_var, font=(MONO_FONT, 9),
             fg=TEXT, bg=BG_CARD, anchor="w", justify="left",
             wraplength=300).pack(side="left")

    def _open_overlay_dir():
        out_dir = _overlay_dir()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            if IS_WIN:
                os.startfile(str(out_dir))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(out_dir)])
        except Exception as exc:
            log(f"Could not open overlay folder: {exc}")

    def _choose_overlay_dir():
        from tkinter import filedialog
        chosen = filedialog.askdirectory(
            parent=streaming_tab,
            initialdir=str(_overlay_dir()),
            title="Choose overlay output folder",
            mustexist=False,
        )
        if chosen:
            # Setting the var fires the trace -> _apply_streaming_state, which
            # persists the new path and repoints a running writer.
            streaming_dir_var.set(str(Path(chosen)))

    tk.Button(
        path_row, text="Open folder", font=(UI_FONT, 8, "bold"),
        bg=ACCENT, fg="#111", activebackground=ACCENT_BRIGHT, activeforeground="#111",
        relief="flat", cursor="hand2", padx=10, pady=2,
        command=_open_overlay_dir,
    ).pack(side="right")
    tk.Button(
        path_row, text="Change...", font=(UI_FONT, 8, "bold"),
        bg=BG_ELEVATED, fg=TEXT, activebackground=BORDER, activeforeground=TEXT,
        relief="flat", cursor="hand2", padx=10, pady=2,
        command=_choose_overlay_dir,
    ).pack(side="right", padx=(0, 6))

    from dr2server.streaming import FILES as STREAMING_FILES

    files_card = tk.Frame(streaming_tab, bg=BG_CARD,
                          highlightbackground=BORDER, highlightthickness=1)
    files_card.pack(fill="x", padx=20, pady=5)
    tk.Label(files_card, text="FILES GENERATED", font=(UI_FONT, 8, "bold"),
             fg=MUTED, bg=BG_CARD).pack(anchor="w", padx=12, pady=(8, 4))
    _file_rows = [
        ("club",        "Club name you're racing in"),
        ("club_owner",  "Creator of the current club"),
        ("members",     "Member count, e.g. '123 members'"),
        ("stages",      "Stage count, e.g. '12 Stages'"),
        ("location",    "Event location, e.g. 'Spain'"),
        ("car",         "Selected vehicle name"),
        ("car_class",   "Event class, e.g. 'Group B'"),
        ("leaderboard", "Top 10 leaderboard (polls API)"),
    ]
    saved_files_cfg = config.get("streaming_files") or {}
    streaming_file_vars: dict = {}
    for key, desc in _file_rows:
        var = tk.BooleanVar(value=bool(saved_files_cfg.get(key, True)))
        streaming_file_vars[key] = var
        row = tk.Frame(files_card, bg=BG_CARD)
        row.pack(fill="x", padx=12, pady=1)
        tk.Checkbutton(
            row, variable=var,
            bg=BG_CARD, fg=TEXT,
            activebackground=BG_CARD, activeforeground=TEXT,
            selectcolor=BG_ELEVATED, highlightthickness=0, bd=0,
        ).pack(side="left")
        tk.Label(row, text=STREAMING_FILES[key], font=(MONO_FONT, 9),
                 fg=TEXT, bg=BG_CARD, width=22, anchor="w").pack(side="left")
        tk.Label(row, text=desc, font=(UI_FONT, 8),
                 fg=MUTED, bg=BG_CARD, anchor="w").pack(side="left")
    tk.Label(files_card,
             text="When the server stops these files are cleared (left blank) or "
                  "deleted, per the setting above, so overlays go blank "
                  "off-stream. Use a dedicated folder.",
             font=(UI_FONT, 8), fg=MUTED, bg=BG_CARD,
             wraplength=460, justify="left", anchor="w").pack(
        fill="x", padx=12, pady=(2, 6))

    streaming_status_label = tk.Label(
        streaming_tab,
        text=("Writing every {}s".format(
                  max(2, int(config.get("streaming_interval_seconds", 5) or 5)))
              if config.get("streaming_enabled", False) else "Idle"),
        font=(UI_FONT, 9), fg=MUTED, bg=BG, anchor="w",
    )
    streaming_status_label.pack(fill="x", padx=20, pady=(8, 12))

    def _enabled_files_set() -> set:
        return {k for k, v in streaming_file_vars.items() if v.get()}

    def _apply_streaming_state(*_):
        enabled = bool(streaming_enabled_var.get())
        try:
            interval = max(2, int(streaming_interval_var.get() or 5))
        except (tk.TclError, ValueError):
            interval = 5
        files_enabled = _enabled_files_set()
        out_dir = _overlay_dir()
        exit_behavior = _exit_behavior()
        config["streaming_enabled"] = enabled
        config["streaming_interval_seconds"] = interval
        config["streaming_output_dir"] = str(out_dir)
        config["streaming_exit_behavior"] = exit_behavior
        config["streaming_files"] = {k: (k in files_enabled) for k in streaming_file_vars}
        save_config(config)
        inst = streaming_writer["instance"]
        if inst is not None:
            inst.set_enabled(files_enabled)
            inst.set_exit_behavior(exit_behavior)
        if enabled:
            if inst is not None:
                if inst.is_running():
                    inst.set_interval(interval)
                    inst.set_output_dir(out_dir)
                else:
                    inst.start(interval=interval, output_dir=out_dir)
                streaming_status_label.configure(
                    text=f"Writing every {interval}s ({len(files_enabled)} files)",
                    fg=GREEN)
            else:
                streaming_status_label.configure(
                    text=f"Enabled, will start with server (every {interval}s)",
                    fg=MUTED)
        else:
            if inst is not None and inst.is_running():
                inst.stop()
            streaming_status_label.configure(text="Idle", fg=MUTED)

    streaming_enabled_var.trace_add("write", _apply_streaming_state)
    streaming_interval_var.trace_add("write", _apply_streaming_state)
    streaming_dir_var.trace_add("write", _apply_streaming_state)
    streaming_exit_var.trace_add("write", _apply_streaming_state)
    for _var in streaming_file_vars.values():
        _var.trace_add("write", _apply_streaming_state)

    # --- Advanced tab ---
    def _reveal_in_explorer(path: Path) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if IS_WIN and path.is_file():
                subprocess.Popen(["explorer", "/select,", str(path)])
            elif IS_WIN:
                path.mkdir(parents=True, exist_ok=True)
                os.startfile(str(path))  # type: ignore[attr-defined]
            else:
                target = str(path if path.is_dir() else path.parent)
                subprocess.Popen(["xdg-open", target])
        except Exception as exc:
            log(f"Could not open {path}: {exc}")

    adv_header = tk.Frame(advanced_tab, bg=BG)
    adv_header.pack(fill="x", padx=20, pady=(20, 5))
    tk.Label(adv_header, text="Advanced", font=(UI_FONT, 16, "bold"),
             fg=ACCENT, bg=BG).pack(side="left")
    tk.Label(adv_header, text="Logs, diagnostics, support tools", font=(UI_FONT, 9),
             fg=MUTED, bg=BG).pack(side="left", padx=(10, 0), pady=(5, 0))

    def _path_card(parent, label: str, path: Path, button_text: str) -> None:
        card = tk.Frame(parent, bg=BG_CARD,
                        highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x", padx=20, pady=5)
        tk.Label(card, text=label, font=(UI_FONT, 8, "bold"),
                 fg=MUTED, bg=BG_CARD).pack(anchor="w", padx=12, pady=(8, 2))
        tk.Label(card, text=str(path), font=(MONO_FONT, 9),
                 fg=TEXT, bg=BG_CARD, anchor="w", wraplength=ADV_WRAP,
                 justify="left").pack(anchor="w", fill="x", padx=12)
        tk.Button(
            card, text=button_text, font=(UI_FONT, 8, "bold"),
            bg=ACCENT, fg="#111", activebackground=ACCENT_BRIGHT, activeforeground="#111",
            relief="flat", cursor="hand2", padx=10, pady=2,
            command=lambda p=path: _reveal_in_explorer(p),
        ).pack(anchor="w", padx=12, pady=(4, 8))

    _path_card(advanced_tab, "DEBUG LOG", LOG_PATH, "Show in folder")
    _path_card(advanced_tab, "CAPTURES DIR", CAPTURES_DIR, "Open folder")
    _path_card(advanced_tab, "CONFIG", CONFIG_PATH, "Show in folder")

    # --- Undo what Easy Setup changed on the system ---
    uninstall_card = tk.Frame(advanced_tab, bg=BG_CARD,
                              highlightbackground=BORDER, highlightthickness=1)
    uninstall_card.pack(fill="x", padx=20, pady=5)
    tk.Label(uninstall_card, text="SYSTEM CHANGES", font=(UI_FONT, 8, "bold"),
             fg=MUTED, bg=BG_CARD).pack(anchor="w", padx=12, pady=(8, 2))
    tk.Label(
        uninstall_card,
        text=("Before uninstalling DirtForever: removes its trusted TLS "
              "certificate and its hosts file entries, and puts DiRT Rally's "
              "original drt.exe back. Start sets them up again."),
        font=(UI_FONT, 8), fg=TEXT, bg=BG_CARD, wraplength=ADV_WRAP,
        justify="left", anchor="w",
    ).pack(fill="x", padx=12, pady=(0, 4))

    def _undo_system_changes():
        # START stays disabled from the click until the server has stopped.
        if str(start_btn["state"]) == "disabled":
            log("Press Stop before removing the certificate and hosts entries.")
            return
        start_btn.configure(state="disabled")
        uninstall_btn.configure(state="disabled")
        log("Removing the certificate and hosts entries (admin required)...")

        def worker():
            problems = []
            try:
                if IS_WIN:
                    rc = _windows_elevate_admin_helper("uninstall")
                    if rc != ADMIN_HELPER_OK:
                        problems.append(f"admin helper exited with code {rc}")
                else:
                    if hosts_configured() and not _linux_elevated_remove_hosts():
                        problems.append("no python3 on PATH to edit /etc/hosts")
                    if CERT_PATH.exists():
                        ok, msg = remove_cert_from_dr2_prefix()
                        if not ok:
                            problems.append(msg)
                if hosts_configured():
                    problems.append("the hosts entries are still present")
                if not problems:
                    # Kept on failure: on Linux the file is how a retry finds
                    # the cert to remove.
                    CERT_PATH.unlink(missing_ok=True)
                    KEY_PATH.unlink(missing_ok=True)
            # Everything, here and below: done() has to run, or START and
            # this button stay disabled until a restart.
            except Exception as exc:
                problems.append(str(exc) or repr(exc))

            # On its own, so that neither game's undo can stop the other's.
            restored = None
            try:
                restored = undo_dr1_patch(load_config())
            except Exception as exc:
                problems.append(f"DiRT Rally (2015): {str(exc) or repr(exc)}")

            def done():
                if restored is not None:
                    log(f"Restored the original {restored}.")
                if problems:
                    log("WARNING: not everything was removed: " + "; ".join(problems))
                else:
                    log("Certificate and hosts entries removed.")
                start_btn.configure(state="normal")
                uninstall_btn.configure(state="normal")

            root.after(0, done)

        threading.Thread(target=worker, daemon=True).start()

    uninstall_btn = tk.Button(
        uninstall_card, text="Remove certificate and hosts entries",
        font=(UI_FONT, 8, "bold"),
        bg=ACCENT, fg="#111", activebackground=ACCENT_BRIGHT, activeforeground="#111",
        relief="flat", cursor="hand2", padx=10, pady=2,
        command=_undo_system_changes,
    )
    uninstall_btn.pack(anchor="w", padx=12, pady=(0, 8))

    verbose_logging_var = tk.BooleanVar(
        value=bool(config.get("verbose_logging", False)))
    verbose_card = tk.Frame(advanced_tab, bg=BG_CARD,
                            highlightbackground=BORDER, highlightthickness=1)
    verbose_card.pack(fill="x", padx=20, pady=5)
    tk.Checkbutton(
        verbose_card,
        text="Verbose logging (for support)",
        variable=verbose_logging_var,
        bg=BG_CARD, fg=TEXT, activebackground=BG_CARD, activeforeground=TEXT,
        selectcolor=BG_ELEVATED, font=(UI_FONT, 10),
        highlightthickness=0, bd=0, anchor="w",
    ).pack(fill="x", padx=12, pady=(8, 2))
    tk.Label(
        verbose_card,
        text=("Logs every streaming tick and dispatcher state change. "
              "Leave off unless debugging."),
        font=(UI_FONT, 8), fg=MUTED, bg=BG_CARD, wraplength=ADV_WRAP,
        justify="left", anchor="w",
    ).pack(fill="x", padx=12, pady=(0, 8))

    def _apply_verbose_logging(*_):
        val = bool(verbose_logging_var.get())
        config["verbose_logging"] = val
        save_config(config)
        disp = dispatcher_holder.get("instance")
        if disp is not None:
            disp.verbose_logging = val

    verbose_logging_var.trace_add("write", _apply_verbose_logging)

    # --- RaceNet capture session (support) ---
    # Deliberately not saved to the config: left on by accident it would
    # quietly keep the game on the real Codemasters backend.
    racenet_capture_var = tk.BooleanVar(value=False)
    racenet_capture_dir: dict = {"current": None}
    capture_card = tk.Frame(advanced_tab, bg=BG_CARD,
                            highlightbackground=BORDER, highlightthickness=1)
    capture_card.pack(fill="x", padx=20, pady=5)
    tk.Checkbutton(
        capture_card,
        text="RaceNet capture session",
        variable=racenet_capture_var,
        bg=BG_CARD, fg=TEXT, activebackground=BG_CARD, activeforeground=TEXT,
        selectcolor=BG_ELEVATED, font=(UI_FONT, 10), wraplength=ADV_WRAP - 30,
        highlightthickness=0, bd=0, anchor="w", justify="left",
    ).pack(fill="x", padx=12, pady=(8, 2))
    tk.Label(
        capture_card,
        text=("Only when support asks for it. Applies to the next Start: every "
              "game call is forwarded to the real Codemasters servers and "
              "recorded, so the game plays on your real RaceNet account and "
              "DirtForever clubs and My Team are unavailable meanwhile. "
              "The switch turns itself off when the server stops; press Start "
              "again to get back onto DirtForever. Export packs the recording "
              "with your Steam ticket, session ids and login data removed, "
              "ready to attach to a GitHub issue."),
        font=(UI_FONT, 8), fg=MUTED, bg=BG_CARD, wraplength=ADV_WRAP,
        justify="left", anchor="w",
    ).pack(fill="x", padx=12, pady=(0, 4))
    capture_status_var = tk.StringVar(value="Off")
    tk.Label(capture_card, textvariable=capture_status_var, font=(MONO_FONT, 9),
             fg=TEXT, bg=BG_CARD, anchor="w", justify="left",
             wraplength=ADV_WRAP).pack(fill="x", padx=12)

    def _export_racenet_capture():
        from dr2server.capture_export import export_capture_zip, list_capture_dirs
        source = racenet_capture_dir["current"]
        if source is None or not Path(source).is_dir():
            sessions = list_capture_dirs(CAPTURES_DIR)
            source = sessions[0] if sessions else None
        if source is None:
            log("No RaceNet capture session recorded yet.")
            capture_status_var.set("Nothing recorded yet")
            return
        source = Path(source)
        out_zip = DIRTFOREVER_DIR / f"{source.name}.zip"
        try:
            count = export_capture_zip(source, out_zip)
        except Exception as exc:
            log(f"Could not export {source}: {exc}")
            return
        log(f"Exported {count} captured calls to {out_zip}")
        capture_status_var.set(f"Exported {count} calls: {out_zip}")
        _reveal_in_explorer(out_zip)

    def _export_recent_sessions():
        from dr2server.capture_export import export_recent_captures_zip
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        out_zip = DIRTFOREVER_DIR / f"sessions-{stamp}.zip"
        try:
            count = export_recent_captures_zip(CAPTURES_DIR, out_zip)
        except Exception as exc:
            log(f"Could not export recent sessions: {exc}")
            return
        if not count:
            log("No game calls recorded in the last two days.")
            capture_status_var.set("Nothing recorded in the last two days")
            return
        log(f"Exported {count} calls from the last two days to {out_zip}")
        capture_status_var.set(f"Exported {count} calls: {out_zip}")
        _reveal_in_explorer(out_zip)

    export_row = tk.Frame(capture_card, bg=BG_CARD)
    export_row.pack(anchor="w", padx=12, pady=(4, 8))
    tk.Button(
        export_row, text="Export last 2 days (sanitized)", font=(UI_FONT, 8, "bold"),
        bg=ACCENT, fg="#111", activebackground=ACCENT_BRIGHT, activeforeground="#111",
        relief="flat", cursor="hand2", padx=10, pady=2,
        command=_export_recent_sessions,
    ).pack(side="left", padx=(0, 8))
    tk.Button(
        export_row, text="Export sanitized zip", font=(UI_FONT, 8, "bold"),
        bg=ACCENT, fg="#111", activebackground=ACCENT_BRIGHT, activeforeground="#111",
        relief="flat", cursor="hand2", padx=10, pady=2,
        command=_export_racenet_capture,
    ).pack(anchor="w", padx=12, pady=(4, 8))

    # --- Career trial (support) ---
    # Field overrides for the My Team career answers (issue #68).  Not saved
    # to the config: a leftover trial would keep changing the career answers.
    career_trial_var = tk.StringVar(value="")
    trial_card = tk.Frame(advanced_tab, bg=BG_CARD,
                          highlightbackground=BORDER, highlightthickness=1)
    trial_card.pack(fill="x", padx=20, pady=5)
    tk.Label(trial_card, text="CAREER TRIAL", font=(UI_FONT, 8, "bold"),
             fg=MUTED, bg=BG_CARD).pack(anchor="w", padx=12, pady=(8, 2))
    tk.Label(
        trial_card,
        text=("Only when support asks for it. Field overrides for the My Team "
              "career answers, for example State=4 or AttemptsLeft=0. Apply "
              "takes effect at once, no restart; leave it empty to switch off."),
        font=(UI_FONT, 8), fg=MUTED, bg=BG_CARD, wraplength=ADV_WRAP,
        justify="left", anchor="w",
    ).pack(fill="x", padx=12, pady=(0, 4))
    trial_row = tk.Frame(trial_card, bg=BG_CARD)
    trial_row.pack(fill="x", padx=12, pady=(0, 4))
    tk.Entry(trial_row, textvariable=career_trial_var, font=(MONO_FONT, 9),
             bg=BG_ELEVATED, fg=TEXT, insertbackground=TEXT, relief="flat",
             width=30).pack(side="left", fill="x", expand=True, ipady=3)
    trial_status_var = tk.StringVar(value="Trial off")

    def _apply_career_trial():
        from dr2server.career import describe_trial_overrides, parse_trial_overrides
        text = career_trial_var.get()
        disp = dispatcher_holder.get("instance")
        if disp is not None:
            overrides, ignored = disp.set_career_trial(text)
        else:
            overrides, ignored = parse_trial_overrides(text)
        status = ("Trial active: " + describe_trial_overrides(overrides)) if overrides else "Trial off"
        if ignored:
            status += " (ignored: " + " ".join(ignored) + ")"
        if disp is None and overrides:
            status += ", applies at the next Start"
        trial_status_var.set(status)
        log("Career trial: " + status)

    tk.Button(
        trial_row, text="Apply", font=(UI_FONT, 8, "bold"),
        bg=ACCENT, fg="#111", activebackground=ACCENT_BRIGHT, activeforeground="#111",
        relief="flat", cursor="hand2", padx=10, pady=2,
        command=_apply_career_trial,
    ).pack(side="left", padx=(8, 0))
    tk.Label(trial_card, textvariable=trial_status_var, font=(MONO_FONT, 9),
             fg=TEXT, bg=BG_CARD, anchor="w", justify="left",
             wraplength=ADV_WRAP).pack(fill="x", padx=12, pady=(0, 8))

    # --- Server control ---
    def set_status(running: bool, detail: str = ""):
        if running:
            status_dot.configure(fg=GREEN)
            status_label.configure(text="Running")
            status_detail.configure(text=detail or f"Launch {GAMES[game_var.get()]} to play")
            _lock_game(True)
            start_btn.configure(state="disabled", bg=BG_ELEVATED)
            stop_btn.configure(state="normal", bg=RED, fg=TEXT)
        else:
            status_dot.configure(fg=MUTED)
            status_label.configure(text="Stopped")
            status_detail.configure(text=detail)
            start_btn.configure(state="normal", bg=GREEN)
            stop_btn.configure(state="disabled", bg=BG_ELEVATED, fg=MUTED)
            _lock_game(False)

    # Certificate a patched drt.exe accepts; None to use the regular one.
    dr1_cert: dict = {"current": None}

    def _warn_if_no_dr1_events(client):
        if not client.get_dr1_events():
            root.after(0, lambda: log(
                "WARNING: the website sent no DiRT Rally events, so Online Events will be "
                "empty in the game. To play with events and results kept on this PC only, "
                "press Stop, clear the game token, Save and Start again."))

    def server_worker():
        """Run the game server in a background thread."""
        try:
            # Import and configure server
            cert = config.get("cert_path", str(CERT_PATH))
            key = config.get("key_path", str(KEY_PATH))
            if dr1_cert["current"] is not None:
                cert, key = (str(p) for p in dr1_cert["current"])
            api_url = config.get("api_url", API_URL)
            api_token = config.get("game_token")
            data_root = str(_data_dir())

            from dr2server.capture_export import (
                RACENET_UPSTREAM_IP, new_capture_dir, racenet_server_args)
            racenet_capture = bool(racenet_capture_var.get())
            capture_dir = new_capture_dir(CAPTURES_DIR) if racenet_capture else CAPTURES_DIR
            if racenet_capture:
                racenet_capture_dir["current"] = capture_dir

            sys.argv = [sys.argv[0],
                        "--ssl-cert", cert,
                        "--ssl-key", key,
                        "--data-dir", data_root,
                        "--capture-dir", str(capture_dir)]
            if racenet_capture:
                sys.argv += racenet_server_args()
            if api_url:
                sys.argv += ["--api-url", api_url]
            if api_token:
                sys.argv += ["--api-token", api_token]

            from dr2server.httpd import (
                build_arg_parser, App, ProxyAll, create_server, create_ssl_context)
            import time

            args = build_arg_parser().parse_args()
            from dr2server.api_client import DirtForeverClient
            api_client = None
            if args.api_url:
                api_client = DirtForeverClient(
                    base_url=args.api_url,
                    api_token=getattr(args, 'api_token', None),
                )

            app = App(
                data_root=Path(args.data_dir),
                capture_root=Path(args.capture_dir),
                upstream_ip=args.upstream_ip,
                proxy_methods=ProxyAll() if args.proxy_all else None,
                api_url=args.api_url,
            )
            if api_client:
                app.dispatcher.api_client = api_client
            app.dispatcher.verbose_logging = bool(verbose_logging_var.get())
            if career_trial_var.get().strip():
                app.dispatcher.set_career_trial(career_trial_var.get())
            dispatcher_holder["instance"] = app.dispatcher

            from dr2server.streaming import StreamingWriter
            streaming_writer["instance"] = StreamingWriter(
                app.dispatcher,
                logger=lambda m: root.after(0, lambda msg=m: log(msg)),
                verbose=lambda: bool(verbose_logging_var.get()),
            )
            streaming_writer["instance"].set_enabled(_enabled_files_set())
            streaming_writer["instance"].set_exit_behavior(
                str(config.get("streaming_exit_behavior") or "clear"))
            if config.get("streaming_enabled", False):
                _si = max(2, int(config.get("streaming_interval_seconds", 5) or 5))
                _odir = _overlay_dir()
                streaming_writer["instance"].start(
                    interval=_si, output_dir=_odir,
                )
                root.after(0, lambda iv=_si, d=_odir: log(
                    f"Streaming writer started, {d} every {iv}s"))

            servers = []
            http_server = create_server(args.host, args.port, app)
            servers.append(http_server)

            if args.ssl_cert and args.ssl_key:
                ssl_context = create_ssl_context(args.ssl_cert, args.ssl_key)
                https_server = create_server(args.host, args.https_port, app, ssl_context=ssl_context)
                servers.append(https_server)

            for s in servers:
                threading.Thread(target=s.serve_forever, daemon=True).start()

            server_running.set()
            root.after(0, lambda: set_status(True))
            root.after(0, lambda: log("Server listening on HTTPS :443 and HTTP :8080"))
            if selected_game(config) == GAME_DR1 and api_client and api_token:
                threading.Thread(
                    target=_warn_if_no_dr1_events, args=(api_client,), daemon=True).start()
            if racenet_capture:
                root.after(0, lambda d=capture_dir: log(
                    f"RaceNet capture session: forwarding every call to "
                    f"{RACENET_UPSTREAM_IP} and recording to {d}"))
                root.after(0, lambda d=capture_dir: capture_status_var.set(
                    f"Recording to {d.name}"))

            # Wait until shutdown is requested
            while not shutdown_flag.is_set():
                shutdown_flag.wait(timeout=1.0)

            if streaming_writer["instance"] is not None:
                _writer = streaming_writer["instance"]
                _writer.stop()
                # Clear overlay files on shutdown so streamers' OBS / SimHub
                # text sources go blank when DirtForever isn't running, rather
                # than holding the last race's values. Blanks or deletes the
                # files per the Streaming tab's exit-behavior setting.
                _writer.clear_files()
                streaming_writer["instance"] = None

            for s in servers:
                s.shutdown()
                s.server_close()

            if racenet_capture:
                # One session per tick of the switch: the next Start goes
                # back to DirtForever unless the player ticks it again.
                root.after(0, lambda: racenet_capture_var.set(False))
                root.after(0, lambda d=capture_dir: capture_status_var.set(
                    f"Recorded {d.name}. Press Export sanitized zip. "
                    f"Capture is off again; Start returns to DirtForever."))
                root.after(0, lambda: log(
                    "RaceNet capture session ended; the switch is off again."))

        except Exception:
            import traceback
            err = traceback.format_exc()
            root.after(0, lambda e=err: log(f"Server error:\n{e}"))
        finally:
            server_running.clear()
            root.after(0, lambda: set_status(False))

    def on_start():
        nonlocal config, server_thread
        config = load_config()
        config["game"] = game_var.get()
        start_btn.configure(state="disabled")
        _lock_game(True)
        log(f"Starting DirtForever for {GAMES[game_var.get()]}...")

        dr1_cert["current"] = None
        dr1_exe: Optional[Path] = None
        dr1_picked = False
        if config["game"] == GAME_DR1:
            try:
                dr1_exe = find_dr1_exe(config)
            except Exception as exc:    # or START stays disabled
                log(f"Not started: could not look for drt.exe: {str(exc) or repr(exc)}")
                set_status(False)
                return
            if dr1_exe is None and IS_WIN:
                log("DiRT Rally was not found in your Steam libraries. Please pick drt.exe.")
                picked = filedialog.askopenfilename(
                    title="Where is DiRT Rally's drt.exe?",
                    filetypes=[("DiRT Rally", "drt.exe")])
                if not picked:
                    log("Not started: DirtForever needs drt.exe to set up DiRT Rally.")
                    set_status(False)
                    return
                dr1_exe = Path(picked)
                dr1_picked = True

        def setup_and_start():
            nonlocal config
            try:
                easy_setup = easy_setup_var.get()

                # First, so that a failure leaves the system as it was.
                if dr1_exe is not None:
                    from dr2server import dr1_patch
                    try:
                        dr1_cert["current"], changed = patch_dr1_exe(
                            config, dr1_exe, dr1_picked)
                    except dr1_patch.PatchError as exc:
                        root.after(0, lambda e=exc: log(
                            f"Not started, could not use {dr1_exe}: {e}."))
                        root.after(0, lambda: set_status(False, "drt.exe not patched"))
                        return
                    patch_msg = (dr1_patched_message(dr1_exe) if changed
                                 else "drt.exe is already patched.")
                    root.after(0, lambda m=patch_msg: log(m))
                elif config["game"] == GAME_DR1:
                    root.after(0, lambda m=dr1_no_exe_message(): log(m))

                # The server loads the cert in both modes. Easy Setup replaces a
                # cert as soon as it should go. Manual mode leaves a working one
                # alone, since the player has to trust the new one by hand.
                problem, usable = cert_problem()
                if problem and (easy_setup or not usable):
                    root.after(0, lambda p=problem: log(
                        f"Generating a new TLS certificate ({p})..."))
                    if IS_LINUX and CERT_PATH.exists():
                        ok, msg = remove_cert_from_dr2_prefix()
                        if not ok:
                            root.after(0, lambda m=msg: log(f"Old cert not removed: {m}"))
                    generate_cert()
                    config["cert_path"] = str(CERT_PATH)
                    config["key_path"] = str(KEY_PATH)
                    save_config(config)
                    if not easy_setup and dr1_exe is None:
                        root.after(0, lambda: log(
                            f"WARNING: the game will not connect until you trust {CERT_PATH}. "
                            "See dirtforever.net/install#manual"))
                elif problem:
                    root.after(0, lambda p=problem: log(
                        f"WARNING: the TLS certificate should be replaced: {p}. Turn Easy Setup "
                        f"on for one START, or delete {CERT_PATH}, remove it from your trusted "
                        "root certificates, press START and trust the new one."))

                if not easy_setup:
                    root.after(0, lambda: log(
                        "Easy Setup off - assuming hosts & cert trust are configured manually. "
                        "See dirtforever.net/install#manual"))
                elif IS_WIN:
                    if not hosts_configured() or not cert_trusted():
                        root.after(0, lambda: log("Setting up hosts & cert trust (admin required)..."))
                        rc: Optional[int] = None
                        try:
                            rc = _windows_elevate_admin_helper("start")
                        except subprocess.TimeoutExpired:
                            root.after(0, lambda: log(
                                "WARNING: UAC prompt timed out after 5 minutes."))

                        if not hosts_configured():
                            root.after(0, lambda: log(
                                f"WARNING: Could not configure hosts (helper exit {rc}). "
                                "Did you decline the admin prompt?"))
                        elif not cert_trusted():
                            root.after(0, lambda: log(
                                "WARNING: Hosts configured, but installing the cert into the "
                                "Windows Root store failed. The game will not trust the "
                                "server; see dirtforever.net/install#manual."))
                        elif rc == ADMIN_HELPER_STALE_CERT:
                            root.after(0, lambda: log(
                                "WARNING: Ready to play, but an old DirtForever cert could not "
                                "be removed from the Windows Root store."))
                        elif rc != ADMIN_HELPER_OK:
                            root.after(0, lambda: log(
                                f"WARNING: Hosts configured, but the admin helper exited "
                                f"with code {rc}."))
                        else:
                            root.after(0, lambda: log("Hosts configured, cert trusted."))
                else:
                    # Linux: one pkexec runs setcap (port 443) + writes /etc/hosts.
                    target_bin = _elevation_target_binary()
                    needs_setcap = not has_port_capability(target_bin)
                    needs_hosts = not hosts_configured()
                    if needs_setcap or needs_hosts:
                        helper_python = _system_python_for_helper()
                        if helper_python is None:
                            root.after(0, lambda: log(
                                "WARNING: no python3 on PATH. Install python3 or run setcap "
                                "and the /etc/hosts edit manually - see install docs."))
                        else:
                            steps = []
                            if needs_setcap:
                                steps.append("port-443 capability")
                            if needs_hosts:
                                steps.append("/etc/hosts")
                            root.after(0, lambda s=", ".join(steps): log(
                                f"Authentication required to set up {s}..."))
                            helper = DIRTFOREVER_DIR / "_admin_start.py"
                            helper.write_text(_linux_admin_start_script(target_bin), encoding="utf-8")
                            try:
                                result = subprocess.run(
                                    ["pkexec", str(helper_python), str(helper)],
                                    capture_output=True, text=True,
                                    timeout=ELEVATION_TIMEOUT_SECONDS,
                                )
                            except subprocess.TimeoutExpired:
                                helper.unlink(missing_ok=True)
                                root.after(0, lambda: log(
                                    "WARNING: polkit prompt timed out after 5 minutes."))
                                result = None
                            if result is not None:
                                helper.unlink(missing_ok=True)
                                out = (result.stdout or "").strip()
                                if result.returncode != 0:
                                    err = (result.stderr or out or "no output").strip().splitlines()[-1:] or [""]
                                    root.after(0, lambda e=err[0]: log(
                                        f"WARNING: elevated setup failed ({e}). "
                                        "You can configure /etc/hosts and setcap manually - see install docs."))
                                else:
                                    if out:
                                        root.after(0, lambda o=out: log(o))
                                    root.after(0, lambda: log("Hosts and port-443 capability configured."))
                                    # Re-exec if we just acquired the cap; the
                                    # current process can't use it.
                                    if needs_setcap and has_port_capability(target_bin):
                                        root.after(0, lambda: log(
                                            "Relaunching DirtForever to apply port-443 capability..."))
                                        root.after(1500, _relaunch_with_auto_start)
                                        return

                    # Cert into DR2 prefix (no elevation; user owns the prefix).
                    if config["game"] == GAME_DR2:
                        root.after(0, lambda: log("Installing TLS cert into DR2 Proton prefix..."))
                        ok, msg = install_cert_into_dr2_prefix(CERT_PATH)
                        if ok:
                            root.after(0, lambda m=msg: log(m))
                        else:
                            root.after(0, lambda m=msg: log(f"Cert install: {m}"))

                # Check for token
                if not config.get("game_token"):
                    root.after(0, lambda: log("No game token. Get one at dirtforever.net/dashboard"))
                    webbrowser.open(DASHBOARD_URL)
                    # We'll still start the server - it works without token (local mode)

                # Start server
                shutdown_flag.clear()
                server_thread = threading.Thread(target=server_worker, daemon=True)
                server_thread.start()

            except Exception as exc:
                root.after(0, lambda e=exc: log(f"Setup error: {e}"))
                root.after(0, lambda: set_status(False))

        threading.Thread(target=setup_and_start, daemon=True).start()

    def on_stop():
        stop_btn.configure(state="disabled")
        log("Stopping server...")
        shutdown_flag.set()

        def cleanup():
            # Wait for server to stop
            if server_thread:
                server_thread.join(timeout=5)

            if not easy_setup_var.get():
                root.after(0, lambda: log(
                    "Easy Setup off - leaving hosts unchanged. Remove them manually if desired."))
                root.after(0, lambda: set_status(False, "Stopped"))
                return

            # Remove hosts (needs elevation)
            root.after(0, lambda: log("Removing hosts entries (admin required)..."))
            try:
                if IS_WIN:
                    rc = _windows_elevate_admin_helper("stop")
                    if rc != ADMIN_HELPER_OK:
                        root.after(0, lambda: log(
                            f"WARNING: admin helper exited with code {rc}; "
                            "hosts entries may still be present."))
                elif not _linux_elevated_remove_hosts():
                    root.after(0, lambda: log(
                        "WARNING: no python3 on PATH; cannot remove hosts entries."))
            except subprocess.TimeoutExpired:
                root.after(0, lambda: log(
                    "WARNING: elevation prompt timed out after 5 minutes."))

            if hosts_configured():
                root.after(0, lambda: log(
                    "WARNING: Stopped, but hosts entries are still present; the game "
                    "will not reach RaceNet until they are removed."))
                root.after(0, lambda: set_status(False, "Hosts NOT restored"))
            else:
                root.after(0, lambda: log("Stopped. Game will use RaceNet servers now."))
                root.after(0, lambda: set_status(False, "Hosts restored"))

        threading.Thread(target=cleanup, daemon=True).start()

    start_btn.configure(command=on_start)
    stop_btn.configure(command=on_stop)

    # If we were just relaunched after a successful setcap, click START
    # automatically so the user doesn't have to.
    if os.environ.pop("DIRTFOREVER_AUTO_START", "") == "1":
        root.after(800, on_start)

    def on_close():
        # Quitting with the server up leaves the hosts redirect in place, so
        # the game keeps trying to reach the DirtForever Proxy and can't talk
        # to RaceNet.
        # Only Stop restores the hosts file (it's the elevated path), so warn
        # and default to keeping the window open.
        leftover_hosts = easy_setup_var.get() and hosts_configured()
        if server_running.is_set() or leftover_hosts:
            if server_running.is_set():
                lead = ("The server is still running, and your hosts file still points the game "
                        "at the DirtForever Proxy.")
            else:
                lead = "Your hosts file still points the game at the DirtForever Proxy."
            proceed = messagebox.askyesno(
                "DirtForever",
                f"{lead}\n\n"
                "Click Stop first - that restores your hosts file so DiRT Rally 2.0 can reach "
                "RaceNet again.\n\n"
                "If you exit now, the game won't connect until you reopen DirtForever and press "
                "Stop (or edit your hosts file by hand).\n\n"
                "Exit anyway?",
                icon="warning",
                default="no",
            )
            if not proceed:
                return
            shutdown_flag.set()
            if server_thread:
                server_thread.join(timeout=3)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    _setup_file_logging()
    # Elevated-helper entry: when re-launched via UAC/pkexec with
    # `--admin-helper <op>`, do the privileged work and exit before
    # importing/initializing any Tk machinery. The elevated child must
    # never show a GUI — otherwise users see a phantom second window
    # and the privileged work silently never happens (the original Win11
    # symptom).
    if len(sys.argv) >= 3 and sys.argv[1] == "--admin-helper":
        sys.exit(_run_admin_helper(sys.argv[2]))

    run_gui()
