import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const SERVER_PATH = join(dirname(fileURLToPath(import.meta.url)), '..', 'server.js');

test('real server enforces vh-auth-gate SSO, disables password login, and clears cookie on logout', async () => {
  const scratchHome = mkdtempSync(join(tmpdir(), 'amber-x-sso-test-'));
  const port = 13931;
  const server = spawn(process.execPath, [SERVER_PATH], {
    env: {
      PATH: process.env.PATH || '/usr/local/bin:/usr/bin:/bin',
      HOME: scratchHome,
      TMPDIR: scratchHome,
      PORT: String(port),
      NO_TUNNEL: '1',
      XVP_AUTH_TOKEN: 'synthetic-vps-token',
      VH_SSO_ENABLED: '1',
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let diagnostics = '';
  server.stderr.on('data', chunk => { diagnostics += chunk.toString(); });
  let startupTimer;
  try {
    await Promise.race([
      new Promise(resolve => server.stdout.on('data', chunk => {
        if (chunk.toString().includes(`http://127.0.0.1:${port}`)) resolve();
      })),
      once(server, 'exit').then(() => { throw new Error('Server failed: ' + diagnostics); }),
      new Promise((_, reject) => { startupTimer = setTimeout(() => reject(new Error('Server startup timed out')), 5000); }),
    ]);
    clearTimeout(startupTimer);

    const base = `http://127.0.0.1:${port}`;

    // Unauthenticated API request -> 401 with SSO login URL
    const unauthApi = await fetch(`${base}/drafts`);
    assert.equal(unauthApi.status, 401);
    const unauthJson = await unauthApi.json();
    assert.equal(unauthJson.error, 'unauthorized');
    assert.equal(unauthJson.login_url, '/__sso/login');

    // Unauthenticated root -> 302 to /__sso/login
    const unauthRoot = await fetch(`${base}/`, { redirect: 'manual' });
    assert.equal(unauthRoot.status, 302);
    assert.equal(unauthRoot.headers.get('location'), '/__sso/login');

    // GET /login -> 302 to /__sso/login
    const getLogin = await fetch(`${base}/login`, { redirect: 'manual' });
    assert.equal(getLogin.status, 302);
    assert.equal(getLogin.headers.get('location'), '/__sso/login');

    // POST /login -> 410 password_login_disabled
    const postLogin = await fetch(`${base}/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: 'anything' }),
    });
    assert.equal(postLogin.status, 410);
    assert.equal(postLogin.headers.get('cache-control'), 'no-store');
    assert.equal((await postLogin.json()).error, 'password_login_disabled');

    // Disallowed SSO email -> 401
    const badEmail = await fetch(`${base}/drafts`, {
      headers: { 'x-auth-email': 'intruder@example.com' },
    });
    assert.equal(badEmail.status, 401);

    // Allowed SSO email from loopback -> 200
    const authed = await fetch(`${base}/drafts`, {
      headers: { 'x-auth-email': 'w@welf.co' },
    });
    assert.equal(authed.status, 200);

    // POST /logout -> 200 + clears legacy cookie + redirect_to
    const postLogout = await fetch(`${base}/logout`, { method: 'POST' });
    assert.equal(postLogout.status, 200);
    assert.match(postLogout.headers.get('set-cookie') || '', /xvp_session=;.*Max-Age=0/);
    assert.equal((await postLogout.json()).redirect_to, '/__sso/logout');

    // GET /logout -> 302 to /__sso/logout
    const getLogout = await fetch(`${base}/logout`, { redirect: 'manual' });
    assert.equal(getLogout.status, 302);
    assert.equal(getLogout.headers.get('location'), '/__sso/logout');
  } finally {
    clearTimeout(startupTimer);
    if (server.exitCode === null && server.signalCode === null && server.pid !== undefined) {
      const exited = once(server, 'exit');
      server.kill('SIGTERM');
      await exited;
    }
    rmSync(scratchHome, { recursive: true, force: true });
  }
});
