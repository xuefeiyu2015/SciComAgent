/* Sign-in for the board (replaces the old access-key gate).
 *
 * Supabase Auth does the signing in; the backend (backend/webui/auth.py) checks
 * the token on every /api call. Two ways in:
 *   - an invited colleague: email → magic link (no passwords to keep);
 *   - "Try the demo": an anonymous guest account of one's own, behind a
 *     Cloudflare Turnstile check so a script cannot mint unlimited guests.
 * After sign-in, and on every token refresh, the token is handed to
 * POST /api/auth/session, which sets an HttpOnly cookie — that is what lets
 * <img> tags load a run's images without the token ever sitting in a URL.
 *
 * window.SciAuth:
 *   ready()    resolves once signed in (shows the dialog if not)
 *   token()    the current access token ('' if signed out)
 *   show()     open the sign-in dialog (e.g. on a 401)
 *   sendLink() email a sign-in link (invited users only)
 *   tryDemo()  sign in as a guest
 *   signOut()
 */
(function () {
  'use strict';

  const API = globalThis.SCICOM_API_BASE || '';
  const URL_ = globalThis.SCICOM_SUPABASE_URL || '';
  const ANON = globalThis.SCICOM_SUPABASE_ANON_KEY || '';
  const SITE_KEY = globalThis.SCICOM_TURNSTILE_SITE_KEY || '';
  const zh = (() => {
    try { return (localStorage.getItem('scicom.lang') || navigator.language || '').toLowerCase().startsWith('zh'); }
    catch { return (navigator.language || '').toLowerCase().startsWith('zh'); }
  })();
  const text = zh ? {
    title: '登录', lead: '受邀的同事用邮箱登录；只是看看的话，可以直接试用演示。',
    email: '邮箱', send: '发送登录链接', sent: '登录链接已发到你的邮箱，点开即可进入。',
    or: '或者', demo: '试用演示', demoNote: '演示账号只属于你，可以生成少量内容。',
    notInvited: '这个邮箱还没有被邀请。请联系管理员。', down: '连不上登录服务，请稍后再试。',
    unconfigured: '这个服务器还没有配置登录（SUPABASE_URL）。', checking: '请稍候…',
    demoSignedIn: '你已用 {email} 登录，所以演示链接用的是这个账号。想以访客身份试用，请先退出。',
    signOutForDemo: '退出并试用演示', dismiss: '关闭',
  } : {
    title: 'Sign in', lead: 'Invited colleagues sign in with their email. Just looking? Try the demo.',
    email: 'Email', send: 'Send me a sign-in link', sent: 'A sign-in link is on its way to your inbox.',
    or: 'or', demo: 'Try the demo', demoNote: 'A guest account of your own, with a few free runs.',
    notInvited: 'That email has not been invited yet. Ask the admin for access.', down: 'Cannot reach sign-in. Try again shortly.',
    unconfigured: 'Sign-in is not configured on this server (SUPABASE_URL).', checking: 'One moment…',
    demoSignedIn: 'You are signed in as {email}, so the demo link uses that account. To try it as a guest, sign out first.',
    signOutForDemo: 'Sign out and try the demo', dismiss: 'Dismiss',
  };

  const client = URL_ && ANON && globalThis.supabase
    ? globalThis.supabase.createClient(URL_, ANON, { auth: { persistSession: true, autoRefreshToken: true } })
    : null;

  let resolveReady;
  const readyPromise = new Promise((r) => { resolveReady = r; });
  let veil = null;

  async function handOver(session) {
    if (!session) return;
    try {
      await fetch(API + '/api/auth/session', {
        method: 'POST', credentials: 'include',
        headers: { Authorization: 'Bearer ' + session.access_token },
      });
    } catch { /* images may not load until the next refresh; the API still works */ }
  }

  async function token() {
    if (!client) return '';
    const { data } = await client.auth.getSession();
    return data.session ? data.session.access_token : '';
  }

  function close() {
    if (veil) { veil.remove(); veil = null; }
  }

  function loadTurnstile() {
    if (globalThis.turnstile) return Promise.resolve(globalThis.turnstile);
    return new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
      s.async = true;
      s.onload = () => resolve(globalThis.turnstile);
      s.onerror = () => reject(new Error('turnstile'));
      document.head.append(s);
    });
  }

  async function captchaToken(host) {
    if (!SITE_KEY) return undefined;
    const turnstile = await loadTurnstile();
    // A fresh box each time: the email button and the demo button share one
    // host, and a second widget rendered into the first would be stacked.
    const box = document.createElement('div');
    host.replaceChildren(box);
    return new Promise((resolve, reject) => {
      turnstile.render(box, { sitekey: SITE_KEY, callback: resolve, 'error-callback': () => reject(new Error('captcha')) });
    });
  }

  async function tryDemo(statusNode, captchaHost) {
    if (!client) throw new Error(text.unconfigured);
    if (statusNode) statusNode.textContent = text.checking;
    const host = captchaHost || document.body.appendChild(document.createElement('div'));
    const captcha = await captchaToken(host);
    const { error } = await client.auth.signInAnonymously(captcha ? { options: { captchaToken: captcha } } : undefined);
    if (error) throw error;
  }

  // With CAPTCHA protection on, Supabase needs a token for the email link too.
  async function sendLink(email, captchaHost) {
    if (!client) return { error: new Error(text.unconfigured) };
    const captcha = await captchaToken(captchaHost);
    const options = { shouldCreateUser: false, emailRedirectTo: location.href.split('#')[0] };
    if (captcha) options.captchaToken = captcha;
    return client.auth.signInWithOtp({ email, options });
  }

  function show() {
    if (veil) return;
    veil = document.createElement('div');
    veil.setAttribute('role', 'dialog');
    veil.setAttribute('aria-modal', 'true');
    veil.className = 'auth-veil';
    veil.innerHTML =
      '<form class="auth-card">' +
      '<h2></h2><p class="auth-lead"></p>' +
      '<label class="auth-label"><span></span><input type="email" autocomplete="email" required></label>' +
      '<button type="submit" class="auth-primary"></button>' +
      '<p class="auth-or"></p>' +
      '<button type="button" class="auth-demo"></button><p class="auth-note"></p>' +
      '<div class="auth-captcha"></div>' +
      '<p class="auth-status" role="status"></p></form>';
    const form = veil.querySelector('form');
    form.querySelector('h2').textContent = text.title;
    form.querySelector('.auth-lead').textContent = text.lead;
    form.querySelector('.auth-label span').textContent = text.email;
    form.querySelector('.auth-primary').textContent = text.send;
    form.querySelector('.auth-or').textContent = text.or;
    form.querySelector('.auth-demo').textContent = text.demo;
    form.querySelector('.auth-note').textContent = text.demoNote;
    const status = form.querySelector('.auth-status');
    const input = form.querySelector('input');

    if (!client) status.textContent = text.unconfigured;

    form.onsubmit = async (e) => {
      e.preventDefault();
      if (!client) return;
      status.textContent = text.checking;
      let error;
      try { ({ error } = await sendLink(input.value.trim(), form.querySelector('.auth-captcha'))); }
      catch (err) { error = err; }
      status.textContent = error ? (/signups?|not allowed|not found/i.test(error.message) ? text.notInvited : text.down) : text.sent;
    };
    form.querySelector('.auth-demo').onclick = async () => {
      try { await tryDemo(status, form.querySelector('.auth-captcha')); }
      catch (err) { status.textContent = (err && err.message) || text.down; }
    };
    document.body.append(veil);
    input.focus();
  }

  async function signOut() {
    if (client) await client.auth.signOut();
    try { await fetch(API + '/api/auth/logout', { method: 'POST', credentials: 'include' }); } catch { /* best effort */ }
    location.reload();
  }

  if (client) {
    client.auth.onAuthStateChange((event, session) => {
      if ((event === 'SIGNED_IN' || event === 'TOKEN_REFRESHED' || event === 'INITIAL_SESSION') && session) {
        handOver(session).then(() => { close(); resolveReady(session); });
      }
    });
  }

  // The demo link keeps an account that is already signed in (a real visitor
  // never is). Say so, so a run made from here is not mistaken for a guest's.
  // Signing out reloads the same ?demo=1 address, which then makes the guest.
  function demoWhileSignedIn(email) {
    const bar = document.createElement('div');
    bar.className = 'auth-notice';
    bar.setAttribute('role', 'status');
    const msg = document.createElement('span');
    msg.textContent = text.demoSignedIn.replace('{email}', email || '');
    const out = document.createElement('button');
    out.type = 'button';
    out.textContent = text.signOutForDemo;
    out.onclick = () => signOut();
    const x = document.createElement('button');
    x.type = 'button';
    x.textContent = '×';
    x.setAttribute('aria-label', text.dismiss);
    x.onclick = () => bar.remove();
    bar.append(msg, out, x);
    document.body.append(bar);
  }

  function ready() {
    if (!client) { show(); return readyPromise; }
    client.auth.getSession().then(({ data }) => {
      const demo = new URLSearchParams(location.search).get('demo') === '1';
      if (data.session && demo && !data.session.user.is_anonymous) {
        demoWhileSignedIn(data.session.user.email);
      }
      if (!data.session) {
        // "Try the demo" from the overview page lands here with ?demo=1.
        if (demo) {
          show();
          veil.querySelector('.auth-demo').click();
        } else {
          show();
        }
      }
    });
    return readyPromise;
  }

  globalThis.SciAuth = { ready, token, show, sendLink, tryDemo, signOut };
})();
