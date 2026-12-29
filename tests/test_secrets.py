import base64
import json
import logging
import re
import sys
import threading
import time
import traceback
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, quote_plus

import pytest

from forge.context import REDACTED
from forge.db import DB
from forge.integrations.contract import IntegrationErrorCode as Code
from forge.integrations.contract import IntegrationFailure, SecretStatus
from forge.integrations.secrets import WindowsSecretStore, resolve

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows only")

REF, OTHER = "secretref://demo/token", "secretref://demo/other"
VALUE = 'FAKE+value/not real"\\é 1234&='
PAST = datetime.now(UTC) - timedelta(seconds=5)


@pytest.fixture
def db(tmp_path):
    db = DB(tmp_path / "forge.db")
    yield db
    db.close()


@pytest.fixture
def store(db, tmp_path):
    return WindowsSecretStore(db, tmp_path / "secrets")


def failure(call, *args) -> IntegrationFailure:
    with pytest.raises(IntegrationFailure) as caught:
        call(*args)
    return caught.value


def test_round_trip_and_nothing_in_clear(store, db, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    store.put(REF, VALUE, scopes=["read"])
    assert store.reveal(REF) == VALUE
    info = store.info(REF)
    assert (info.status, info.kind, info.scopes) == (SecretStatus.CONNECTED, "token", ["read"])
    assert info.used_at and store.all()[0].ref == REF
    written = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    dump = "\n".join(db.conn.iterdump())
    for part in (VALUE, "FAKE+value"):
        assert part.encode() not in written and part.encode("utf-16-le") not in written
        assert part not in dump + repr(store) + repr(info) + info.model_dump_json() + caplog.text
    assert not list(tmp_path.rglob("*.tmp"))


def test_large_value_and_default_folder(db, tmp_path, monkeypatch):
    monkeypatch.setenv("FORGE_HOME", str(tmp_path / "home"))
    store = WindowsSecretStore(db)
    store.put(REF, "FAKE" * 50_000)
    assert store.reveal(REF) == "FAKE" * 50_000
    assert store.path(REF).parent == tmp_path / "home" / "secrets"


def test_wrong_entropy_and_damage_give_error(store):
    store.put(REF, VALUE)
    store.put(OTHER, "FAKE-other-value")
    store.path(OTHER).write_bytes(store.path(REF).read_bytes())  # sealed for another reference
    assert store.info(OTHER).status == SecretStatus.ERROR
    assert failure(store.reveal, OTHER).error.code == Code.AUTH_REQUIRED
    store.path(OTHER).write_bytes(b"not a sealed file")
    assert store.info(OTHER).status == SecretStatus.ERROR
    assert store.redact(VALUE) == REDACTED


def test_missing_expired_and_revoked(store):
    assert store.info(REF).status == SecretStatus.MISSING
    assert failure(store.reveal, REF).error.code == Code.AUTH_REQUIRED
    store.put(REF, VALUE, expires_at=PAST)
    assert store.info(REF).status == SecretStatus.EXPIRED
    assert failure(store.reveal, REF).error.code == Code.AUTH_EXPIRED
    store.put(REF, json.dumps({"access_token": "FAKE-access", "refresh_token": "FAKE-refresh"}),
              kind="oauth", expires_at=PAST)  # fmt: skip
    assert store.info(REF).status == SecretStatus.REFRESH_NEEDED
    store.revoke(REF)
    assert store.info(REF).status == SecretStatus.REVOKED and not store.path(REF).exists()
    assert failure(store.reveal, REF).error.code == Code.AUTH_REVOKED
    store.put(REF, VALUE, expires_at=datetime.now(UTC) + timedelta(hours=1))
    assert store.reveal(REF) == VALUE


def test_bad_input_is_not_repeated(store):
    for call in (store.info, store.reveal, store.revoke, lambda r: store.put(r, "x")):
        caught = failure(call, VALUE)
        assert "FAKE" not in "".join(traceback.format_exception(caught)) + repr(caught.error)
    assert failure(store.put, REF, "").error.code == Code.INVALID_INPUT


@pytest.mark.parametrize(
    "encode",
    [
        str,
        lambda v: quote(v, safe=""),
        quote,
        quote_plus,
        lambda v: re.sub("%..", lambda m: m[0].lower(), quote(v, safe="")),
        lambda v: json.dumps(v)[1:-1],
        lambda v: json.dumps(v, ensure_ascii=False)[1:-1],
        lambda v: base64.b64encode(v.encode()).decode(),
        lambda v: base64.urlsafe_b64encode(v.encode()).decode().rstrip("="),
        *[
            lambda v, u=u: "Basic " + base64.b64encode(f"{u}:{v}".encode()).decode()
            for u in ("a", "ab", "abc")
        ],
    ],
)
def test_redaction_in_every_form(store, encode):
    store.put(REF, VALUE)
    shown = encode(VALUE)
    text = f"before {shown} after"
    assert store.contains_secret(text)
    hidden = store.redact(text)
    assert hidden in (f"before {REDACTED} after", f"before Basic {REDACTED} after")


def test_redaction_of_short_overlapping_and_pattern_values(store):
    store.put(REF, "abc12")
    assert store.redact("abc12") == "abc12" and not store.contains_secret("abc12")
    store.put(REF, "FAKE-abcdef")
    store.put(OTHER, "abcdef-FAKE2")
    assert store.redact("x FAKE-abcdef-FAKE2 y") == f"x {REDACTED} y"
    assert "ghp_" not in store.redact("ghp_" + "F4KE" * 8)


def test_redact_data(store):
    store.put(REF, VALUE)
    data = {
        "Authorization": "Bearer FAKE", "api-key": "FAKE", "refresh_token": {"a": "FAKE"}, "Set-Cookie": "FAKE",
        "client_secret": REF, "max_tokens": 5, "password": None, "items": [f"got {VALUE}", 3, (b"ok",)],
        VALUE: 1,
    }  # fmt: skip
    assert store.redact_data(data) == {
        "Authorization": REDACTED, "api-key": REDACTED, "refresh_token": REDACTED, "Set-Cookie": REDACTED,
        "client_secret": REF, "max_tokens": 5, "password": None, "items": [f"got {REDACTED}", 3, ["ok"]],
        REDACTED: 1,
    }  # fmt: skip


def test_two_stores_see_each_other(store, tmp_path):
    second_db = DB(tmp_path / "forge.db")
    second = WindowsSecretStore(second_db, tmp_path / "secrets")
    assert second.redact("FAKE-first-value") == "FAKE-first-value"
    store.put(REF, "FAKE-first-value")
    assert second.redact("FAKE-first-value") == REDACTED
    assert second.reveal(REF) == "FAKE-first-value"
    store.put(REF, "FAKE-other-value")
    assert second.redact("FAKE-other-value") == REDACTED
    # A value this process handed out stays masked after it was replaced elsewhere.
    assert second.redact("FAKE-first-value") == REDACTED
    assert store.redact("FAKE-first-value") == "FAKE-first-value"
    second.revoke(REF)
    assert store.info(REF).status == SecretStatus.REVOKED
    second_db.close()


def test_concurrent_writers_and_readers(tmp_path):
    DB(tmp_path / "forge.db").close()
    errors = []

    def work(number):
        db = DB(tmp_path / "forge.db")
        store = WindowsSecretStore(db, tmp_path / "secrets")
        try:
            for i in range(20):
                store.put(REF, f"FAKE-value-{number}-{i}")
                assert store.reveal(REF).startswith("FAKE-value-")
                assert store.contains_secret(store.reveal(REF))
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            db.close()

    threads = [threading.Thread(target=work, args=(n,)) for n in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors


def test_one_megabyte_is_fast(store):
    for n in range(20):
        store.put(f"secretref://demo/n{n}", f"FAKE-value-number-{n:04}")
    text = "an ordinary line of output, nothing here\n" * 26_000 + "FAKE-value-number-0007"
    store.contains_secret("warm up")
    start = time.perf_counter()
    assert store.redact(text).endswith(REDACTED)
    assert time.perf_counter() - start < 3


def test_resolve(store):
    store.put(REF, VALUE)
    assert resolve(store, {"A": REF, "B": "plain"}) == {"A": VALUE, "B": "plain"}
    assert failure(resolve, store, {"A": OTHER}).error.code == Code.AUTH_REQUIRED
