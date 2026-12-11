// VIVATLAS demo for Mozilla's add-on reviewers: a small stand-in that answers the
// clipper's /api/ext calls the way a VIVATLAS server does, with one account and a page
// listing the clips that arrived. It is not VIVATLAS itself, which is self-hosted:
// https://github.com/bobpanil/VIVATLAS
//
// Bindings: CLIPS (KV). Secrets: REVIEWER_EMAIL, REVIEWER_PASSWORD, SESSION_SECRET.
// Sessions are signed tokens (no store); signing out writes the session id to KV so the
// token stops working. Clips live in one KV key per account, newest first.

const COOKIE = 'vivatlas_session';
const SESSION_DAYS = 30;
const CLIP_DAYS = 14;
const MAX_CLIPS = 50;
const MAX_TEXT = 20000;
const REPO = 'https://github.com/bobpanil/VIVATLAS';

export default {
  async fetch(request, env) {
    const path = new URL(request.url).pathname;
    const method = request.method;
    try {
      if (path.startsWith('/api/ext/')) return await api(request, env, path.slice('/api/ext'.length), method);
      if (path === '/login') return method === 'POST' ? await webLogin(request, env) : loginPage('');
      if (path === '/logout' && method === 'POST') return await webLogout(request, env);
      if (path === '/') return await home(request, env);
      return new Response('Not found', { status: 404 });
    } catch (e) {
      return json({ ok: false, error: 'Something went wrong on the server.' }, 500);
    }
  },
};

// --- the clipper's API -------------------------------------------------------

async function api(request, env, route, method) {
  if (route === '/login' && method === 'POST') {
    const body = await readJson(request);
    if (!(await credentialsMatch(env, body.email, body.password))) {
      await sleep(400);
      return json({ ok: false, error: 'Invalid email or password.' }, 401);
    }
    const token = await makeToken(env, env.REVIEWER_EMAIL);
    return json(
      { ok: true, token, user: userJson(env), mfa_required: false },
      200,
      { 'Set-Cookie': sessionCookie(token, SESSION_DAYS * 86400) },
    );
  }
  if (route === '/mfa' && method === 'POST') {
    // The demo account has no two-step code, so there is never a ticket to redeem.
    return json({ ok: false, error: 'That code did not work.', expired: true }, 401);
  }
  if (route === '/qr' && method === 'POST') {
    return json({ ok: false, error: 'That code is not valid.' }, 401);
  }

  const session = await currentSession(request, env);
  if (route === '/logout' && method === 'POST') {
    if (session) await revoke(env, session);
    return json({ ok: true }, 200, { 'Set-Cookie': sessionCookie('', 0) });
  }
  if (!session) return json({ ok: false, error: 'Sign in first.' }, 401);

  if (route === '/session' && method === 'GET') {
    return json({ ok: true, user: userJson(env) });
  }
  if (route === '/add' && method === 'POST') {
    const body = await readJson(request);
    const url = String(body.url || '').trim().slice(0, 2000);
    const title = String(body.title || '').trim().slice(0, 300);
    const text = String(body.text || '').slice(0, MAX_TEXT);
    if (!url && !text.trim()) {
      return json({ ok: false, error: 'Open a page or paste a link first.' }, 400);
    }
    const clips = await loadClips(env, session.email);
    const id = Date.now();
    clips.unshift({ id, url, title, text, shared: Boolean(body.shared), at: new Date(id).toISOString() });
    await env.CLIPS.put(clipsKey(session.email), JSON.stringify(clips.slice(0, MAX_CLIPS)), {
      expirationTtl: CLIP_DAYS * 86400,
    });
    return json({ ok: true, kind: 'processing', job_id: id, queued_ahead: 0 });
  }
  return json({ ok: false, error: 'Not found.' }, 404);
}

function userJson(env) {
  return { email: env.REVIEWER_EMAIL, name: 'Mozilla reviewer', is_admin: false };
}

// --- web pages -----------------------------------------------------------------

async function webLogin(request, env) {
  const form = await request.formData();
  if (!(await credentialsMatch(env, form.get('email'), form.get('password')))) {
    await sleep(400);
    return loginPage('Invalid email or password.', 401);
  }
  const token = await makeToken(env, env.REVIEWER_EMAIL);
  return new Response(null, {
    status: 303,
    headers: { Location: '/', 'Set-Cookie': sessionCookie(token, SESSION_DAYS * 86400) },
  });
}

async function webLogout(request, env) {
  const session = await currentSession(request, env);
  if (session) await revoke(env, session);
  return new Response(null, {
    status: 303,
    headers: { Location: '/login', 'Set-Cookie': sessionCookie('', 0) },
  });
}

async function home(request, env) {
  const session = await currentSession(request, env);
  if (!session) return new Response(null, { status: 303, headers: { Location: '/login' } });
  const clips = await loadClips(env, session.email);
  const items = clips.length
    ? clips.map(clipHtml).join('')
    : '<p class="empty">Nothing yet. Open any web page, click the VIVATLAS Clipper button in the toolbar and press Send.</p>';
  return page(
    'Your clips',
    `<div class="bar"><span>Signed in as ${esc(env.REVIEWER_EMAIL)}</span>
       <form method="post" action="/logout"><button class="ghost">Sign out</button></form></div>
     <h1>Your clips</h1>
     ${items}`,
  );
}

function clipHtml(c) {
  const safeUrl = /^https?:\/\//i.test(c.url) ? c.url : '';
  const name = esc(c.title || c.url || 'Untitled');
  const heading = safeUrl ? `<a href="${esc(safeUrl)}" rel="noopener noreferrer">${name}</a>` : name;
  const excerpt = c.text ? `<p class="text">${esc(c.text.slice(0, 400))}${c.text.length > 400 ? '…' : ''}</p>` : '';
  return `<article>
    <h2>${heading}</h2>
    <p class="meta"><span class="tag">${c.shared ? 'Public' : 'Private'}</span> ${esc(c.at.slice(0, 16).replace('T', ' '))} UTC
      ${safeUrl ? `· <span class="url">${esc(safeUrl)}</span>` : ''}</p>
    ${excerpt}
  </article>`;
}

function loginPage(error, status = 200) {
  return page(
    'Sign in',
    `<h1>Sign in</h1>
     ${error ? `<p class="err">${esc(error)}</p>` : ''}
     <form method="post" action="/login" class="login">
       <label>User <input name="email" type="text" autocomplete="username" autocapitalize="none" spellcheck="false" required></label>
       <label>Password <input name="password" type="password" autocomplete="current-password" required></label>
       <button>Sign in</button>
     </form>`,
    status,
  );
}

function page(title, body, status = 200) {
  const html = `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${esc(title)} · VIVATLAS demo</title>
<style>
:root { --bg: #faf6ee; --fg: #23201b; --muted: #6f685d; --line: #e4dccd; --card: #fffdf8; --primary: #f7a501; --err: #b3261e; }
@media (prefers-color-scheme: dark) { :root { --bg: #1b1915; --fg: #eee8dc; --muted: #a59d8f; --line: #3a352c; --card: #23201b; --err: #f2b8b5; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg); font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 720px; margin: 0 auto; padding: 24px 16px 48px; }
.note { font-size: 14px; color: var(--muted); border-bottom: 1px solid var(--line); padding-bottom: 12px; margin: 0 0 20px; }
.note a, h2 a { color: inherit; }
.bar { display: flex; justify-content: space-between; align-items: center; gap: 12px; color: var(--muted); font-size: 14px; }
h1 { font-size: 24px; margin: 16px 0; }
article { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 12px 16px; margin: 0 0 12px; }
h2 { font-size: 17px; margin: 0 0 4px; overflow-wrap: anywhere; }
.meta { font-size: 13px; color: var(--muted); margin: 0; overflow-wrap: anywhere; }
.tag { border: 1px solid var(--line); border-radius: 4px; padding: 0 6px; }
.text { font-size: 14px; color: var(--muted); margin: 8px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.empty { color: var(--muted); }
.err { color: var(--err); }
.login { display: grid; gap: 12px; max-width: 360px; }
label { display: grid; gap: 4px; font-size: 14px; }
input { font: inherit; padding: 8px 10px; border: 1px solid var(--line); border-radius: 6px; background: var(--card); color: var(--fg); }
button { font: inherit; padding: 8px 14px; border: 0; border-radius: 6px; background: var(--primary); color: #23201b; cursor: pointer; }
button.ghost { background: transparent; color: var(--fg); border: 1px solid var(--line); padding: 4px 10px; }
</style></head>
<body><main>
<p class="note">A small test server for reviewing the VIVATLAS Clipper add-on. Clips stay for ${CLIP_DAYS} days.
VIVATLAS itself is self-hosted: <a href="${REPO}">${REPO.replace('https://', '')}</a></p>
${body}
</main></body></html>`;
  return new Response(html, {
    status,
    headers: {
      'Content-Type': 'text/html; charset=utf-8',
      'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
      'X-Content-Type-Options': 'nosniff',
      'Referrer-Policy': 'no-referrer',
      'Cache-Control': 'no-store',
    },
  });
}

// --- sessions ------------------------------------------------------------------

async function credentialsMatch(env, email, password) {
  const e = String(email || '').trim().toLowerCase();
  const p = String(password || '');
  const [a, b] = await Promise.all([digest(env, e + '\n' + p), digest(env, env.REVIEWER_EMAIL.toLowerCase() + '\n' + env.REVIEWER_PASSWORD)]);
  return crypto.subtle.timingSafeEqual(a, b);
}

async function makeToken(env, email) {
  const payload = b64(new TextEncoder().encode(JSON.stringify({
    e: email,
    s: crypto.randomUUID(),
    x: Math.floor(Date.now() / 1000) + SESSION_DAYS * 86400,
  })));
  const sig = b64(new Uint8Array(await sign(env, payload)));
  return `v1.${payload}.${sig}`;
}

async function currentSession(request, env) {
  const auth = request.headers.get('Authorization') || '';
  const token = auth.startsWith('Bearer ') ? auth.slice(7).trim() : readCookie(request, COOKIE);
  const parts = (token || '').split('.');
  if (parts.length !== 3 || parts[0] !== 'v1') return null;
  let data;
  try {
    const key = await hmacKey(env);
    const good = await crypto.subtle.verify('HMAC', key, unb64(parts[2]), new TextEncoder().encode(parts[1]));
    if (!good) return null;
    data = JSON.parse(new TextDecoder().decode(unb64(parts[1])));
  } catch (e) {
    return null;
  }
  if (!data || data.e !== env.REVIEWER_EMAIL || !(data.x > Date.now() / 1000)) return null;
  if (await env.CLIPS.get('revoked:' + data.s)) return null;
  return { email: data.e, sid: data.s, exp: data.x };
}

async function revoke(env, session) {
  const ttl = Math.max(60, Math.ceil(session.exp - Date.now() / 1000));
  await env.CLIPS.put('revoked:' + session.sid, '1', { expirationTtl: ttl });
}

function sessionCookie(value, maxAge) {
  return `${COOKIE}=${value}; Path=/; Max-Age=${maxAge}; HttpOnly; Secure; SameSite=Lax`;
}

// --- helpers -------------------------------------------------------------------

async function loadClips(env, email) {
  const raw = await env.CLIPS.get(clipsKey(email));
  try { return raw ? JSON.parse(raw) : []; } catch (e) { return []; }
}

function clipsKey(email) {
  return 'clips:' + email.toLowerCase();
}

async function hmacKey(env) {
  return crypto.subtle.importKey('raw', new TextEncoder().encode(env.SESSION_SECRET), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign', 'verify']);
}

async function sign(env, text) {
  return crypto.subtle.sign('HMAC', await hmacKey(env), new TextEncoder().encode(text));
}

async function digest(env, text) {
  return sign(env, 'login\n' + text);
}

async function readJson(request) {
  try { return (await request.json()) || {}; } catch (e) { return {}; }
}

function readCookie(request, name) {
  const header = request.headers.get('Cookie') || '';
  for (const part of header.split(';')) {
    const [k, ...v] = part.trim().split('=');
    if (k === name) return v.join('=');
  }
  return '';
}

function json(body, status = 200, extra = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...extra },
  });
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function b64(bytes) {
  let s = '';
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function unb64(text) {
  const s = atob(text.replace(/-/g, '+').replace(/_/g, '/') + '==='.slice((text.length + 3) % 4));
  return Uint8Array.from(s, (c) => c.charCodeAt(0));
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
