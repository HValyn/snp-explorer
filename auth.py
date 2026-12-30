"""
Accounts and login for the whole API.

- Accounts live in users.db (config.USERS_DB_PATH). There is no sign-up page: the operator
  creates them with manage_users.py. Passwords are stored as salted scrypt hashes.
- Logging in creates a random session token. The browser holds it in an HttpOnly cookie and the
  database holds only its SHA-256, so logout, a password reset or disabling an account ends
  sessions at once, and there is no secret key to manage.
- init_auth(app) locks EVERY route except PUBLIC_ENDPOINTS, so a new route is private by default.

The frontend and API must share one origin (Vite proxy in dev, a reverse proxy in production). There is
deliberately no CORS, and requests that change something are refused if they come from another origin.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from flask import Blueprint, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

import config

USERS_DB_PATH = config.USERS_DB_PATH
COOKIE_NAME = 'snp_explorer_session'
SESSION_IDLE_SECONDS = 12 * 3600      # logged out after this long without a request
SESSION_TOUCH_SECONDS = 300           # write last_seen at most this often
MAX_FAILURES = 5                      # wrong passwords per username ...
FAILURE_WINDOW_SECONDS = 15 * 60      # ... within this window, then login is refused
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256
USERNAME_PATTERN = re.compile(r'[a-z0-9][a-z0-9._-]{0,31}')

PUBLIC_ENDPOINTS = {'auth.login', 'auth.logout', 'health'}

# Checked when the username doesn't exist, so that takes as long as a wrong password.
_DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


class AuthError(ValueError):
    """A problem the operator can fix (bad username, short password, ...)."""


# ── Storage ──────────────────────────────────────────────────────────────────

@contextmanager
def _db():
    conn = sqlite3.connect(USERS_DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_users_db():
    # Create the file private to this OS user before SQLite writes to it.
    os.close(os.open(USERS_DB_PATH, os.O_CREAT | os.O_RDWR, 0o600))
    with _db() as conn:
        # AUTOINCREMENT: ids are never reused, so jobs can't pass to a later account.
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                disabled INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                last_seen REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS login_attempts (
                username TEXT NOT NULL,
                at REAL NOT NULL
            );
        """)


# ── Accounts (used by manage_users.py) ───────────────────────────────────────

def normalize_username(username: str) -> str:
    return username.strip().lower()


def _hash_new_password(password: str) -> str:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise AuthError(f'Password must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters.')
    return generate_password_hash(password)


def create_user(username: str, password: str) -> int:
    username = normalize_username(username)
    if not USERNAME_PATTERN.fullmatch(username):
        raise AuthError('Username may use letters, digits, ".", "_" and "-" (at most 32 characters).')
    password_hash = _hash_new_password(password)
    try:
        with _db() as conn:
            return conn.execute(
                'INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)',
                (username, password_hash, time.time())).lastrowid
    except sqlite3.IntegrityError:
        raise AuthError(f'User "{username}" already exists.') from None


def get_user(username: str) -> dict:
    with _db() as conn:
        row = conn.execute('SELECT * FROM users WHERE username = ?', (normalize_username(username),)).fetchone()
    if not row:
        raise AuthError(f'No user called "{normalize_username(username)}".')
    return dict(row)


def list_users() -> list[dict]:
    with _db() as conn:
        return [dict(r) for r in conn.execute(
            'SELECT id, username, disabled, created_at FROM users ORDER BY username')]


def set_password(username: str, password: str):
    """Also logs the user out everywhere and lifts a too-many-attempts block."""
    user = get_user(username)
    password_hash = _hash_new_password(password)
    with _db() as conn:
        conn.execute('UPDATE users SET password_hash = ? WHERE id = ?', (password_hash, user['id']))
        conn.execute('DELETE FROM sessions WHERE user_id = ?', (user['id'],))
        conn.execute('DELETE FROM login_attempts WHERE username = ?', (user['username'],))


def set_disabled(username: str, disabled: bool):
    user = get_user(username)
    with _db() as conn:
        conn.execute('UPDATE users SET disabled = ? WHERE id = ?', (int(disabled), user['id']))
        conn.execute('DELETE FROM sessions WHERE user_id = ?', (user['id'],))


# ── Login and sessions ───────────────────────────────────────────────────────

def _register_attempt(username: str) -> bool:
    """
    Records a login attempt; False if there were too many. Counted before the password is
    checked (and cleared on success), so parallel guesses can't slip past the limit.
    """
    now = time.time()
    with _db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM login_attempts WHERE at < ?', (now - FAILURE_WINDOW_SECONDS,))
        count = conn.execute('SELECT COUNT(*) FROM login_attempts WHERE username = ?', (username,)).fetchone()[0]
        if count >= MAX_FAILURES:
            return False
        conn.execute('INSERT INTO login_attempts VALUES (?, ?)', (username, now))
    return True


def verify_password(username: str, password: str) -> dict | None:
    with _db() as conn:
        row = conn.execute('SELECT * FROM users WHERE username = ?', (username,)).fetchone()
    ok = check_password_hash(row['password_hash'] if row else _DUMMY_HASH, password)
    return dict(row) if row and ok and not row['disabled'] else None


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _db() as conn:
        conn.execute('DELETE FROM sessions WHERE last_seen < ?', (now - SESSION_IDLE_SECONDS,))
        conn.execute('INSERT INTO sessions VALUES (?, ?, ?)', (_hash_token(token), user_id, now))
    return token


def session_user(token: str | None) -> dict | None:
    if not token:
        return None
    now = time.time()
    token_hash = _hash_token(token)
    with _db() as conn:
        row = conn.execute(
            'SELECT u.id, u.username, s.last_seen FROM sessions s JOIN users u ON u.id = s.user_id '
            'WHERE s.token_hash = ? AND s.last_seen >= ? AND u.disabled = 0',
            (token_hash, now - SESSION_IDLE_SECONDS)).fetchone()
        if not row:
            return None
        if now - row['last_seen'] > SESSION_TOUCH_SECONDS:
            conn.execute('UPDATE sessions SET last_seen = ? WHERE token_hash = ?', (now, token_hash))
    return {'id': row['id'], 'username': row['username']}


def delete_session(token: str | None):
    if token:
        with _db() as conn:
            conn.execute('DELETE FROM sessions WHERE token_hash = ?', (_hash_token(token),))


# ── Routes ───────────────────────────────────────────────────────────────────

auth_api = Blueprint('auth', __name__, url_prefix='/api/auth')


@auth_api.route('/login', methods=['POST'])
def login():
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    username, password = body.get('username'), body.get('password')
    if not (isinstance(username, str) and isinstance(password, str) and username.strip() and password):
        return jsonify({'error': 'Enter a username and password.'}), 400

    username = normalize_username(username)
    wrong = jsonify({'error': 'Incorrect username or password.'}), 401
    if len(username) > 32 or len(password) > MAX_PASSWORD_LENGTH:
        return wrong
    if not _register_attempt(username):
        return jsonify({'error': 'Too many attempts. Try again in 15 minutes.'}), 429
    user = verify_password(username, password)
    if not user:
        return wrong
    with _db() as conn:
        conn.execute('DELETE FROM login_attempts WHERE username = ?', (username,))

    delete_session(request.cookies.get(COOKIE_NAME))
    resp = jsonify({'username': user['username']})
    # No max_age: the cookie also goes when the browser closes.
    resp.set_cookie(COOKIE_NAME, create_session(user['id']), httponly=True, samesite='Strict',
                    secure=config.COOKIE_SECURE, path='/api')
    return resp


@auth_api.route('/logout', methods=['POST'])
def logout():
    delete_session(request.cookies.get(COOKIE_NAME))
    resp = jsonify({'status': 'ok'})
    resp.delete_cookie(COOKIE_NAME, path='/api', httponly=True, samesite='Strict', secure=config.COOKIE_SECURE)
    return resp


@auth_api.route('/me', methods=['GET'])
def me():
    return jsonify({'username': g.user['username']})


def _guard():
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        origin = request.headers.get('Origin')
        if origin and urlsplit(origin).netloc != request.host:
            return jsonify({'error': 'Cross-origin request refused.'}), 403
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    user = session_user(request.cookies.get(COOKIE_NAME))
    if not user:
        return jsonify({'error': 'Not logged in.'}), 401
    g.user = user
    return None


def _no_store(resp):
    resp.headers.setdefault('Cache-Control', 'no-store')
    return resp


def init_auth(app):
    init_users_db()
    app.register_blueprint(auth_api)
    app.before_request(_guard)
    app.after_request(_no_store)
