/* global Buffer */
// Pure functions of the review bot. No I/O here, so lib.test.mjs can cover them.

export const VERDICTS = ['approve', 'request_changes'];

// A PR that touches these paths can change its own reviewer, so the bot never approves it.
export const PROTECTED_PREFIXES = ['.github/', 'tools/review/'];

export function parseInputs(env) {
  const pr = String(env.PR ?? '').trim();
  const sha = String(env.SHA ?? '').trim().toLowerCase();
  const verdict = String(env.VERDICT ?? '').trim();
  const body = String(env.BODY ?? '');
  if (!/^[1-9][0-9]{0,9}$/.test(pr)) throw new Error('pr moet een PR-nummer zijn');
  if (!/^[0-9a-f]{40}$/.test(sha)) throw new Error('sha moet een volledige commit-sha zijn (40 tekens)');
  if (!VERDICTS.includes(verdict)) throw new Error(`verdict moet ${VERDICTS.join(' of ')} zijn`);
  if (!body.trim()) throw new Error('body is leeg');
  return { pr: Number(pr), sha, verdict, body: body.trim() };
}

export function isProtectedPath(path) {
  return typeof path === 'string' && PROTECTED_PREFIXES.some((p) => path === p.slice(0, -1) || path.startsWith(p));
}

// files: the PR's files as the GitHub API lists them ({ filename, previous_filename }).
export function protectedFiles(files) {
  const hit = new Set();
  for (const f of files) {
    for (const p of [f.filename, f.previous_filename]) if (isProtectedPath(p)) hit.add(p);
  }
  return [...hit].sort();
}

// A push between the sha check and the file listing could hide a protected path, and GitHub lists at most
// 3000 files: either way the bot does not know what it judges, so it stops.
export function assertFilesBelongToSha({ sha, headAfter, listed, changedFiles }) {
  if (headAfter !== sha) throw new Error(`er is tijdens de controle gepusht (nu ${String(headAfter).slice(0, 12)}): review opnieuw`);
  if (listed < changedFiles) throw new Error(`niet alle gewijzigde bestanden zijn bekend (${listed} van ${changedFiles})`);
}

// What the bot posts. Fail closed: only an approve on a PR without protected paths is green.
export function decide({ verdict, protectedPaths }) {
  if (protectedPaths.length > 0) {
    return {
      event: 'COMMENT',
      conclusion: 'failure',
      title: 'Een maintainer moet reviewen',
      note: `Deze PR raakt de reviewer zelf (${protectedPaths.map((p) => `\`${p}\``).join(', ')}). De bot keurt hem daarom nooit goed: een maintainer reviewt hem en zet hem door.`,
    };
  }
  if (verdict === 'approve') return { event: 'APPROVE', conclusion: 'success', title: 'Goedgekeurd', note: '' };
  return { event: 'REQUEST_CHANGES', conclusion: 'failure', title: 'Wijzigingen gevraagd', note: '' };
}

export function buildBody({ body, note, actor, sha }) {
  const parts = [body];
  if (note) parts.push(`> ${note}`);
  parts.push(`_Review van een schone Claude-sessie, geplaatst door de review-bot op verzoek van @${actor} voor commit \`${sha.slice(0, 12)}\`._`);
  return parts.join('\n\n');
}

export function base64url(input) {
  return Buffer.from(input).toString('base64').replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_');
}

// The unsigned part of the app JWT. iss may be the app's Client ID.
export function jwtSigningInput(clientId, nowSeconds) {
  const header = base64url(JSON.stringify({ alg: 'RS256', typ: 'JWT' }));
  const payload = base64url(JSON.stringify({ iat: nowSeconds - 60, exp: nowSeconds + 540, iss: clientId }));
  return `${header}.${payload}`;
}
