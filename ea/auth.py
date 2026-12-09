"""Two gates. The access code protects the whole site, because the site includes an
unrestricted shell on this computer. The instructor PIN additionally protects the dashboard.
Only salted hashes are stored, never the plaintext."""
import base64
import hashlib
import hmac
import os
import secrets
import time

from . import config

SITE_COOKIE = "ea_site"
INSTRUCTOR_COOKIE = "ea_instructor"
SITE_TTL = 30 * 86400
INSTRUCTOR_TTL = 3600
_MAX_FAILURES = 5
_LOCKOUT_SECONDS = 60
_failures = {"count": 0, "until": 0.0}


def _hash(value: str, salt: str) -> str:
    return hashlib.scrypt(value.encode(), salt=base64.b64decode(salt), n=2 ** 14, r=8, p=1).hex()


def _new_salt() -> str:
    return base64.b64encode(os.urandom(16)).decode()


def _store(prefix: str, value: str):
    salt = _new_salt()
    config.update(**{f"{prefix}_hash": _hash(value, salt), f"{prefix}_salt": salt})


def _check(prefix: str, value: str) -> bool:
    stored, salt = config.get(f"{prefix}_hash"), config.get(f"{prefix}_salt")
    return bool(stored and salt) and hmac.compare_digest(_hash(value, salt), stored)


# A 4-digit PIN is only as strong as the limit on guessing it.
def locked_out() -> int:
    return max(0, int(_failures["until"] - time.time()))


def _attempt(ok: bool) -> bool:
    if ok:
        _failures["count"] = 0
    else:
        _failures["count"] += 1
        if _failures["count"] >= _MAX_FAILURES:
            _failures.update(count=0, until=time.time() + _LOCKOUT_SECONDS)
    return ok


# ---------------------------------------------------------------- site access code

def ensure_access_code():
    """First run: generate an access code and leave it in a file only this user can read."""
    if not config.get("cookie_secret"):
        config.update(cookie_secret=secrets.token_hex(32))
    if config.get("access_hash"):
        return None
    code = secrets.token_urlsafe(9)
    set_access_code(code)
    config.ACCESS_CODE_FILE.write_text(code + "\n")
    os.chmod(config.ACCESS_CODE_FILE, 0o600)
    return code


def set_access_code(code: str):
    _store("access", code)
    config.ACCESS_CODE_FILE.unlink(missing_ok=True)  # the generated one is no longer true


def check_access_code(code: str) -> bool:
    return not locked_out() and _attempt(_check("access", code))


# ---------------------------------------------------------------- signed cookies

def make_token(kind: str, ttl: int) -> str:
    expiry = str(int(time.time()) + ttl)
    sig = hmac.new(config.get("cookie_secret", "").encode(), f"{kind}:{expiry}".encode(), hashlib.sha256).hexdigest()
    return f"{expiry}.{sig}"


def valid_token(kind: str, token: str) -> bool:
    try:
        expiry, sig = (token or "").split(".", 1)
        if int(expiry) < time.time():
            return False
    except ValueError:
        return False
    want = hmac.new(config.get("cookie_secret", "").encode(), f"{kind}:{expiry}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, want)


# ---------------------------------------------------------------- instructor PIN

def pin_configured() -> bool:
    return bool(config.get("pin_hash"))


def valid_pin(pin: str) -> bool:
    return isinstance(pin, str) and 4 <= len(pin) <= 6 and pin.isdigit()


def normalize_recovery(code: str) -> str:
    return "".join(ch for ch in code.upper() if ch != "-" and not ch.isspace())


def generate_recovery_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
    return "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3))


def setup_pin(pin: str) -> str:
    """First-time setup: stores the PIN and returns a recovery code to show once."""
    _store("pin", pin)
    recovery = generate_recovery_code()
    _store("recovery", normalize_recovery(recovery))
    return recovery


def verify_pin(pin: str) -> bool:
    return not locked_out() and _attempt(_check("pin", pin))


def reset_pin(recovery: str, new_pin: str) -> bool:
    if not valid_pin(new_pin) or locked_out():
        return False
    if not _attempt(_check("recovery", normalize_recovery(recovery))):
        return False
    _store("pin", new_pin)
    return True
