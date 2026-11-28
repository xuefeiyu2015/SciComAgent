"""frontend/static/auth.js — sign-in calls, in node with a fake Supabase and Turnstile.

With CAPTCHA protection on, Supabase refuses every sign-in that carries no
captcha token — the email magic link as well as the anonymous guest.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_AUTH = Path(__file__).resolve().parents[2] / "frontend" / "static" / "auth.js"
_NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(_NODE is None, reason="node is not installed")

_HARNESS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const opts = JSON.parse(process.env.AUTH_OPTS);
const calls = [];
const node = () => ({ children: [], replaceChildren(...c) { this.children = c; }, appendChild(c) { this.children.push(c); return c; } });
globalThis.localStorage = { getItem: () => 'en' };
globalThis.location = { href: 'http://127.0.0.1:8080/board', search: '' };
globalThis.document = { createElement: node, body: node(), head: { append() {} } };
globalThis.SCICOM_SUPABASE_URL = 'https://x.supabase.co';
globalThis.SCICOM_SUPABASE_ANON_KEY = 'anon';
globalThis.SCICOM_TURNSTILE_SITE_KEY = opts.siteKey;
let rendered = 0;
globalThis.turnstile = { render(el, o) { rendered += 1; setTimeout(() => o.callback('tok-' + rendered)); } };
globalThis.supabase = { createClient: () => ({
  auth: {
    onAuthStateChange() {},
    async signInWithOtp(arg) { calls.push(['otp', arg]); return { error: null }; },
    async signInAnonymously(arg) { calls.push(['anon', arg]); return { error: null }; },
  },
}) };
vm.runInThisContext(fs.readFileSync(opts.path, 'utf8'), { filename: 'auth.js' });
(async () => {
  const host = node();
  await globalThis.SciAuth.sendLink('a@b.org', host);
  await globalThis.SciAuth.tryDemo(null, host);
  process.stdout.write(JSON.stringify({ calls, hostChildren: host.children.length }));
})();
"""


def _run(site_key: str) -> dict:
    env = {"AUTH_OPTS": json.dumps({"path": str(_AUTH), "siteKey": site_key})}
    proc = subprocess.run([_NODE, "-e", _HARNESS], env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_email_link_carries_the_captcha_token():
    otp = _run("site")["calls"][0]
    assert otp[0] == "otp"
    assert otp[1]["email"] == "a@b.org"
    assert otp[1]["options"]["captchaToken"] == "tok-1"
    assert otp[1]["options"]["shouldCreateUser"] is False


def test_demo_after_email_gets_a_fresh_token_in_the_same_box():
    out = _run("site")
    assert out["calls"][1] == ["anon", {"options": {"captchaToken": "tok-2"}}]
    assert out["hostChildren"] == 1  # the old widget was replaced, not stacked


def test_without_a_site_key_no_captcha_is_sent():
    otp = _run("")["calls"][0]
    assert "captchaToken" not in otp[1]["options"]


# The demo link opened in a browser that is already signed in keeps that
# account (a real visitor is never signed in) — so say so, instead of letting
# the admin believe a run made from there is a guest's.
_READY_HARNESS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const opts = JSON.parse(process.env.AUTH_OPTS);
const node = (tag) => ({
  tag, children: [], attrs: {}, textContent: '', className: '',
  append(...c) { this.children.push(...c); }, appendChild(c) { this.children.push(c); return c; },
  setAttribute(k, v) { this.attrs[k] = v; }, remove() { this.removed = true; },
});
globalThis.localStorage = { getItem: () => 'en' };
globalThis.location = { href: 'http://127.0.0.1:8080/board' + opts.search, search: opts.search, reload() {} };
globalThis.document = { createElement: node, body: node('body'), head: { append() {} } };
globalThis.SCICOM_SUPABASE_URL = 'https://x.supabase.co';
globalThis.SCICOM_SUPABASE_ANON_KEY = 'anon';
globalThis.supabase = { createClient: () => ({ auth: {
  onAuthStateChange() {},
  async getSession() { return { data: { session: { access_token: 't', user: opts.user } } }; },
} }) };
vm.runInThisContext(fs.readFileSync(opts.path, 'utf8'), { filename: 'auth.js' });
globalThis.SciAuth.ready();
setTimeout(() => {
  const text = (n) => [n.textContent || '', ...(n.children || []).map(text)].join(' ');
  const bars = document.body.children.filter((c) => (c.className || '').includes('auth-notice'));
  process.stdout.write(JSON.stringify({ bars: bars.length, text: bars.map(text).join(' '),
    buttons: bars.flatMap((b) => b.children.filter((c) => c.tag === 'button').length) }));
}, 30);
"""


def _ready(search: str, user: dict) -> dict:
    env = {"AUTH_OPTS": json.dumps({"path": str(_AUTH), "search": search, "user": user})}
    proc = subprocess.run([_NODE, "-e", _READY_HARNESS], env=env, capture_output=True, text=True, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_demo_link_while_signed_in_says_who_you_are():
    out = _ready("?demo=1", {"email": "me@lab.org", "is_anonymous": False})
    assert out["bars"] == 1
    assert "me@lab.org" in out["text"] and "Sign out" in out["text"]
    assert out["buttons"] == [2]  # sign out, dismiss


def test_demo_link_as_a_guest_says_nothing():
    assert _ready("?demo=1", {"email": "", "is_anonymous": True})["bars"] == 0


def test_plain_board_while_signed_in_says_nothing():
    assert _ready("", {"email": "me@lab.org", "is_anonymous": False})["bars"] == 0
