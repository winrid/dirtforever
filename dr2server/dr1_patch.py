"""Make the Windows build of DiRT Rally (2015) accept the local server.

``drt.exe`` ignores what Windows trusts.  After every answer it asks WinHTTP
for the server's certificate and requires that its issuer is the "Codemasters
Online Root CA" stored inside the exe.  So the stored root is swapped for one
made on this PC, and the server uses a certificate issued by it.  The game
keeps checking certificates, only against another root.

The new root has exactly the size of the old one, so nothing else in the exe
moves.  Its private key is never written to disk: nobody can issue another
certificate the patched game would accept.

The native Linux and macOS versions do not check and need no patch.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, List, NamedTuple, Optional, Tuple

DR1_STEAM_APPID = 310560
EXE_NAME = "drt.exe"
BACKUP_SUFFIX = ".dirtforever-original.bak"

ORIGINAL_CN = "Codemasters Online Root CA"
LOCAL_CN = "DirtForever DR1 Local Root"
SERVER_HOST = "prod.egonet.codemasters.com"
_VALID_DAYS = 3650
_RENEW_DAYS = 30


class PatchError(Exception):
    """Why the game could not be patched, worded for the player."""


class UnsupportedExeError(PatchError):
    """The file itself is the problem: trying it again will not help."""


class Dr1Cert(NamedTuple):
    cert_path: Path     # server certificate followed by its root
    key_path: Path


# ---------------------------------------------------------------------------
# Finding the game
# ---------------------------------------------------------------------------

def _steam_roots() -> List[Path]:
    if sys.platform == "win32":
        import winreg
        roots = []
        for hive, key, value in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    roots.append(Path(winreg.QueryValueEx(handle, value)[0]))
            except OSError:
                pass
        return roots
    home = Path.home()
    return [home / ".steam" / "steam", home / ".local" / "share" / "Steam",
            home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"]


def _install_dirs(steam_roots: Optional[List[Path]]) -> Iterator[Path]:
    """Where Steam says the game is, whichever version of it that is."""
    for root in _steam_roots() if steam_roots is None else steam_roots:
        libraries = [root]
        try:
            vdf = (root / "steamapps" / "libraryfolders.vdf").read_text(
                encoding="utf-8", errors="replace")
            libraries += [Path(p.replace("\\\\", "\\"))
                          for p in re.findall(r'"path"\s+"([^"]+)"', vdf)]
        except OSError:
            pass
        for library in libraries:
            apps = library / "steamapps"
            try:
                manifest = (apps / f"appmanifest_{DR1_STEAM_APPID}.acf").read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                continue
            found = re.search(r'"installdir"\s+"([^"]+)"', manifest)
            yield apps / "common" / (found.group(1) if found else "DiRT Rally")


def find_exe(steam_roots: Optional[List[Path]] = None) -> Optional[Path]:
    """``drt.exe`` of the Steam install, None when there is none."""
    return next((folder / EXE_NAME for folder in _install_dirs(steam_roots)
                 if (folder / EXE_NAME).is_file()), None)


def find_install_dir(steam_roots: Optional[List[Path]] = None) -> Optional[Path]:
    """The game's folder, also when it holds no ``drt.exe`` (native version)."""
    return next((folder for folder in _install_dirs(steam_roots) if folder.is_dir()), None)


# ---------------------------------------------------------------------------
# The root inside the exe
# ---------------------------------------------------------------------------

def _embedded_certs(data: bytes, common_name: str) -> Iterator[Tuple[int, int]]:
    """(offset, size) of every certificate in ``data`` with that subject CN."""
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    needle, seen = common_name.encode("ascii"), set()
    at = data.find(needle)
    while at >= 0:
        # A certificate is a SEQUENCE that starts with another one.
        for start in range(max(0, at - 600), at):
            if data[start:start + 2] != b"\x30\x82" or data[start + 4:start + 6] != b"\x30\x82":
                continue
            size = int.from_bytes(data[start + 2:start + 4], "big") + 4
            if start in seen or start + size <= at:
                continue
            try:
                cert = x509.load_der_x509_certificate(data[start:start + size])
                names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            except ValueError:
                continue
            if any(n.value == common_name for n in names):
                seen.add(start)
                yield start, size
        at = data.find(needle, at + 1)


def _find_root(data: bytes) -> Tuple[int, int, bool]:
    """(offset, size, is the original) of the root the game trusts."""
    originals = list(_embedded_certs(data, ORIGINAL_CN))
    ours = list(_embedded_certs(data, LOCAL_CN))
    if len(originals) + len(ours) != 1:
        raise UnsupportedExeError(
            "this drt.exe is not one DirtForever knows how to patch. If another mod changed it, "
            "use Steam's \"Verify integrity of game files\" and try again")
    offset, size = (originals or ours)[0]
    return offset, size, bool(originals)


# ---------------------------------------------------------------------------
# Certificates
# ---------------------------------------------------------------------------

def _cert_paths(certs_dir: Path) -> Dr1Cert:
    return Dr1Cert(certs_dir / "dr1-server-cert.pem", certs_dir / "dr1-server-key.pem")


def remove_certs(certs_dir: Path) -> None:
    """Delete the server certificate and key.  ``patch`` makes new ones."""
    for path in _cert_paths(certs_dir):
        path.unlink(missing_ok=True)


def _load_root(paths: Dr1Cert, size: int) -> Optional[bytes]:
    """The root (DER) of the certificate on disk, None if it needs replacing."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    try:
        server, root = x509.load_pem_x509_certificates(paths.cert_path.read_bytes())
        key = serialization.load_pem_private_key(paths.key_path.read_bytes(), password=None)
        server.verify_directly_issued_by(root)
        if key.public_key() != server.public_key():
            return None
    except Exception:       # missing, cut off, mixed up: all mean a new one
        return None
    renew_at = datetime.now(timezone.utc) + timedelta(days=_RENEW_DAYS)
    if min(server.not_valid_after_utc, root.not_valid_after_utc) < renew_at:
        return None
    der = root.public_bytes(serialization.Encoding.DER)
    return der if len(der) == size else None


def _ia5(text: bytes) -> bytes:
    n = len(text)
    length = bytes([n]) if n < 128 else b"\x81" + bytes([n]) if n < 256 else (
        b"\x82" + n.to_bytes(2, "big"))
    return b"\x16" + length + text


def _new_root(paths: Dr1Cert, size: int, write_private: Callable[[Path, bytes], None]) -> bytes:
    """Make a root of exactly ``size`` bytes and a server certificate."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID, ObjectIdentifier

    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=2), now + timedelta(days=_VALID_DAYS)
    root_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root_name = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "DirtForever"),
                           x509.NameAttribute(NameOID.COMMON_NAME, LOCAL_CN)])
    serial = int.from_bytes(b"\x40" + os.urandom(15), "big")    # always 16 bytes

    def root_with(padding: int) -> x509.Certificate:
        return (
            x509.CertificateBuilder()
            .subject_name(root_name).issuer_name(root_name)
            .public_key(root_key.public_key()).serial_number(serial)
            .not_valid_before(start).not_valid_after(end)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            # A comment of the length that is missing.
            .add_extension(x509.UnrecognizedExtension(
                ObjectIdentifier("2.16.840.1.113730.1.13"), _ia5(b"." * padding)), critical=False)
            .sign(root_key, hashes.SHA256())
        )

    der = serialization.Encoding.DER
    guess = size - len(root_with(0).public_bytes(der))
    # The length fields grow along with the comment, by a few bytes at most.
    root = next((r for r in map(root_with, range(max(0, guess - 12), max(0, guess + 1)))
                 if len(r.public_bytes(der)) == size), None)
    if root is None:
        raise UnsupportedExeError("could not make a certificate that fits this drt.exe")

    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, SERVER_HOST)]))
        .issuer_name(root_name)
        .public_key(server_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(start).not_valid_after(end)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(SERVER_HOST)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(root_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    paths.cert_path.parent.mkdir(parents=True, exist_ok=True)
    write_private(paths.key_path, server_key.private_bytes(
        pem, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    paths.cert_path.write_bytes(server.public_bytes(pem) + root.public_bytes(pem))
    return root.public_bytes(der)


# ---------------------------------------------------------------------------
# Patching
# ---------------------------------------------------------------------------

def _replace_file(path: Path, data: bytes, like: Path) -> None:
    """Write ``data`` to ``path`` in one step, so it is never half written."""
    tmp = path.with_name(path.name + ".dirtforever-tmp")
    try:
        tmp.write_bytes(data)
        shutil.copymode(like, tmp)
        os.replace(tmp, path)
    except PermissionError as exc:
        raise PatchError(f"no permission to change {path}. Close DiRT Rally if it is running, "
                         "then try again") from exc
    except OSError as exc:
        raise PatchError(f"could not write {path}: {exc}") from exc
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise PatchError(f"could not read {path}: {exc}") from exc


def backup_path(exe: Path) -> Path:
    return exe.with_name(exe.name + BACKUP_SUFFIX)


def patch(exe: Path, certs_dir: Path,
          write_private: Callable[[Path, bytes], None]) -> Tuple[Dr1Cert, bool]:
    """Make ``exe`` trust the certificate in ``certs_dir``, creating it if needed.

    Returns the server certificate to use and whether the exe was changed.
    Safe to call before every start: Steam puts the original back when it
    updates or verifies the game.
    """
    data = _read(exe)
    offset, size, original = _find_root(data)
    paths = _cert_paths(certs_dir)
    root = _load_root(paths, size) or _new_root(paths, size, write_private)
    if data[offset:offset + size] == root:
        return paths, False
    if original:
        backup = backup_path(exe)
        if not backup.is_file() or _read(backup) != data:
            _replace_file(backup, data, exe)
    _replace_file(exe, data[:offset] + root + data[offset + size:], exe)
    return paths, True


def restore(exe: Path) -> bool:
    """Put the original root back.  False when there was nothing to undo."""
    data = _read(exe)
    ours = list(_embedded_certs(data, LOCAL_CN))
    if not ours:
        return False
    backup = backup_path(exe)
    if not backup.is_file():
        raise PatchError(f"{backup.name} is missing. Use Steam's \"Verify integrity of game "
                         "files\" to get the original drt.exe back")
    original = _read(backup)
    offset, size = ours[0]
    if (len(original) != len(data) or original[:offset] != data[:offset]
            or original[offset + size:] != data[offset + size:]):
        raise PatchError(f"{backup.name} is from another version of the game. Use Steam's "
                         "\"Verify integrity of game files\" instead")
    _replace_file(exe, original, exe)
    try:
        backup.unlink()
    except OSError:
        pass
    return True
