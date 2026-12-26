"""Site watch — cloud website monitor (GitHub Actions every 10 minutes).

Checks:
  1. Each site's front page must answer 200-399 (2 failures in a row before alerting);
  2. Each contact form endpoint must answer an empty JSON POST {} with 400 (2 failures in a row before alerting);
  3. Data feeds (car lists) must return non-empty cars with 200 (2 failures in a row before alerting);
  4. Vercel runtime logs since the last run (if VERCEL_TOKEN is configured): any error/fatal or 5xx is an alert.

An alert goes out when a problem starts and again when it is fixed; an open problem repeats once every 24 hours.
Alerts go to email (Gmail SMTP) and the signed Grok webhook.
"""
import hashlib
import hmac
import json
import os
import smtplib
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
STATE = HERE / 'state.json'
HEARTBEAT = HERE / 'heartbeat.json'
SENDER = os.environ.get('SITEWATCH_FROM') or 'martin@nettsidebyra.com'
TO = os.environ.get('SITEWATCH_TO') or SENDER
WEBHOOK_URL = os.environ.get('GROK_WEBHOOK_URL') or 'https://api2.cursor.sh/automations/webhook/29cb0ffa-86d7-5edd-9199-06acc5242c53'
VERCEL_SCOPE = 'grodemcommerce-2233'
REPEAT_OPEN = 24 * 3600
BA = ZoneInfo('America/Argentina/Buenos_Aires')
OSLO = ZoneInfo('Europe/Oslo')

SITES = [
    # name, front page, form endpoint (empty POST must give 400), Vercel project for logs, car feed
    ('vestmotor.no', 'https://vestmotor.no', 'https://vestmotor.no/api/inquiries', 'vestmotor', None),
    ('vestbilas.no', 'https://vestbilas.no', 'https://vestbilas.no/api/inquiries', 'vestbilas', None),
    ('mbilas.no', 'https://mbilas.no', 'https://mbilas.no/api/inquiries', 'mbilas', 'https://mbilas.no/api/cars'),
    ('sydsvenskabilpartner.se', 'https://sydsvenskabilpartner.se', 'https://sydsvenskabilpartner.se/api/inquiries',
     'sydsvenska-bilpartner', None),
    ('nettsidebyra.no', 'https://nettsidebyra.no', None, 'nettsidebyra', None),
    ('bilvekst.no', 'https://bilvekst.no', None, 'autoscale-website', None),
    ('autoscalenordic.com', 'https://autoscalenordic.com', None, None, None),
    ('autofox.no', 'https://autofox.no', None, None, None),
    ('by1bil.no', 'https://by1bil.no', 'https://by1bil.no/api/inquiries', 'by1bil-site', None),
    ('haugesundblikk.no', 'https://haugesundblikk.no', None, None, None),
    ('namdalautosalg.no', 'https://namdalautosalg.no', None, None, None),
]
IGNORE = ('SECURITY WARNING: The SSL modes',)
UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 15_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15'
NETWORK_CANARIES = ('https://www.google.com', 'https://1.1.1.1')


def http(url, method='GET', body=None, timeout=25, extra_headers=None):
    headers = {'User-Agent': UA, 'Content-Type': 'application/json'}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, method=method, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(400000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(4000)
    except Exception as e:
        return 0, str(e).encode()


def network_ok():
    for url in NETWORK_CANARIES:
        code, _ = http(url, method='HEAD', timeout=10)
        if code > 0:
            return True
    return False


def check_site(name, page, form, feed):
    """Problems keyed by a stable id -> plain description."""
    out = {}
    code, body = http(page)
    if not 200 <= code < 400:
        out[f'{name}:page'] = f'{name} does not load (front page answered {code or "nothing: " + body.decode(errors="replace")[:120]})'
    if form:
        code, body = http(form, 'POST', b'{}')
        if code != 400:
            out[f'{name}:form'] = (
                f'{name} contact form is broken: the form server answered {code or "nothing"} '
                f'instead of 400 to an empty test ({body.decode(errors="replace")[:160]})'
            )
    if feed:
        code, body = http(feed)
        try:
            data = json.loads(body)
            cars = data if isinstance(data, list) else data.get('cars') or data.get('items') or []
        except Exception:
            cars = []
        if code != 200 or not cars:
            out[f'{name}:feed'] = f'{name} car list is empty or failing ({code}: {body.decode(errors="replace")[:160]})'
    return out


def log_errors(project, since, vercel_token):
    """Errors and 5xx in the Vercel logs of one project since `since` (ISO). None if logs could not be read."""
    cmd = [
        'npx', '-y', 'vercel@68.5.0',
        '--token', vercel_token,
        '--scope', VERCEL_SCOPE,
        'logs', '-p', project, '-e', 'production', '-s', since, '-n', '500', '--json',
    ]
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=HERE)
    except subprocess.TimeoutExpired:
        return None
    except Exception:
        return None
    if '"type":"summary"' not in run.stdout:
        return None
    seen = {}
    for line in run.stdout.splitlines():
        try:
            d = json.loads(line).get('data')
        except Exception:
            continue
        if not d:
            continue
        msg = (d.get('message') or '').replace('\n', ' ')
        status = d.get('responseStatusCode') or 0
        if any(x in msg for x in IGNORE):
            continue
        if d.get('level') in ('error', 'fatal') or status >= 500:
            key = f'{(d.get("requestPath") or "")[:60]} | {msg[:90]}'
            t = d.get('timestamp', '')
            n, first, last = seen.get(key, (0, t, t))
            seen[key] = (n + 1, min(first, t), max(last, t))
    return seen


def when(iso):
    t = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    return f'{t.astimezone(BA):%d %b %H:%M} your time ({t.astimezone(OSLO):%H:%M} Norway)'


def repo_run_url():
    server = os.environ.get('GITHUB_SERVER_URL')
    repo = os.environ.get('GITHUB_REPOSITORY')
    run_id = os.environ.get('GITHUB_RUN_ID')
    if server and repo and run_id:
        return f'{server}/{repo}/actions/runs/{run_id}'
    return 'https://github.com/grodeminvest/site-watch/actions'


def send_email(subject, body):
    pw = (os.environ.get('SMTP_PASSWORD') or '').strip()
    if not pw:
        print('  email skipped: SMTP_PASSWORD not set')
        return False
    msg = EmailMessage()
    msg['From'], msg['To'], msg['Subject'] = f'Site watch <{SENDER}>', TO, subject
    msg.set_content(body + f'\n\n(Site watch on GitHub Actions. Run: {repo_run_url()})')
    err = None
    for _ in range(3):
        try:
            with smtplib.SMTP('smtp.gmail.com', 587, timeout=45) as s:
                s.starttls()
                s.login(SENDER, pw)
                s.send_message(msg)
            print('  email sent ok')
            return True
        except Exception as e:
            err = e
            time.sleep(10)
    print(f'  email failed: {type(err).__name__}: {err}')
    return False


def send_webhook(subject, body, kind):
    secret = (os.environ.get('GROK_WEBHOOK_SECRET') or '').strip()
    if not secret:
        print('  webhook skipped: GROK_WEBHOOK_SECRET not set')
        return False
    payload = {
        'subject': subject,
        'text': body,
        'kind': kind,
        'repo_run_url': repo_run_url(),
    }
    raw_body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    last_code = 0
    for attempt in range(3):
        ts = str(int(time.time()))
        signed_payload = f'{ts}.'.encode('utf-8') + raw_body
        sig = hmac.new(secret.encode('utf-8'), signed_payload, hashlib.sha256).hexdigest()
        code, resp = http(
            WEBHOOK_URL,
            method='POST',
            body=raw_body,
            timeout=20,
            extra_headers={'X-Sitewatch-Signature': f't={ts},v1={sig}'},
        )
        last_code = code
        if 200 <= code < 300:
            print(f'  webhook sent ok (HTTP {code})')
            return True
        print(f'  webhook attempt {attempt + 1} failed (HTTP {code}): {resp.decode(errors="replace")[:160]}')
        time.sleep(5)
    print(f'  webhook failed after retries (last HTTP {last_code})')
    return False


def notify(subject, body, kind='alert', dry=False):
    print(f'--- {kind.upper()}: {subject}\n{body}\n')
    if dry:
        return True, True
    email_ok = send_email(subject, body)
    webhook_ok = send_webhook(subject, body, kind)
    return email_ok, webhook_ok


def write_heartbeat(now, started_iso, open_):
    hb = {
        'last_run': int(now),
        'last_run_iso': started_iso,
        'open_problems': len(open_),
        'problems': [rec['text'][:160] for rec in open_.values()],
    }
    HEARTBEAT.write_text(json.dumps(hb, indent=2) + '\n')


def main(dry=False, test_alert=False):
    if test_alert:
        email_ok, webhook_ok = notify(
            'Site watch TEST – ignore',
            'Test alert from the new GitHub Actions Site watch. Nothing is wrong.',
            kind='alert',
            dry=dry,
        )
        if not dry and not (email_ok and webhook_ok):
            sys.exit(1)
        return

    if not network_ok():
        print('Network sanity check failed (both canaries unreachable); skipping run without alerting.')
        return

    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    open_ = state.get('open', {})
    now = time.time()
    since = state.get('logs_since') or (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    started = datetime.now(timezone.utc).isoformat()

    found = {}
    for name, page, form, project, feed in SITES:
        found.update(check_site(name, page, form, feed))

    log_seen = state.get('log_seen', {})
    log_lines = []
    vercel_token = (os.environ.get('VERCEL_TOKEN') or '').strip()
    if vercel_token:
        for name, _, _, project, _ in SITES:
            if not project:
                continue
            errs = log_errors(project, since, vercel_token)
            if errs is None:
                found[f'watch:logs:{project}'] = (
                    f'watcher could not read the Vercel logs for {project} (a watcher problem, not the site)'
                )
                continue
            for key, (n, first, last) in errs.items():
                rec = log_seen.setdefault(f'{name}|{key}', {'last_seen': now, 'last_sent': 0})
                rec['last_seen'] = now
                if not rec['last_sent'] or now - rec['last_sent'] > REPEAT_OPEN:
                    again = ' (still happening)' if rec['last_sent'] else ''
                    log_lines.append(f'{name}: {n}x {key}{again}\n   first {when(first)}, last {when(last)}')
                    rec['last_sent'] = now
    else:
        print('VERCEL_TOKEN not configured; skipping Vercel runtime log checks.')
    log_seen = {k: v for k, v in log_seen.items() if now - v['last_seen'] < 2 * REPEAT_OPEN}

    alerts, fixed = [], []
    for pid, text in found.items():
        rec = open_.get(pid) or {'text': text, 'since': now, 'last_sent': 0, 'strikes': 0}
        rec['text'], rec['strikes'] = text, rec['strikes'] + 1
        need = 3 if pid.startswith('watch:') else 2
        if rec['strikes'] >= need and (not rec['last_sent'] or now - rec['last_sent'] > REPEAT_OPEN):
            alerts.append(text + (' (still not fixed)' if rec['last_sent'] else ''))
            rec['last_sent'] = now
        open_[pid] = rec
    for pid in list(open_):
        if pid not in found:
            if open_[pid]['last_sent']:
                fixed.append(open_[pid]['text'])
            del open_[pid]

    if alerts or log_lines:
        parts = []
        if alerts:
            parts.append('NOT WORKING:\n' + '\n'.join(f'- {a}' for a in alerts))
        if log_lines:
            parts.append('ERRORS IN THE SITE SERVERS (a real visitor hit these):\n' + '\n'.join(f'- {l}' for l in log_lines))
        sites = sorted({a.split(' ')[0] for a in alerts} | {l.split(':')[0] for l in log_lines})
        notify(f'Site problem: {", ".join(sites)}', '\n\n'.join(parts), kind='alert', dry=dry)
    if fixed:
        notify(
            'Fixed: ' + ', '.join(sorted({f.split(' ')[0] for f in fixed})),
            'Working again:\n' + '\n'.join(f'- {f}' for f in fixed),
            kind='fixed',
            dry=dry,
        )
    if not dry:
        STATE.write_text(
            json.dumps({'open': open_, 'log_seen': log_seen, 'logs_since': started, 'last_run': started}, indent=1) + '\n'
        )
        write_heartbeat(now, started, open_)
    print(
        f'{started} checked {len(SITES)} sites, open: {len(open_)}, alerts: {len(alerts)}, '
        f'log errors: {len(log_lines)}, fixed: {len(fixed)}'
    )


if __name__ == '__main__':
    main(dry='--dry' in sys.argv, test_alert='--test-alert' in sys.argv)
