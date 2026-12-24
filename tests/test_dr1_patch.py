"""Swapping the root certificate inside DiRT Rally's drt.exe.

The real exe cannot be in the repo, so these use a stand-in: random bytes
around a certificate with the name of the one Codemasters shipped.
"""
from __future__ import annotations

import os
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import dirtforever as df
from dr2server import dr1_patch
from tests.gui_scroll_probe import GUI_SOURCE, nested_function_source

DER = serialization.Encoding.DER
BEFORE, AFTER = 5000, 7000


def _root(common_name: str) -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([
        x509.NameAttribute(NameOID.STATE_OR_PROVINCE_NAME, "Warwickshire"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Codemasters Software Ltd"),
        x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "Codemasters Online"),
        x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(timezone.utc)
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=900))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=False)
            .sign(key, hashes.SHA256()).public_bytes(DER))


@pytest.fixture(scope="module")
def original_root() -> bytes:
    return _root(dr1_patch.ORIGINAL_CN)


@pytest.fixture
def exe(tmp_path: Path, original_root: bytes) -> Path:
    path = tmp_path / "game" / "drt.exe"
    path.parent.mkdir()
    path.write_bytes(os.urandom(BEFORE) + original_root + os.urandom(AFTER))
    return path


@pytest.fixture
def certs(tmp_path: Path) -> Path:
    return tmp_path / "certs"


def _patch(exe: Path, certs: Path):
    return dr1_patch.patch(exe, certs, df._write_private_file)


def test_the_game_trusts_the_server_after_the_patch(exe: Path, certs: Path, original_root: bytes) -> None:
    before = exe.read_bytes()
    cert, changed = _patch(exe, certs)
    after = exe.read_bytes()
    assert changed
    size = len(original_root)
    assert len(after) == len(before)
    assert after[:BEFORE] == before[:BEFORE] and after[BEFORE + size:] == before[BEFORE + size:]
    # What the game does: the server's certificate must be issued by this root.
    trusted = x509.load_der_x509_certificate(after[BEFORE:BEFORE + size])
    server = x509.load_pem_x509_certificates(cert.cert_path.read_bytes())[0]
    server.verify_directly_issued_by(trusted)
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(*map(str, cert))
    assert dr1_patch.backup_path(exe).read_bytes() == before
    assert sorted(p.name for p in exe.parent.iterdir()) == ["drt.exe", "drt.exe" + dr1_patch.BACKUP_SUFFIX]


def test_the_key_that_could_issue_more_certificates_is_not_kept(exe: Path, certs: Path) -> None:
    cert, _ = _patch(exe, certs)
    root = x509.load_pem_x509_certificates(cert.cert_path.read_bytes())[1]
    key = serialization.load_pem_private_key(cert.key_path.read_bytes(), None)
    assert key.public_key() != root.public_key()
    assert sorted(p.name for p in certs.iterdir()) == ["dr1-server-cert.pem", "dr1-server-key.pem"]


def test_a_second_start_changes_nothing(exe: Path, certs: Path) -> None:
    first, _ = _patch(exe, certs)
    pem, data = first.cert_path.read_bytes(), exe.read_bytes()
    second, changed = _patch(exe, certs)
    assert not changed and second == first
    assert first.cert_path.read_bytes() == pem and exe.read_bytes() == data


def test_a_steam_update_is_patched_again_with_a_new_backup(
        exe: Path, certs: Path, original_root: bytes) -> None:
    cert, _ = _patch(exe, certs)
    pem = cert.cert_path.read_bytes()
    update = os.urandom(BEFORE + 100) + original_root + os.urandom(AFTER)
    exe.write_bytes(update)
    assert _patch(exe, certs)[1]
    assert dr1_patch.backup_path(exe).read_bytes() == update
    assert cert.cert_path.read_bytes() == pem, "the certificate is still good"


@pytest.mark.parametrize("damage", ["gone", "cut off", "other key"])
def test_unusable_certificate_files_are_replaced(exe: Path, certs: Path, damage: str) -> None:
    original = exe.read_bytes()
    cert, _ = _patch(exe, certs)
    if damage == "gone":
        cert.cert_path.unlink()
    elif damage == "cut off":
        cert.cert_path.write_bytes(cert.cert_path.read_bytes()[:900])
    else:
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cert.key_path.write_bytes(other.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
    assert _patch(exe, certs)[1], "the exe follows the new root"
    assert dr1_patch.backup_path(exe).read_bytes() == original, "never a patched exe"
    assert not _patch(exe, certs)[1]


def test_restore_puts_the_original_back(exe: Path, certs: Path) -> None:
    original = exe.read_bytes()
    assert not dr1_patch.restore(exe), "nothing to undo yet"
    _patch(exe, certs)
    assert dr1_patch.restore(exe)
    assert exe.read_bytes() == original
    assert not dr1_patch.backup_path(exe).exists()


def test_restore_refuses_the_backup_of_another_version(exe: Path, certs: Path) -> None:
    _patch(exe, certs)
    patched = exe.read_bytes()
    dr1_patch.backup_path(exe).write_bytes(b"older" + patched[5:])
    with pytest.raises(dr1_patch.PatchError, match="another version"):
        dr1_patch.restore(exe)
    assert exe.read_bytes() == patched


@pytest.mark.parametrize("content", [b"MZ" + bytes(4000), None])
def test_an_unknown_exe_is_left_alone(exe: Path, certs: Path, content: bytes) -> None:
    data = content or b"MZ" + _root("Somebody Else's Root")
    exe.write_bytes(data)
    with pytest.raises(dr1_patch.PatchError, match="Verify integrity"):
        _patch(exe, certs)
    assert exe.read_bytes() == data and not certs.exists()
    assert not dr1_patch.backup_path(exe).exists()


def test_a_running_game_gives_a_readable_error(
        exe: Path, certs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = exe.read_bytes()
    replace = os.replace

    def locked(src, dst):
        if Path(dst) == exe:
            raise PermissionError(5, "Access is denied")
        replace(src, dst)

    monkeypatch.setattr(dr1_patch.os, "replace", locked)
    with pytest.raises(dr1_patch.PatchError, match="Close DiRT Rally"):
        _patch(exe, certs)
    assert exe.read_bytes() == before
    assert not [p for p in exe.parent.iterdir() if p.name.endswith("-tmp")]


def test_the_exe_is_found_in_a_second_steam_library(tmp_path: Path) -> None:
    steam, games = tmp_path / "Steam", tmp_path / "Games Drive"
    (steam / "steamapps").mkdir(parents=True)
    assert dr1_patch.find_exe([steam]) is None
    escaped = str(games).replace("\\", "\\\\")
    (steam / "steamapps" / "libraryfolders.vdf").write_text(
        f'"libraryfolders"\n{{\n "1"\n {{\n  "path"\t\t"{escaped}"\n }}\n}}\n', encoding="utf-8")
    game = games / "steamapps" / "common" / "DiRT Rally"
    game.mkdir(parents=True)
    (games / "steamapps" / "appmanifest_310560.acf").write_text(
        '"AppState"\n{\n "installdir"\t\t"DiRT Rally"\n}\n', encoding="utf-8")
    assert dr1_patch.find_exe([steam]) is None, "the native Linux version has no drt.exe"
    (game / "drt.exe").write_bytes(b"MZ")
    assert dr1_patch.find_exe([steam]) == game / "drt.exe"


@pytest.fixture
def config_file(certs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(df, "CERTS_DIR", certs)
    monkeypatch.setattr(df, "DIRTFOREVER_DIR", tmp_path)
    monkeypatch.setattr(df, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(dr1_patch, "_steam_roots", list)
    return tmp_path / "config.json"


def test_only_a_picked_exe_that_works_is_remembered(exe: Path, config_file: Path) -> None:
    wrong = exe.with_name("wrong.exe")
    wrong.write_bytes(b"MZ" + bytes(4000))
    with pytest.raises(dr1_patch.PatchError):
        df.patch_dr1_exe(df.load_config(), wrong, picked=True)
    assert df.find_dr1_exe(df.load_config()) is None, "the next START asks again"
    assert df.patch_dr1_exe(df.load_config(), exe, picked=True)[1]
    assert df.find_dr1_exe(df.load_config()) == exe


@pytest.mark.parametrize("windows", [True, False])
def test_a_remembered_exe_that_stops_working_is_forgotten_on_windows(
        exe: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch, windows: bool) -> None:
    monkeypatch.setattr(df, "IS_WIN", windows)
    df.save_config({"dr1_exe_path": str(exe), "game_token": "t"})
    exe.write_bytes(b"MZ" + bytes(4000))
    with pytest.raises(dr1_patch.UnsupportedExeError):
        df.patch_dr1_exe(df.load_config(), exe, picked=False)
    assert ("dr1_exe_path" in df.load_config()) is not windows
    assert df.load_config()["game_token"] == "t"


def test_a_running_game_does_not_make_the_exe_forgotten(
        exe: Path, config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(df, "IS_WIN", True)
    df.save_config({"dr1_exe_path": str(exe)})

    def locked(src, dst):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(dr1_patch.os, "replace", locked)
    with pytest.raises(dr1_patch.PatchError, match="Close DiRT Rally"):
        df.patch_dr1_exe(df.load_config(), exe, picked=False)
    assert df.find_dr1_exe(df.load_config()) == exe


def test_the_log_only_promises_a_backup_that_exists(exe: Path, certs: Path, tmp_path: Path) -> None:
    _patch(exe, certs)
    assert "original is kept as drt.exe" in df.dr1_patched_message(exe)
    # Another install (other certificates) patches it again, without a backup.
    dr1_patch.backup_path(exe).unlink()
    assert _patch(exe, tmp_path / "other")[1]
    message = df.dr1_patched_message(exe)
    assert "no backup" in message and "Verify integrity" in message and "kept" not in message


def test_the_log_tells_a_native_install_from_a_missing_one(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dr1_patch, "_steam_roots", lambda: [tmp_path])
    message = df.dr1_no_exe_message()
    assert message.startswith("WARNING") and "dr1_exe_path" in message and "Proton" in message
    game = tmp_path / "steamapps" / "common" / "DiRT Rally"
    game.mkdir(parents=True)
    (tmp_path / "steamapps" / "appmanifest_310560.acf").write_text(
        '"installdir" "DiRT Rally"', encoding="utf-8")
    message = df.dr1_no_exe_message()
    assert "native Linux version" in message and str(game) in message
    assert "WARNING" not in message


@pytest.fixture
def undo(exe: Path, certs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Press the undo button; returns (log lines, START state, undo state)."""
    monkeypatch.setattr(df, "CERTS_DIR", certs)
    monkeypatch.setattr(df, "find_dr1_exe", lambda config: exe)
    certs.mkdir()
    for name in ("cert", "key"):
        (certs / f"dr2-{name}.pem").write_text("x")

    def press():
        class Button(dict):
            configure = dict.update

        class NowThread:
            def __init__(self, target, daemon):
                self.start = target

        start, button, lines = Button(state="normal"), Button(state="normal"), []
        namespace = {
            **vars(df), "IS_WIN": False, "hosts_configured": lambda: False,
            "remove_cert_from_dr2_prefix": lambda: (True, ""), "load_config": dict,
            "CERT_PATH": certs / "dr2-cert.pem", "KEY_PATH": certs / "dr2-key.pem",
            "start_btn": start, "uninstall_btn": button, "log": lines.append,
            "root": SimpleNamespace(after=lambda ms, call: call()),
            "threading": SimpleNamespace(Thread=NowThread),
        }
        exec(nested_function_source(GUI_SOURCE, "run_gui", "_undo_system_changes"), namespace)
        namespace["_undo_system_changes"]()
        return lines, start["state"], button["state"]

    return press


def test_undo_restores_the_exe_and_deletes_both_games_certificates(undo, exe: Path, certs: Path) -> None:
    original = exe.read_bytes()
    _patch(exe, certs)
    lines, *states = undo()
    assert exe.read_bytes() == original and not list(certs.iterdir())
    assert lines[-1] == "Certificate and hosts entries removed."
    assert states == ["normal", "normal"]


def test_an_unexpected_undo_error_does_not_lock_the_buttons(
        undo, exe: Path, certs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(exe, certs)

    def broken(path):
        raise RuntimeError("surprise")

    monkeypatch.setattr(dr1_patch, "restore", broken)
    lines, *states = undo()
    assert states == ["normal", "normal"]
    assert "not everything was removed" in lines[-1] and "surprise" in lines[-1]
    # DR2's undo went through; the exe is still patched, so its files stay.
    assert sorted(p.name for p in certs.iterdir()) == ["dr1-server-cert.pem", "dr1-server-key.pem"]


def test_the_selected_game_defaults_to_dr2() -> None:
    assert df.selected_game({}) == df.selected_game({"game": "grid"}) == df.GAME_DR2
    assert df.selected_game({"game": "dr1"}) == df.GAME_DR1
