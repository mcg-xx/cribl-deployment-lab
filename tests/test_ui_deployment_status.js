'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../ui/app.js'), 'utf8').replace(/\ninitialize\(\);\s*$/, '');

function deployment(runtimeStatus, overrides = {}) {
  return { exists: true, runtimeStatus, version: '4.17.0', workdir: `/tmp/${runtimeStatus}`, features: [], ...overrides };
}

function fixture(deployments, selected = deployments[0]) {
  const elements = new Map();
  function node() {
    return {
      value: '', textContent: '', children: [], listeners: {},
      classList: { toggle() {}, add() {} },
      set innerHTML(value) { throw new Error(`Unsafe HTML: ${value}`); },
      addEventListener(event, listener) { this.listeners[event] = listener; },
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
    };
  }
  function element(selector) {
    if (!elements.has(selector)) elements.set(selector, node());
    return elements.get(selector);
  }
  const context = vm.createContext({ document: {
    querySelector: element, querySelectorAll: () => [], createElement: node, createTextNode: (textContent) => ({ textContent }),
  } });
  vm.runInContext(source, context);
  const state = vm.runInContext('state', context);
  state.config = { instanceId: 'test', workdir: selected.workdir, exitMode: 'keep' };
  state.status = { instanceId: 'test', exitMode: 'keep', docker: { available: true }, containers: [], deployment: selected, deployments };
  state.connected = true;
  vm.runInContext('renderContainers = renderJob = updateControls = updateExitPreference = loadVersions = () => {}', context);
  let nextStatus = state.status;
  let error = null;
  context.api = async (url) => {
    if (error) throw error;
    return url === '/api/config' ? state.config : nextStatus;
  };
  return {
    context, state, element,
    options: () => element('#deployment-select').children,
    next(status) { nextStatus = status; error = null; },
    disconnect() { error = new Error('Network unavailable'); },
  };
}

test('each deployment option displays its own runtime status and keeps the selected path', () => {
  const deployments = ['UP', 'STARTING', 'STOPPED', 'DEGRADED', 'UNKNOWN'].map((status) => deployment(status));
  const selected = deployments[2];
  const page = fixture(deployments, selected);
  page.context.renderDeployments();
  assert.deepEqual(page.options().map((option) => option.textContent), deployments.map((item) => `${item.runtimeStatus} · 4.17.0 · ${item.workdir}`));
  assert.equal(page.element('#deployment-select').value, selected.workdir);
  assert.deepEqual(page.options().map((option) => option.value), deployments.map((item) => item.workdir));
  assert.deepEqual(page.options().map((option) => option.className), deployments.map((item) => `deployment-status-${item.runtimeStatus.toLowerCase()}`));
  assert.equal(page.element('#deployment-select').className, 'deployment-status-stopped');
});

test('not deployed and Needs attention remain visible, with literal special characters', () => {
  const selected = deployment('DEGRADED', { version: '<9 & 1>', workdir: '/tmp/<lab> & "other"', incomplete: true });
  const uncreated = deployment(null, { exists: false, version: null, workdir: '/tmp/new' });
  const page = fixture([uncreated], selected);
  page.context.renderDeployments();
  assert.deepEqual(page.options().map((option) => option.textContent), [
    'DEGRADED · <9 & 1> · /tmp/<lab> & "other" · Needs attention',
    'Not deployed · /tmp/new',
  ]);
  assert.equal(page.options()[0].value, selected.workdir);
  assert.equal(page.element('#deployment-select').value, selected.workdir);
  assert.equal(page.options()[1].className, '');
});

test('status refresh updates all entries without changing the selected deployment', async () => {
  const deployments = [deployment('UP'), deployment('STOPPED')];
  const page = fixture(deployments, deployments[1]);
  await page.context.refreshStatus();
  const updated = deployments.map((item, index) => ({ ...item, runtimeStatus: index ? 'STARTING' : 'DEGRADED' }));
  page.next({ ...page.state.status, deployment: updated[1], deployments: updated });
  await page.context.refreshStatus();
  assert.deepEqual(page.options().map((option) => option.textContent), [
    'DEGRADED · 4.17.0 · /tmp/UP',
    'STARTING · 4.17.0 · /tmp/STOPPED',
  ]);
  assert.equal(page.options().length, 2);
  assert.equal(page.element('#deployment-select').value, deployments[1].workdir);
  assert.equal(page.element('#deployment-select').className, 'deployment-status-starting');
  assert.equal(page.options()[0].className, 'deployment-status-degraded');
});

test('connection loss replaces stale deployment statuses with UNKNOWN and recovery restores them', async () => {
  const deployments = [deployment('UP'), deployment('STOPPED'), deployment(null, { exists: false, version: null, workdir: '/tmp/new' })];
  const page = fixture(deployments);
  await page.context.refreshStatus();
  page.disconnect();
  await page.context.refreshStatus();
  assert.equal(page.state.connected, false);
  assert.deepEqual(page.options().map((option) => option.textContent), [
    'UNKNOWN · 4.17.0 · /tmp/UP',
    'UNKNOWN · 4.17.0 · /tmp/STOPPED',
    'Not deployed · /tmp/new',
  ]);
  assert.equal(page.element('#deployment-select').value, deployments[0].workdir);
  assert.equal(page.element('#deployment-select').className, 'deployment-status-unknown');
  assert.equal(page.options()[1].className, 'deployment-status-unknown');
  page.next(page.state.status);
  await page.context.refreshStatus();
  assert.equal(page.state.connected, true);
  assert.equal(page.options()[0].textContent, 'UP · 4.17.0 · /tmp/UP');
  assert.equal(page.options()[1].textContent, 'STOPPED · 4.17.0 · /tmp/STOPPED');
  assert.equal(page.element('#deployment-select').className, 'deployment-status-up');
  assert.equal(page.options()[1].className, 'deployment-status-stopped');
});
