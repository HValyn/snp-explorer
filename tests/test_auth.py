"""Tests for accounts, login, the lock on every route, and private batch jobs."""
import os
import sqlite3
import stat
import time

import pytest

import app as appmod
import auth
import jobs
import manage_users

PW = 'correct horse'


@pytest.fixture
def users(tmp_path, monkeypatch):
    """An empty accounts DB with ana and ben."""
    monkeypatch.setattr(auth, 'USERS_DB_PATH', str(tmp_path / 'users.db'))
    auth.init_users_db()
    return {name: auth.create_user(name, PW) for name in ('ana', 'ben')}


def new_client():
    return appmod.app.test_client()


def log_in(client, username='ana', password=PW, **kwargs):
    return client.post('/api/auth/login', json={'username': username, 'password': password}, **kwargs)


@pytest.fixture
def ana(users):
    client = new_client()
    assert log_in(client).status_code == 200
    return client


@pytest.fixture
def ben(users):
    client = new_client()
    assert log_in(client, 'ben').status_code == 200
    return client


# ── The lock ─────────────────────────────────────────────────────────────────

def test_every_route_needs_login_except_the_public_ones(users):
    client, open_routes = new_client(), set()
    for rule in appmod.app.url_map.iter_rules():
        url = rule.rule
        for name in rule.arguments:
            conv = rule._converters[name].__class__.__name__
            url = url.replace(f'<int:{name}>' if conv == 'IntegerConverter' else f'<{name}>', '1')
        for method in rule.methods - {'HEAD', 'OPTIONS'}:
            if rule.endpoint in auth.PUBLIC_ENDPOINTS:
                open_routes.add(rule.rule)
            elif rule.endpoint != 'static':
                assert client.open(url, method=method).status_code == 401, (method, url)
    assert open_routes == {'/api/health', '/api/auth/login', '/api/auth/logout'}


def test_unknown_url_needs_login(users):
    assert new_client().get('/api/nope').status_code == 401


def test_no_cors_headers(ana):
    r = ana.get('/api/auth/me', headers={'Origin': 'http://evil.example'})
    assert 'Access-Control-Allow-Origin' not in r.headers


@pytest.mark.parametrize('origin, status', [
    ('http://localhost', 200), ('http://localhost:8080', 403), ('http://evil.example', 403), ('null', 403)])
def test_changes_from_another_origin_are_refused(users, origin, status):
    assert log_in(new_client(), headers={'Origin': origin}).status_code == status


# ── Login and logout ─────────────────────────────────────────────────────────

def test_login_sets_a_protected_cookie(users):
    client = new_client()
    r = log_in(client, ' ANA ')     # case and surrounding spaces don't matter
    assert r.get_json() == {'username': 'ana'}
    cookie = r.headers['Set-Cookie']
    assert 'HttpOnly' in cookie and 'SameSite=Strict' in cookie and 'Secure' not in cookie
    assert client.get('/api/auth/me').get_json() == {'username': 'ana'}


def test_secure_cookie_when_configured(users, monkeypatch):
    monkeypatch.setattr(auth.config, 'COOKIE_SECURE', True)
    assert 'Secure' in log_in(new_client()).headers['Set-Cookie']


def test_wrong_password_and_unknown_user_look_the_same(users):
    a, b = log_in(new_client(), 'ana', 'wrong-pass'), log_in(new_client(), 'nobody', 'wrong-pass')
    assert (a.status_code, a.get_json()) == (b.status_code, b.get_json())
    assert a.status_code == 401


@pytest.mark.parametrize('body', [None, [], {}, {'username': 'ana'}, {'username': 1, 'password': 2},
                                  {'username': ' ', 'password': 'x'}])
def test_malformed_login_is_400(users, body):
    assert new_client().post('/api/auth/login', json=body).status_code == 400


def test_logout_ends_the_session_on_the_server(ana):
    token = ana.get_cookie(auth.COOKIE_NAME, path='/api').value
    assert ana.post('/api/auth/logout').status_code == 200
    thief = new_client()
    thief.set_cookie(auth.COOKIE_NAME, token, path='/api')
    assert thief.get('/api/auth/me').status_code == 401


def test_idle_session_expires(ana):
    with auth._db() as conn:
        conn.execute('UPDATE sessions SET last_seen = ?', (time.time() - auth.SESSION_IDLE_SECONDS - 1,))
    assert ana.get('/api/auth/me').status_code == 401


def test_activity_extends_the_session(ana):
    with auth._db() as conn:
        conn.execute('UPDATE sessions SET last_seen = last_seen - 3600')
    ana.get('/api/auth/me')
    with auth._db() as conn:
        assert time.time() - conn.execute('SELECT last_seen FROM sessions').fetchone()[0] < 60


def test_too_many_wrong_passwords(users, monkeypatch):
    for _ in range(auth.MAX_FAILURES):
        assert log_in(new_client(), password='wrong-pass').status_code == 401
    assert log_in(new_client()).status_code == 429           # even the right one, for now
    assert log_in(new_client(), 'ben').status_code == 200    # others are unaffected
    monkeypatch.setattr(auth, 'FAILURE_WINDOW_SECONDS', 0)
    assert log_in(new_client()).status_code == 200


def test_successful_logins_do_not_count_as_failures(users):
    for _ in range(auth.MAX_FAILURES + 1):
        assert log_in(new_client()).status_code == 200


# ── Accounts ─────────────────────────────────────────────────────────────────

def test_secrets_are_not_stored_in_plain_text(ana, users):
    token = ana.get_cookie(auth.COOKIE_NAME, path='/api').value
    raw = open(auth.USERS_DB_PATH, 'rb').read()
    assert PW.encode() not in raw and token.encode() not in raw
    assert stat.S_IMODE(os.stat(auth.USERS_DB_PATH).st_mode) == 0o600


def test_new_password_logs_out_and_lifts_the_block(ana):
    for _ in range(auth.MAX_FAILURES):
        log_in(new_client(), password='wrong-pass')
    auth.set_password('ana', 'another password')
    assert ana.get('/api/auth/me').status_code == 401
    assert log_in(new_client()).status_code == 401
    assert log_in(new_client(), password='another password').status_code == 200


def test_disabled_account(ana):
    auth.set_disabled('ana', True)
    assert ana.get('/api/auth/me').status_code == 401
    assert log_in(new_client()).status_code == 401
    auth.set_disabled('ana', False)
    assert log_in(new_client()).status_code == 200


@pytest.mark.parametrize('name, password', [('ana', PW), ('a b', PW), ('', PW), ('x' * 33, PW), ('new', 'short')])
def test_create_user_rejects(users, name, password):
    with pytest.raises(auth.AuthError):
        auth.create_user(name, password)


# ── Private batch jobs ───────────────────────────────────────────────────────

JOB_PATHS = ('status', 'result', 'leaderboard', 'export.csv', 'variant/chr1/5/A')


def test_jobs_are_private_to_their_owner(tmp_jobs, ana, ben, monkeypatch):
    monkeypatch.setattr(jobs, 'run_job_in_background', lambda *a, **k: None)
    for body in ({'rsids': ['rs1']}, {'variants': [{'chrom': '1', 'pos': 5, 'ref': 'C', 'alt': 'A'}]}):
        job_id = ana.post('/api/v2/batch/upload', json=body).get_json()['job_id']
        assert ana.get(f'/api/v2/batch/{job_id}/status').status_code == 200
        for path in JOB_PATHS:
            assert ben.get(f'/api/v2/batch/{job_id}/{path}').status_code == 404, path


def test_old_job_store_is_upgraded_and_assigned(tmp_path, users, ana, monkeypatch, capsys):
    db = tmp_path / 'old_jobs.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT NOT NULL, stage TEXT, '
                     'progress REAL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL, '
                     'input_count INTEGER, error_message TEXT, result_path TEXT)')
        conn.execute("INSERT INTO jobs (id, status, created_at, updated_at) VALUES ('old', 'done', 1, 1)")
    monkeypatch.setattr(jobs, 'JOBS_DB_PATH', str(db))
    jobs.init_jobs_db()
    jobs.init_jobs_db()     # safe to repeat
    assert ana.get('/api/v2/batch/old/status').status_code == 404

    monkeypatch.chdir(tmp_path)   # the command changes directory; restore it afterwards
    assert manage_users.main(['assign-jobs', 'ana']) == 0
    assert '1 job(s)' in capsys.readouterr().out
    assert ana.get('/api/v2/batch/old/status').status_code == 200


# ── manage_users.py ──────────────────────────────────────────────────────────

def test_manage_users_commands(users, monkeypatch, capsys):
    monkeypatch.setattr(manage_users.getpass, 'getpass', lambda prompt: 'a new password')
    assert manage_users.main(['add', 'Cleo']) == 0
    assert log_in(new_client(), 'cleo', 'a new password').status_code == 200
    assert manage_users.main(['passwd', 'ana']) == 0
    assert log_in(new_client(), 'ana', 'a new password').status_code == 200
    assert manage_users.main(['disable', 'cleo']) == 0
    assert manage_users.main(['list']) == 0
    assert 'DISABLED' in capsys.readouterr().out
    assert manage_users.main(['enable', 'nobody']) == 1


def test_manage_users_password_mismatch(users, monkeypatch):
    answers = iter(['password-one', 'password-two'])
    monkeypatch.setattr(manage_users.getpass, 'getpass', lambda prompt: next(answers))
    assert manage_users.main(['add', 'cleo']) == 1
    assert len(auth.list_users()) == 2
