// Renovate can't authenticate as a GitHub App by itself: mint a short-lived
// installation token, then run Renovate with it.
import { spawn } from 'node:child_process';
import { createSign } from 'node:crypto';

const { GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY, RENOVATE_REPOSITORIES, ...env } =
  process.env;

const b64 = (value) => Buffer.from(JSON.stringify(value)).toString('base64url');
const now = Math.floor(Date.now() / 1000);
const unsigned = `${b64({ alg: 'RS256', typ: 'JWT' })}.${b64({ iat: now - 60, exp: now + 540, iss: GITHUB_APP_ID })}`;
const jwt = `${unsigned}.${createSign('RSA-SHA256').update(unsigned).sign(GITHUB_APP_PRIVATE_KEY, 'base64url')}`;

async function github(path, token, method = 'GET') {
  const res = await fetch(`https://api.github.com${path}`, {
    method,
    headers: {
      Accept: 'application/vnd.github+json',
      'User-Agent': 'renovate-launcher',
      ...(token && { Authorization: `Bearer ${token}` }),
    },
  });
  if (!res.ok) {
    throw new Error(`${method} ${path}: ${res.status} ${await res.text()}`);
  }
  return res.json();
}

const app = await github('/app', jwt);
const installation = await github(`/repos/${RENOVATE_REPOSITORIES}/installation`, jwt);
const { token } = await github(`/app/installations/${installation.id}/access_tokens`, jwt, 'POST');
const username = `${app.slug}[bot]`;
const user = await github(`/users/${encodeURIComponent(username)}`, token);

const child = spawn('renovate', {
  stdio: 'inherit',
  env: {
    ...env,
    RENOVATE_REPOSITORIES,
    RENOVATE_TOKEN: token,
    RENOVATE_USERNAME: username,
    RENOVATE_GIT_AUTHOR: `${username} <${user.id}+${username}@users.noreply.github.com>`,
  },
});
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => child.kill(signal));
}
child.on('exit', (code) => process.exit(code ?? 1));
