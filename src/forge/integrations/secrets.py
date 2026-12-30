"""Credentials, encrypted for this Windows user with DPAPI, one file for each reference.

The database holds only what may be shown about a credential. No value, and nothing about a value, goes into
it, into an error or into a log.
"""

import base64
import ctypes
import json
import os
import re
import sys
import threading
import time
from collections.abc import Iterable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, quote_plus

from ..config import home
from ..context import REDACTED
from ..context import redact as redact_patterns
from ..db import DB, now
from .contract import SECRET_REF, IntegrationErrorCode, IntegrationFailure, SecretInfo, SecretStatus

PREFIX = "secretref://"
MIN_REDACT = 6  # masking anything shorter would blank out ordinary words

# ---- DPAPI

_UI_FORBIDDEN = 0x1


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(function: str, data: bytes, entropy: bytes) -> bytes:
    """CryptProtectData or CryptUnprotectData, for the current user only and never with a window."""
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    call = getattr(crypt32, function)
    call.argtypes = [ctypes.c_void_p] * 5 + [ctypes.c_uint32, ctypes.c_void_p]
    call.restype = ctypes.c_int
    keep = [ctypes.create_string_buffer(data, len(data)), ctypes.create_string_buffer(entropy, len(entropy))]
    source = _Blob(len(data), ctypes.cast(keep[0], ctypes.c_void_p))
    extra = _Blob(len(entropy), ctypes.cast(keep[1], ctypes.c_void_p))
    out = _Blob()
    ok = call(ctypes.byref(source), None, ctypes.byref(extra), None, None, _UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise OSError(f"Windows could not {'protect' if function == 'CryptProtectData' else 'open'} the data")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        ctypes.memset(out.data, 0, out.size)
        kernel32.LocalFree(out.data)


def _patiently(action):
    """Windows refuses to replace or delete a file while another process is reading it."""
    for left in reversed(range(100)):
        try:
            return action()
        except PermissionError:
            if not left:
                raise
            time.sleep(0.02)


def _seal(ref: str, value: str) -> bytes:
    """The file: the reference in clear, so the file can be opened without the database, then the sealed value."""
    name = ref.encode()
    sealed = _dpapi("CryptProtectData", value.encode("utf-8", "surrogatepass"), name)
    return len(name).to_bytes(2, "big") + name + sealed


def _open(data: bytes, ref: str | None = None) -> str:
    """The value in a file. With `ref` given, a file made for another reference does not open."""
    end = 2 + int.from_bytes(data[:2], "big")
    entropy = ref.encode() if ref else data[2:end]
    return _dpapi("CryptUnprotectData", data[end:], entropy).decode("utf-8", "surrogatepass")


def _checked(ref: str) -> str:
    if not isinstance(ref, str) or not re.fullmatch(SECRET_REF, ref):
        # Not repeated: what was passed by mistake may be the secret itself.
        raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, "not a secret reference")
    return ref


# ---- finding values in text

_BASE64 = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/-_")


def _forms(value: str) -> tuple[set[str], set[str]]:
    """How a value can appear: (as text, inside base64)."""
    escaped = {json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]}
    plain = {value, value.replace("\n", "\r\n"), *escaped, *(e.replace("/", "\\/") for e in escaped)}
    raw = value.encode("utf-8", "surrogatepass")
    for encoded in (quote(raw, safe=""), quote(raw), quote_plus(raw)):
        plain.update((encoded, re.sub("%[0-9A-F]{2}", lambda m: m[0].lower(), encoded)))
    if len(raw) >= 8:  # shorter ones are found by chance in hashes
        plain.update((raw.hex(), raw.hex().upper()))
    coded = set()
    # Where the value starts inside a longer text, such as "user:value", changes its base64. These are the
    # characters that depend on the value alone, for each of the three places it can start.
    for shift, first in ((0, 0), (1, 2), (2, 3)):
        padded = b"\0" * shift + raw
        core = base64.b64encode(padded).decode()[first : len(padded) * 8 // 6]
        coded.update((core, core.translate(str.maketrans("+/", "-_"))))
    return plain, coded


def _spans(text: str, needle: str) -> Iterable[tuple[int, int]]:
    at = text.find(needle)
    while at >= 0:
        yield at, at + len(needle)
        at = text.find(needle, at + 1)


def _whole_token(text: str, start: int, end: int) -> tuple[int, int]:
    """The whole base64 word around a match: its edges still carry bits of the value."""
    while start and text[start - 1] in _BASE64:
        start -= 1
    while end < len(text) and (text[end] in _BASE64 or text[end] == "="):
        end += 1
    return start, end


# ---- keys that name credentials

_CREDENTIAL_KEY = re.compile(
    r"(authorization|token|apikey|password|passwd|passphrase|secret|secretkey|accesskey|privatekey|cookies?)$"
)


def _names_credential(key: Any) -> bool:
    return isinstance(key, str) and bool(_CREDENTIAL_KEY.search(re.sub(r"[^a-z]", "", key.lower())))


# ---- the store


class WindowsSecretStore:
    """Implements contract.SecretStore. `redact` and `contains_secret` use files only, so any thread may call them."""

    def __init__(self, db: DB, folder: Path | None = None):
        if sys.platform != "win32":
            raise RuntimeError("Stored credentials need Windows (DPAPI). They do not work on this system.")
        self.db = db
        self.folder = folder or home() / "secrets"
        self.folder.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seen: tuple | None = None
        self._stored: set[str] = set()
        self._handed_out: set[str] = set()  # may still turn up in output after being replaced or revoked
        self._needles: tuple[set[str], set[str]] | None = None

    def path(self, ref: str) -> Path:
        return self.folder / f"{sha256(_checked(ref).encode()).hexdigest()}.bin"

    # ---- reading

    def _read(self, ref: str) -> tuple[SecretInfo, str | None]:
        """What may be shown, and the stored text if there is one that opens."""
        row = self.db.one("SELECT * FROM credential_refs WHERE ref = ?", _checked(ref))
        if row is None:
            return SecretInfo(ref=ref, status=SecretStatus.MISSING), None
        info = SecretInfo(
            ref=ref, kind=row["kind"], status=SecretStatus.CONNECTED, scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"], updated_at=row["updated_at"], used_at=row["used_at"],
        )  # fmt: skip
        value, refresh = None, None
        if row["status"] == SecretStatus.REVOKED:
            info.status = SecretStatus.REVOKED
            return info, None
        try:
            value = _open(_patiently(self.path(ref).read_bytes), ref)
            if info.kind == "oauth":
                refresh = json.loads(value).get("refresh_token")
        except FileNotFoundError:
            info.status = SecretStatus.MISSING
            return info, None
        except (OSError, ValueError, AttributeError):
            info.status = SecretStatus.ERROR
            return info, None
        if info.expires_at and info.expires_at <= datetime.now(UTC):
            info.status = SecretStatus.REFRESH_NEEDED if refresh else SecretStatus.EXPIRED
        return info, value

    def info(self, ref: str) -> SecretInfo:
        return self._read(ref)[0]

    def all(self) -> list[SecretInfo]:
        return [self.info(row["ref"]) for row in self.db.all("SELECT ref FROM credential_refs ORDER BY ref")]

    def _usable(self, ref: str, *, expired_too: bool = False) -> tuple[SecretInfo, str]:
        info, value = self._read(ref)
        code, why, fix = IntegrationErrorCode.AUTH_REQUIRED, "", "Connect it again."
        match info.status:
            case SecretStatus.MISSING:
                why, fix = "no credential is stored", "Add the credential."
            case SecretStatus.ERROR:
                why = "the stored credential cannot be read by this Windows user"
            case SecretStatus.REVOKED:
                code, why = IntegrationErrorCode.AUTH_REVOKED, "the credential was revoked"
            case SecretStatus.EXPIRED | SecretStatus.REFRESH_NEEDED if not expired_too:
                code, why = IntegrationErrorCode.AUTH_EXPIRED, "the credential has expired"
                if info.status == SecretStatus.REFRESH_NEEDED:
                    fix = "Refresh it."
        if why:
            raise IntegrationFailure(code, f"{ref}: {why}", remediation=fix)
        return info, value

    def reveal(self, ref: str) -> str:
        """The value to send. For an OAuth credential this is the access token only."""
        info, value = self._usable(ref)
        if info.kind == "oauth":
            value = json.loads(value)["access_token"]
        with self._lock:
            if value not in self._handed_out:
                self._handed_out.add(value)
                self._needles = None
        self.db.run("UPDATE credential_refs SET used_at = ? WHERE ref = ?", now(), ref)
        return value

    def read_oauth(self, ref: str) -> dict[str, Any]:
        """Both tokens, also when expired. Only for the OAuth flow."""
        info, value = self._usable(ref, expired_too=True)
        if info.kind != "oauth":
            raise IntegrationFailure(IntegrationErrorCode.AUTH_REQUIRED, f"{ref}: not an OAuth credential")
        return json.loads(value)

    # ---- writing

    def put(
        self,
        ref: str,
        value: str,
        *,
        scopes: list[str] = (),
        expires_at: datetime | None = None,
        kind: Literal["token", "oauth"] = "token",
    ) -> None:
        path = self.path(ref)
        if not isinstance(value, str) or not value:
            raise IntegrationFailure(IntegrationErrorCode.INVALID_INPUT, f"{ref}: the value is empty")
        if expires_at and not expires_at.tzinfo:
            expires_at = expires_at.astimezone()  # a time without a zone is the PC's own
        data = _seal(ref, value)
        temp = path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
        # The transaction also keeps two writers of one reference apart.
        with self.db.tx():
            try:
                temp.write_bytes(data)
                _patiently(lambda: os.replace(temp, path))
            finally:
                temp.unlink(missing_ok=True)
            self._record(
                ref,
                kind=kind,
                scopes=json.dumps(list(scopes)),
                status=SecretStatus.CONNECTED,
                expires_at=expires_at.astimezone(UTC).isoformat() if expires_at else None,
            )

    def revoke(self, ref: str) -> None:
        path = self.path(ref)
        with self.db.tx():
            _patiently(lambda: path.unlink(missing_ok=True))
            row = self.db.one("SELECT kind, scopes FROM credential_refs WHERE ref = ?", ref)
            self._record(
                ref,
                kind=row["kind"] if row else "token",
                scopes=row["scopes"] if row else "[]",
                status=SecretStatus.REVOKED,
                expires_at=None,
            )

    def _record(self, ref: str, **values) -> None:
        values["updated_at"] = now()
        cols = ", ".join(values)
        marks = ", ".join("?" * len(values))
        sets = ", ".join(f"{c} = excluded.{c}" for c in values)
        self.db.run(
            f"INSERT INTO credential_refs (ref, {cols}) VALUES (?, {marks}) ON CONFLICT(ref) DO UPDATE SET {sets}",
            ref,
            *values.values(),
        )

    # ---- redaction

    def _current_needles(self) -> tuple[set[str], set[str]]:
        """Every form of every value, rebuilt when a file changed, also by another process."""
        with self._lock:
            files, seen = [], []
            for path in sorted(self.folder.glob("*.bin")):
                try:
                    stat = os.stat(path)
                except OSError:  # deleted just now
                    continue
                files.append(path)
                seen.append((path.name, stat.st_ino, stat.st_mtime_ns, stat.st_size))
            if tuple(seen) != self._seen:
                stored, complete = set(), True
                for path in files:
                    try:
                        value = _open(_patiently(path.read_bytes))
                    except FileNotFoundError:
                        continue
                    except PermissionError:
                        complete = False  # try again next time
                        continue
                    except (OSError, ValueError):
                        continue  # does not open, so it cannot be used either
                    stored.update(_secrets_in(value))
                self._stored, self._needles = stored, None
                self._seen = tuple(seen) if complete else None
            if self._needles is None:
                plain, coded = set(), set()
                for value in self._stored | self._handed_out:
                    if len(value) >= MIN_REDACT:
                        forms = _forms(value)
                        plain |= forms[0]
                        coded |= forms[1]
                self._needles = plain, coded
            return self._needles

    def _found(self, text: str) -> list[tuple[int, int]]:
        plain, coded = self._current_needles()
        found = [span for needle in plain for span in _spans(text, needle)]
        for needle in coded:
            done = 0
            for start, end in _spans(text, needle):
                if start >= done:
                    found.append(_whole_token(text, start, end))
                    done = found[-1][1]
        return sorted(found)

    def contains_secret(self, text: str) -> bool:
        """Whether a stored value is in the text, in any of its forms."""
        return bool(self._found(text))

    def _mask_stored(self, text: str) -> str:
        parts, done = [], 0
        for start, end in self._found(text):
            if start >= done:
                parts += [text[done:start], REDACTED]
            done = max(done, end)
        return "".join([*parts, text[done:]])

    def redact(self, text: str) -> str:
        return redact_patterns(self._mask_stored(text))

    def redact_data(self, obj: Any) -> Any:
        """A copy of parsed data with every value masked, and whatever sits under a credential's name."""
        if isinstance(obj, dict):
            out = {}
            for key, value in obj.items():
                hide = _names_credential(key) and not (
                    value is None
                    or value == ""
                    or isinstance(value, bool)
                    or (isinstance(value, str) and re.fullmatch(SECRET_REF, value))
                )
                key = self.redact(key) if isinstance(key, str) else key
                out[key] = REDACTED if hide else self.redact_data(value)
            return out
        if isinstance(obj, list | tuple):
            return [self.redact_data(item) for item in obj]
        if isinstance(obj, bytes):
            obj = obj.decode("utf-8", "replace")
        return self.redact(obj) if isinstance(obj, str) else obj


def _secrets_in(stored: str) -> list[str]:
    """An OAuth file holds JSON; its two tokens are the secrets."""
    if stored.startswith('{"access_token"'):
        try:
            data = json.loads(stored)
            return [v for k in ("access_token", "refresh_token") if isinstance(v := data.get(k), str)]
        except ValueError:
            pass
    return [stored]


def resolve(store, values: dict[str, str]) -> dict[str, str]:
    """A copy with every secretref:// value replaced by the real one, just before it is used."""
    return {k: store.reveal(v) if v.startswith(PREFIX) else v for k, v in values.items()}
