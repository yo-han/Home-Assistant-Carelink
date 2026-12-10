/* global Buffer */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createSign, createVerify, generateKeyPairSync } from 'node:crypto';
import { parseInputs, isProtectedPath, protectedFiles, decide, buildBody, base64url, jwtSigningInput, assertFilesBelongToSha } from './lib.mjs';

const SHA = 'a'.repeat(40);
const ok = { PR: '12', SHA, VERDICT: 'approve', BODY: 'Geen bevindingen.' };

test('accepteert geldige invoer', () => {
  assert.deepEqual(parseInputs(ok), { pr: 12, sha: SHA, verdict: 'approve', body: 'Geen bevindingen.' });
});

test('weigert een ongeldig PR-nummer, een korte sha, een onbekend oordeel en een lege body', () => {
  for (const bad of [{ PR: '0' }, { PR: '12; rm' }, { SHA: 'abc' }, { VERDICT: 'APPROVE' }, { VERDICT: 'merge' }, { BODY: '  ' }]) {
    assert.throws(() => parseInputs({ ...ok, ...bad }));
  }
});

test('herkent paden die de reviewer raken', () => {
  assert.ok(isProtectedPath('.github/workflows/ci.yml'));
  assert.ok(isProtectedPath('tools/review/post.mjs'));
  assert.ok(isProtectedPath('.github'));
  assert.ok(!isProtectedPath('src/github.ts'));
  assert.ok(!isProtectedPath('tools/reviewer.mjs'));
});

test('telt ook de oude naam van een hernoemd bestand mee', () => {
  assert.deepEqual(protectedFiles([{ filename: 'x.yml', previous_filename: '.github/workflows/review.yml' }, { filename: 'src/a.ts' }]), ['.github/workflows/review.yml']);
});

test('de bestandslijst telt alleen als de PR tijdens het ophalen niet bewoog en de lijst compleet is', () => {
  assert.doesNotThrow(() => assertFilesBelongToSha({ sha: SHA, headAfter: SHA, listed: 3, changedFiles: 3 }));
  assert.throws(() => assertFilesBelongToSha({ sha: SHA, headAfter: 'b'.repeat(40), listed: 3, changedFiles: 3 }), /gepusht/);
  assert.throws(() => assertFilesBelongToSha({ sha: SHA, headAfter: SHA, listed: 2, changedFiles: 3 }), /niet alle/);
});

test('keurt nooit goed als de PR de reviewer raakt', () => {
  const d = decide({ verdict: 'approve', protectedPaths: ['.github/workflows/review.yml'] });
  assert.equal(d.event, 'COMMENT');
  assert.equal(d.conclusion, 'failure');
});

test('approve is groen, request_changes rood', () => {
  assert.deepEqual([decide({ verdict: 'approve', protectedPaths: [] }).event, decide({ verdict: 'approve', protectedPaths: [] }).conclusion], ['APPROVE', 'success']);
  assert.deepEqual([decide({ verdict: 'request_changes', protectedPaths: [] }).event, decide({ verdict: 'request_changes', protectedPaths: [] }).conclusion], ['REQUEST_CHANGES', 'failure']);
});

test('de body noemt wie de review liet plaatsen en de commit', () => {
  const b = buildBody({ body: 'Tekst', note: '', actor: 'octocat', sha: SHA });
  assert.match(b, /@octocat/);
  assert.match(b, /aaaaaaaaaaaa/);
});

test('maakt een JWT die met de publieke sleutel klopt', () => {
  const { privateKey, publicKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
  const input = jwtSigningInput('Iv23test', 1_000_000);
  const sig = createSign('RSA-SHA256').update(input).sign(privateKey);
  assert.ok(createVerify('RSA-SHA256').update(input).verify(publicKey, sig));
  const payload = JSON.parse(Buffer.from(input.split('.')[1], 'base64url').toString());
  assert.deepEqual(payload, { iat: 999_940, exp: 1_000_540, iss: 'Iv23test' });
  assert.equal(base64url('??>'), 'Pz8-');
});
