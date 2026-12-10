/* global console, fetch, process */
// Posts a review and the check `review` as the GitHub App. Run only by .github/workflows/review.yml.
// Reads its inputs from the environment; never logs the key or a token.
import { createSign } from 'node:crypto';
import { parseInputs, protectedFiles, decide, buildBody, base64url, jwtSigningInput, assertFilesBelongToSha } from './lib.mjs';

const API = 'https://api.github.com';
const [owner, repo] = String(process.env.GITHUB_REPOSITORY ?? '').split('/');

async function gh(path, { token, method = 'GET', body, auth = 'Bearer' } = {}) {
  const res = await fetch(`${API}${path}`, {
    method,
    headers: {
      Accept: 'application/vnd.github+json',
      Authorization: `${auth} ${token}`,
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'review-bot',
      ...(body ? { 'Content-Type': 'application/json' } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  if (!res.ok) throw new Error(`${method} ${path}: ${res.status} ${text.slice(0, 300)}`);
  return text ? JSON.parse(text) : null;
}

async function installationToken() {
  const clientId = process.env.REVIEW_APP_CLIENT_ID;
  const key = process.env.REVIEW_APP_PRIVATE_KEY;
  if (!clientId || !key) throw new Error('REVIEW_APP_CLIENT_ID of REVIEW_APP_PRIVATE_KEY ontbreekt');
  const input = jwtSigningInput(clientId, Math.floor(Date.now() / 1000));
  const signature = base64url(createSign('RSA-SHA256').update(input).sign(key));
  const jwt = `${input}.${signature}`;
  const installation = await gh(`/repos/${owner}/${repo}/installation`, { token: jwt });
  const { token } = await gh(`/app/installations/${installation.id}/access_tokens`, {
    token: jwt,
    method: 'POST',
    body: { repositories: [repo], permissions: { pull_requests: 'write', checks: 'write', contents: 'read' } },
  });
  console.log(`::add-mask::${token}`);
  return token;
}

async function listFiles(token, pr) {
  const files = [];
  for (let page = 1; page <= 30; page++) {
    const batch = await gh(`/repos/${owner}/${repo}/pulls/${pr}/files?per_page=100&page=${page}`, { token });
    files.push(...batch);
    if (batch.length < 100) return files;
  }
  throw new Error('te veel bestanden om te controleren');
}

async function main() {
  const { pr, sha, verdict, body } = parseInputs(process.env);
  const token = await installationToken();

  const pull = await gh(`/repos/${owner}/${repo}/pulls/${pr}`, { token });
  if (pull.state !== 'open') throw new Error(`PR #${pr} is niet open`);
  if (pull.head.sha !== sha) throw new Error(`PR #${pr} staat op ${pull.head.sha.slice(0, 12)}, niet op ${sha.slice(0, 12)}: er is gepusht, review opnieuw`);

  const files = await listFiles(token, pr);
  const after = await gh(`/repos/${owner}/${repo}/pulls/${pr}`, { token });
  assertFilesBelongToSha({ sha, headAfter: after.head.sha, listed: files.length, changedFiles: pull.changed_files });
  const decision = decide({ verdict, protectedPaths: protectedFiles(files) });
  const text = buildBody({ body, note: decision.note, actor: process.env.GITHUB_ACTOR ?? 'onbekend', sha });

  await gh(`/repos/${owner}/${repo}/pulls/${pr}/reviews`, {
    token, method: 'POST', body: { commit_id: sha, event: decision.event, body: text },
  });
  await gh(`/repos/${owner}/${repo}/check-runs`, {
    token,
    method: 'POST',
    body: {
      name: 'review',
      head_sha: sha,
      status: 'completed',
      conclusion: decision.conclusion,
      output: { title: decision.title, summary: text.slice(0, 65000) },
    },
  });
  console.log(`PR #${pr}: ${decision.event}, check review ${decision.conclusion}`);
}

main().catch((err) => {
  console.error(`::error::${err.message}`);
  process.exit(1);
});
