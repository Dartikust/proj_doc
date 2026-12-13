"""Учётные записи, хеши паролей и отзываемые серверные сессии."""
import hashlib
import hmac
import secrets
import sqlite3
import time

from db import _connect

SESSION_COOKIE = "docflow_session"
CSRF_COOKIE = "docflow_csrf"
SESSION_SECONDS = 12 * 60 * 60


def init_auth():
    with _connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'user')),
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
        """)
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return salt.hex() + ":" + digest.hex()


def verify_password(password, encoded):
    salt, expected = encoded.split(":")
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1)
    return hmac.compare_digest(actual.hex(), expected)


def has_users():
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def create_user(username, password, role="user", first_admin=False):
    username = username.strip()
    if not 3 <= len(username) <= 64 or any(c.isspace() for c in username):
        raise ValueError("Логин: от 3 до 64 символов без пробелов.")
    if not 10 <= len(password) <= 256:
        raise ValueError("Пароль должен содержать от 10 до 256 символов.")
    if role not in {"admin", "user"}:
        raise ValueError("Неизвестная роль.")
    encoded = hash_password(password)
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if first_admin:
            if conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise ValueError("Администратор уже создан. Войдите в систему.")
            role = "admin"
        try:
            cursor = conn.execute(
                "INSERT INTO users(username, password_hash, role) VALUES (?, ?, ?)",
                (username, encoded, role),
            )
        except sqlite3.IntegrityError:
            raise ValueError("Этот логин уже используется.") from None
        return cursor.lastrowid


# Вычисление такого же хеша для неизвестного логина сглаживает разницу времени ответа.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(32))


def authenticate(username, password):
    if len(password) > 256:
        return None
    with _connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
    valid = verify_password(password, row["password_hash"] if row else _DUMMY_HASH)
    return dict(row) if row and row["active"] and valid else None


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id):
    token = secrets.token_urlsafe(32)
    with _connect() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                     (_token_hash(token), user_id, int(time.time()) + SESSION_SECONDS))
    return token


def session_user(token):
    if not token or len(token) > 128:
        return None
    with _connect() as conn:
        row = conn.execute("""
            SELECT users.id, users.username, users.role FROM sessions
            JOIN users ON users.id = sessions.user_id
            WHERE token_hash = ? AND expires_at > ? AND users.active = 1
        """, (_token_hash(token), int(time.time()))).fetchone()
    return dict(row) if row else None


def revoke_session(token):
    with _connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token or ""),))


def list_users():
    with _connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id, username, role, active FROM users ORDER BY username COLLATE NOCASE")]


def change_own_password(user_id, current_password, new_password):
    """Меняет пароль после проверки текущего; атомарно отзывает старые сессии."""
    if not 10 <= len(new_password) <= 256:
        raise ValueError("Новый пароль должен содержать от 10 до 256 символов.")
    if not current_password or len(current_password) > 256:
        raise ValueError("Текущий пароль указан неверно.")
    if current_password == new_password:
        raise ValueError("Новый пароль должен отличаться от текущего.")
    encoded = hash_password(new_password)
    token = secrets.token_urlsafe(32)
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT password_hash, active FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user or not user["active"] or not verify_password(current_password, user["password_hash"]):
            raise ValueError("Текущий пароль указан неверно.")
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (encoded, user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                     (_token_hash(token), user_id, int(time.time()) + SESSION_SECONDS))
    return token


def update_user(user_id, role, active, password=""):
    if role not in {"admin", "user"}:
        raise ValueError("Неизвестная роль.")
    if password and not 10 <= len(password) <= 256:
        raise ValueError("Новый пароль должен содержать от 10 до 256 символов.")
    encoded = hash_password(password) if password else None
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not current:
            raise ValueError("Пользователь не найден.")
        count = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1").fetchone()[0]
        if current["role"] == "admin" and current["active"] and count == 1 and (role != "admin" or not active):
            raise ValueError("Нельзя отключить или понизить роль последнего администратора.")
        conn.execute("UPDATE users SET role = ?, active = ?, password_hash = ? WHERE id = ?",
                     (role, int(active), encoded or current["password_hash"], user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
