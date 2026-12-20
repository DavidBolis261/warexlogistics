"""Recovery for the original Warex administrator, bound to the operator's inbox."""
import hashlib
import html
import os
import secrets
import time
from contextlib import contextmanager

import requests
from sqlalchemy import text


def configured():
    return all(os.getenv(key, '').strip() for key in
               ('WAREX_ADMIN_RECOVERY_EMAIL', 'RESEND_API_KEY', 'EMAIL_FROM_ADDRESS'))


@contextmanager
def transaction(store):
    if hasattr(store, 'engine'):
        with store.engine.begin() as conn:
            yield lambda sql, params: conn.execute(text(sql), params)
    else:
        with store.conn as conn:
            conn.execute('BEGIN IMMEDIATE')
            yield conn.execute


def digest(code, email, salt):
    return hashlib.sha256(f'{code.strip()}|{email}|{salt}'.encode()).hexdigest()


def ensure_table(dm):
    if hasattr(dm.store, 'engine') and os.getenv('WAREX_SCHEMA_MANAGED') == '1':
        return
    dm.access.execute('''CREATE TABLE IF NOT EXISTS admin_recovery (
        username TEXT PRIMARY KEY, token TEXT NOT NULL, issued BIGINT NOT NULL,
        expires BIGINT NOT NULL)''')


def request_code(dm):
    if not configured():
        return False
    ensure_table(dm)
    email = os.environ['WAREX_ADMIN_RECOVERY_EMAIL'].strip()
    admins = dm.access.execute("SELECT username,salt FROM admin_users WHERE role='admin'", read=True)
    if len(admins) != 1:
        return False
    admin = admins[0]
    username = admin['username']
    code = secrets.token_hex(12)
    now = int(time.time())
    params = dict(user=username, token=digest(code, email, admin['salt']), now=now,
                  expires=now+900, cutoff=now-900)
    with transaction(dm.store) as execute:
        result = execute('''INSERT INTO admin_recovery(username,token,issued,expires)
            VALUES (:user,:token,:now,:expires)
            ON CONFLICT(username) DO UPDATE SET token=excluded.token,
            issued=excluded.issued,expires=excluded.expires
            WHERE admin_recovery.issued <= :cutoff''', params)
        if not result.rowcount:
            return True
    try:
        response = requests.post('https://api.resend.com/emails', headers={
            'Authorization': 'Bearer '+os.environ['RESEND_API_KEY']}, json={
            'from': os.environ['EMAIL_FROM_ADDRESS'], 'to': [email],
            'subject': 'Warex Logistics · Administrator password reset',
            'html': f"""<h2>Reset your Warex password</h2>
            <p>Your administrator username is <strong>{html.escape(username)}</strong>.</p>
            <p>Enter this one-time code on the Warex password reset page within 15 minutes.</p>
            <p><code>{code}</code></p>
            <p><a href="https://app.warexlogistics.com.au/?portal=recovery">Open Warex password reset</a></p>
            <p>If you did not request a reset, ignore this message. Never share this code.</p>"""
        }, timeout=12, allow_redirects=False)
        if response.status_code in (200, 201):
            return True
    except requests.RequestException:
        # A timeout can happen after acceptance. Keep the code valid.
        return True
    dm.access.execute('UPDATE admin_recovery SET token=\'\',expires=0,issued=:retry WHERE token=:token',
                      dict(retry=now-840, token=params['token']))
    return False


def reset_password(dm, code, password):
    if not configured() or len(code.strip()) != 24 or not 12 <= len(password) <= 256:
        return False
    ensure_table(dm)
    email = os.environ['WAREX_ADMIN_RECOVERY_EMAIL'].strip()
    admins = dm.access.execute("SELECT username,salt FROM admin_users WHERE role='admin'", read=True)
    if len(admins) != 1:
        return False
    admin = admins[0]
    params = dict(user=admin['username'], old=admin['salt'], now=int(time.time()),
                  token=digest(code, email, admin['salt']))
    with transaction(dm.store) as execute:
        result = execute('''DELETE FROM admin_recovery
            WHERE username=:user AND token=:token AND expires>:now''', params)
        if result.rowcount != 1:
            return False
        params['pw'], params['salt'] = dm._hash_password(password)
        updated = execute("""UPDATE admin_users SET password_hash=:pw,salt=:salt
            WHERE username=:user AND role='admin' AND salt=:old""", params)
        if updated.rowcount != 1:
            return False
        execute('DELETE FROM session_tokens WHERE username=:user', params)
        execute('DELETE FROM login_attempts WHERE username=:user', params)
    return True
