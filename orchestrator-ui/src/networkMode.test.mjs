import assert from 'node:assert/strict';
import test from 'node:test';
import { canDeployNetwork, normalizeDeploymentConfig } from './api.ts';

test('legacy deployments default to public and keep unrelated tags and settings', () => {
  const saved = { tags: { SecurityControl: 'Ignore', Owner: 'team' }, deploy_databricks: true };
  assert.deepEqual(normalizeDeploymentConfig(saved), {
    network_mode: 'public', tags: { Owner: 'team' }, deploy_databricks: true,
  });
  assert.equal(saved.tags.SecurityControl, 'Ignore');
});

test('network choices survive JSON round trips without policy tag overrides', () => {
  for (const network_mode of ['auto', 'public', 'private']) {
    const saved = { network_mode, tags: { ' SECURITYCONTROL ': 'Ignore', securityControl: 'Audit', CostCenter: 'demo' } };
    const request = JSON.parse(JSON.stringify(normalizeDeploymentConfig(saved)));
    assert.deepEqual(request, { network_mode, tags: { CostCenter: 'demo' } });
  }
});

test('invalid explicit modes never fall back to public', () => {
  assert.equal(normalizeDeploymentConfig({ networkMode: 'private' }).network_mode, 'private');
  assert.throws(() => normalizeDeploymentConfig({ networkMode: 'private', network_mode: 'public' }), /conflicts/);
  for (const network_mode of [null, false, '', 'Public', 'private ', 'internal', ['public']]) {
    assert.throws(() => normalizeDeploymentConfig({ network_mode }), /Network mode/);
  }
});

test('only an explicit private choice can use a matching private approval', () => {
  const approval = { requested: 'private', resolved: 'private', allowed: true, ssh_source_ip: '8.8.8.8' };
  assert.equal(canDeployNetwork('private', { ...approval, ssh_source_ip: undefined }), false);
  assert.equal(canDeployNetwork('private', approval), true);
  for (const mode of [undefined, 'public', 'auto']) {
    assert.equal(canDeployNetwork(mode, approval), false);
  }
  assert.equal(canDeployNetwork('private', { ...approval, allowed: false }), false);
  for (const requested of ['auto', 'public']) {
    const decision = { requested, resolved: 'public', allowed: true };
    assert.equal(canDeployNetwork(requested, decision), true);
    assert.equal(canDeployNetwork(requested, { ...decision, allowed: false }), false);
    assert.equal(canDeployNetwork(requested, { ...decision, resolved: 'private' }), false);
    assert.equal(canDeployNetwork(requested, { ...decision, resolved: 'unknown' }), false);
    assert.equal(canDeployNetwork(requested, { ...decision, allowed: 'true' }), false);
    assert.equal(canDeployNetwork(requested), false);
  }
  assert.equal(canDeployNetwork('public', { requested: 'auto', resolved: 'public', allowed: true }), false);
  assert.equal(canDeployNetwork('private', { requested: 'private', resolved: 'public', allowed: true }), false);
});
