import base64
import hashlib
import hmac
import os
import secrets
import time

PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH", "")
SESSION_SECRET = os.getenv("ADMIN_SESSION_SECRET", "")
SESSION_MAX_AGE = 60 * 60 * 12


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str = PASSWORD_HASH) -> bool:
    try:
        algorithm, salt_hex, digest_hex = stored_hash.split("$", 2)
        if algorithm != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def create_session_token(now=None) -> str:
    timestamp = int(now if now is not None else time.time())
    payload = str(timestamp).encode("ascii")
    signature = hmac.new(SESSION_SECRET.encode("utf-8"), payload, hashlib.sha256).digest()
    token = payload + b"." + signature.hex().encode("ascii")
    return base64.urlsafe_b64encode(token).decode("ascii").rstrip("=")


def verify_session_token(token: str, now=None) -> bool:
    if not token or not SESSION_SECRET:
        return False
    try:
        padded = token + "=" * (-len(token) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload, signature_hex = decoded.rsplit(b".", 1)
        signature = bytes.fromhex(signature_hex.decode("ascii"))
        issued = int(payload.decode("ascii"))
        current = int(now if now is not None else time.time())
        if issued > current or current - issued > SESSION_MAX_AGE:
            return False
        expected = hmac.new(SESSION_SECRET.encode("utf-8"), payload, hashlib.sha256).digest()
        return hmac.compare_digest(signature, expected)
    except (ValueError, TypeError, UnicodeDecodeError):
        return False


def config_ready() -> bool:
    return bool(PASSWORD_HASH and SESSION_SECRET)


if __name__ == "__main__":
    import getpass
    from pathlib import Path

    password = getpass.getpass("Set dashboard admin password: ")
    if len(password) < 12:
        raise SystemExit("Use at least 12 characters.")

    env_path = Path(__file__).resolve().parent / ".env"
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    settings = {
        "ADMIN_PASSWORD_HASH": hash_password(password),
        "ADMIN_SESSION_SECRET": secrets.token_urlsafe(48),
    }
    updated = set()
    output = []
    for line in lines:
        key = line.partition("=")[0]
        if key in settings:
            output.append(f"{key}={settings[key]}")
            updated.add(key)
        else:
            output.append(line)
    output.extend(f"{key}={value}" for key, value in settings.items() if key not in updated)
    env_path.write_text("\n".join(output) + "\n", encoding="utf-8")
    try:
        env_path.chmod(0o600)
    except OSError:
        pass
    print("Admin password hash and session secret saved to .env. Restart IshmartShop to apply.")
