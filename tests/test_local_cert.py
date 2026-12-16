"""The cert players are asked to trust: what it can do, and when it is replaced.

The Windows Root store side runs against the real store in CI, see
integration_admin_helper_exe.py.
"""
from __future__ import annotations

import hashlib
import os
import socket
import ssl
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dirtforever as df
from legacy_cert import write_legacy_cert


@pytest.fixture(autouse=True)
def certs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    certs = tmp_path / "certs"
    monkeypatch.setattr(df, "CERTS_DIR", certs)
    monkeypatch.setattr(df, "CERT_PATH", certs / "dr2server-cert.pem")
    monkeypatch.setattr(df, "KEY_PATH", certs / "dr2server-key.pem")
    return certs


def _load_cert() -> x509.Certificate:
    return x509.load_pem_x509_certificate(df.CERT_PATH.read_bytes())


def _handshake(chain: Path, key: Path, host: str) -> None:
    """TLS handshake with a client that trusts only the cert on disk."""
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=chain, keyfile=key)
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.load_verify_locations(cafile=df.CERT_PATH)
    left, right = socket.socketpair()
    left.settimeout(10)
    right.settimeout(10)

    def serve() -> None:
        try:
            server_ctx.wrap_socket(right, server_side=True).close()
        except OSError:
            pass  # the client refused; it reports why

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        client_ctx.wrap_socket(left, server_hostname=host).close()
    finally:
        left.close()
        thread.join()
        right.close()


def _forge(host: str, directory: Path) -> tuple[Path, Path]:
    """What someone holding the player's key would do: sign a cert for `host`."""
    signer = serialization.load_pem_private_key(df.KEY_PATH.read_bytes(), password=None)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
        .issuer_name(_load_cert().subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .sign(signer, hashes.SHA256())
    )
    chain, key_path = directory / "forged.pem", directory / "forged.key"
    chain.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + df.CERT_PATH.read_bytes())
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    return chain, key_path


@pytest.mark.parametrize("host", df.REDIRECT_DOMAINS)
def test_new_cert_serves_every_redirected_domain(host: str) -> None:
    df.generate_cert()
    _handshake(df.CERT_PATH, df.KEY_PATH, host)


def test_new_cert_cannot_vouch_for_another_site(tmp_path: Path) -> None:
    df.generate_cert()
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(*_forge("bank.example", tmp_path), "bank.example")


def test_the_forgery_works_against_the_legacy_cert(tmp_path: Path) -> None:
    """The hole being closed, and proof that the test above can fail."""
    write_legacy_cert(df.CERT_PATH, df.KEY_PATH)
    _handshake(*_forge("bank.example", tmp_path), "bank.example")


def test_new_cert_is_a_short_lived_tls_server_leaf() -> None:
    df.generate_cert()
    cert = _load_cert()
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    usages = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usages) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert cert.not_valid_after_utc - datetime.now(timezone.utc) <= timedelta(days=365)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_key_is_private_even_when_replacing_a_readable_one() -> None:
    write_legacy_cert(df.CERT_PATH, df.KEY_PATH)
    df.KEY_PATH.chmod(0o664)
    df.generate_cert()
    assert df.KEY_PATH.stat().st_mode & 0o777 == 0o600


def test_fresh_cert_has_no_problem() -> None:
    df.generate_cert()
    assert df.cert_problem() == (None, True)


def test_missing_cert_is_unusable() -> None:
    problem, usable = df.cert_problem()
    assert problem and not usable


def test_legacy_cert_should_go_but_still_works() -> None:
    """Manual mode keeps running on it, so it must count as usable."""
    write_legacy_cert(df.CERT_PATH, df.KEY_PATH)
    problem, usable = df.cert_problem()
    assert problem and "any website" in problem
    assert usable


@pytest.mark.parametrize("days, replace, usable", [
    (df.CERT_RENEW_DAYS + 5, False, True),
    (df.CERT_RENEW_DAYS - 5, True, True),
    (0, True, False),
])
def test_cert_is_renewed_before_it_expires(
    monkeypatch: pytest.MonkeyPatch, days: int, replace: bool, usable: bool,
) -> None:
    monkeypatch.setattr(df, "CERT_VALID_DAYS", days)
    df.generate_cert()
    problem, still_usable = df.cert_problem()
    assert (problem is not None, still_usable) == (replace, usable)


def test_key_from_another_cert_is_unusable() -> None:
    df.generate_cert()
    old_key = df.KEY_PATH.read_bytes()
    df.generate_cert()
    df.KEY_PATH.write_bytes(old_key)
    problem, usable = df.cert_problem()
    assert problem and not usable


def test_garbage_cert_is_unusable() -> None:
    df.generate_cert()
    df.CERT_PATH.write_bytes(b"not a cert")
    problem, usable = df.cert_problem()
    assert problem and not usable


def test_only_our_own_certs_are_recognised_for_removal() -> None:
    df.generate_cert()
    assert df._is_own_cert(df._cert_der())
    write_legacy_cert(df.CERT_PATH, df.KEY_PATH)
    assert df._is_own_cert(df._cert_der())

    # Mentions us, but is someone else's.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Example"),
        x509.NameAttribute(NameOID.COMMON_NAME, "Not DirtForever"),
    ])
    now = datetime.now(timezone.utc)
    other = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(now).not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    assert not df._is_own_cert(other.public_bytes(serialization.Encoding.DER))
    assert not df._is_own_cert(b"DirtForever, but not a cert")


def test_prefix_certutil_adds_by_path_and_removes_by_thumbprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return df.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(df.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(df.subprocess, "run", fake_run)
    df.generate_cert()
    thumbprint = hashlib.sha1(df._cert_der()).hexdigest()

    assert df.install_cert_into_dr2_prefix(df.CERT_PATH)[0]
    assert df.remove_cert_from_dr2_prefix()[0]
    assert calls[0][-4:] == ["certutil", "-addstore", "Root", str(df.CERT_PATH)]
    assert calls[1][-4:] == ["certutil", "-delstore", "Root", thumbprint]
