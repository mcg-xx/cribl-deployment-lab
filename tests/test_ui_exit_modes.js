'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../ui/app.js'), 'utf8').replace(/\ninitialize\(\);\s*$/, '');
const html = readFileSync(path.join(__dirname, '../ui/index.html'), 'utf8');

function fixture({ mode = 'keep', failSettings = false, failAction = false } = {}) {
  const elements = new Map();
  function element(selector) {
    if (!elements.has(selector)) elements.set(selector, {
      value: '', textContent: '', open: false, dataset: {}, listeners: {},
      classList: { toggle() {}, add() {} },
      addEventListener(event, listener) { this.listeners[event] = listener; },
      replaceChildren() {},
      showModal() { this.open = true; },
      close() { this.open = false; this.listeners.close?.(); },
    });
    return elements.get(selector);
  }
  const actions = [...html.matchAll(/data-action="([^"]+)"/g)].map(([, action]) => {
    const button = element(`[data-action="${action}"]`);
    button.dataset.action = action;
    return button;
  });
  const requests = [];
  const context = vm.createContext({
    document: { querySelector: element, querySelectorAll: (selector) => selector === '[data-action]' ? actions : [] },
    async fetch(url, options) {
      const data = JSON.parse(options.body);
      requests.push({ url, data });
      const error = (failSettings && url === '/api/settings') || (failAction && url === '/api/action');
      return { ok: !error, async json() {
        if (error) return { error: 'Connection failed' };
        if (url === '/api/action') return { job: { status: 'running' } };
        return { exitMode: data.exitMode, stopping: true };
      } };
    },
  });
  // Exercise the real handlers without starting polling or rendering unrelated panels.
  vm.runInContext(source, context);
  vm.runInContext(`
    state.config = { exitMode: ${JSON.stringify(mode)}, csrfToken: 'test', features: [], workdir: '/tmp/stale' };
    state.status = { docker: { available: true }, deployment: { exists: true, features: ['stack'], workdir: '/tmp/labs_4170' }, containers: [] };
    state.connected = true;
    renderJob = () => {};
    refreshStatus = async () => {};
    updateExitPreference();
  `, context);
  return {
    element, requests, state: vm.runInContext('state', context), updateControls: context.updateControls,
    async fire(selector, event) {
      await element(selector).listeners[event]({ preventDefault() {} });
      await new Promise(setImmediate);
    },
  };
}

for (const mode of ['delete', 'delete-images']) {
  test(`${mode} requires confirmation before changing the saved exit mode`, async () => {
    const page = fixture({ mode: 'stop' });
    page.element('#exit-mode').value = mode;
    await page.fire('#exit-mode', 'change');
    assert.equal(page.element('#exit-mode').value, 'stop');
    assert.equal(page.state.config.exitMode, 'stop');
    assert.equal(page.element('#cleanup-dialog').open, true);
    assert.match(page.element('#cleanup-description').textContent, /entire deployment directory \(\/tmp\/labs_4170\)/);
    assert.match(page.element('#cleanup-description').textContent, /Nothing is deleted until the server exits/);
    assert.equal(page.requests.length, 0);
    page.element('#confirmation').value = 'delete';
    await page.fire('#cleanup-form', 'submit');
    assert.equal(page.requests.length, 0);
    page.element('#confirmation').value = 'DELETE';
    await page.fire('#cleanup-form', 'submit');
    assert.deepEqual(page.requests, [{ url: '/api/settings', data: { exitMode: mode, confirmation: 'DELETE', workdir: '/tmp/labs_4170' } }]);
    assert.equal(page.state.config.exitMode, mode);
    assert.equal(page.element('#exit-mode').value, mode);
    assert.equal(page.element('#cleanup-dialog').open, false);
  });
}

test('canceling destructive selection keeps the saved mode and makes no request', async () => {
  const page = fixture();
  page.element('#exit-mode').value = 'delete-images';
  await page.fire('#exit-mode', 'change');
  await page.fire('#cancel-cleanup', 'click');
  assert.equal(page.element('#cleanup-dialog').open, false);
  assert.equal(page.element('#exit-mode').value, 'keep');
  assert.equal(page.state.config.exitMode, 'keep');
  assert.equal(page.requests.length, 0);
});

test('deletion confirmation displays special characters in the active directory literally', async () => {
  const page = fixture();
  page.state.status.deployment.workdir = '/tmp/lab$&_4170';
  await page.fire('[data-action="delete"]', 'click');
  assert.ok(page.element('#cleanup-description').textContent.includes('/tmp/lab$&_4170'));
});

test('keep and stop are saved directly without opening the destructive confirmation', async () => {
  const page = fixture();
  for (const mode of ['stop', 'keep']) {
    page.element('#exit-mode').value = mode;
    await page.fire('#exit-mode', 'change');
    assert.equal(page.state.config.exitMode, mode);
    assert.equal(page.element('#cleanup-dialog').open, false);
  }
  assert.deepEqual(page.requests.map((request) => request.data), [{ exitMode: 'stop', workdir: '/tmp/labs_4170' }, { exitMode: 'keep', workdir: '/tmp/labs_4170' }]);
});

test('a failed settings request restores the saved selection', async () => {
  const page = fixture({ failSettings: true });
  page.element('#exit-mode').value = 'stop';
  await page.fire('#exit-mode', 'change');
  assert.equal(page.state.config.exitMode, 'keep');
  assert.equal(page.element('#exit-mode').value, 'keep');
  assert.match(page.element('#notice').textContent, /Exit preference was not changed/);
  assert.equal(page.state.savingExit, false);
});

test('Exit dashboard sends the displayed mode so stale selections cannot trigger deletion', async () => {
  const page = fixture({ mode: 'stop' });
  await page.fire('#exit-dashboard', 'click');
  assert.deepEqual(page.requests, [{ url: '/api/shutdown', data: { exitMode: 'stop', workdir: '/tmp/labs_4170' } }]);
  assert.equal(page.state.exiting, true);
  assert.equal(page.state.connected, false);
});

for (const mode of ['delete', 'delete-images']) {
  test(`Exit dashboard binds ${mode} to the displayed active directory`, async () => {
    const page = fixture({ mode });
    page.element('#workdir-base').value = '/tmp/unsaved';
    await page.fire('#exit-dashboard', 'click');
    assert.deepEqual(page.requests, [{ url: '/api/shutdown', data: { exitMode: mode, workdir: '/tmp/labs_4170' } }]);
  });
}

test('Monitor combines stack actions with the requested cleanup labels and tooltips', async () => {
  const page = fixture();
  assert.equal([...html.matchAll(/class="stack-controls"/g)].length, 1);
  const controls = html.slice(html.indexOf('class="stack-controls"'), html.indexOf('<section class="panel ports-panel"'));
  const buttons = [...controls.matchAll(/<button\b[^>]*data-action="([^"]+)"([^>]*)>([^<]+)<\/button>/g)];
  assert.deepEqual(buttons.map(([, action, , label]) => [action, label]), [
    ['start', 'Start'], ['restart', 'Restart'], ['stop', 'Stop'],
    ['delete', 'Stop and delete (w/o images)'], ['delete-images', 'Stop and delete (with images)'],
  ]);
  assert.match(buttons[3][2], /title="It deletes the containers, volumes and networks of this deployment, but ignores the images"/);
  assert.match(buttons[4][2], /title="It deletes the containers, volumes, networks and images of this deployment"/);
  assert.doesNotMatch(controls, /Exit behaviors|Exit [234]/);
  for (const action of ['start', 'restart', 'stop']) {
    await page.fire(`[data-action="${action}"]`, 'click');
  }
  assert.deepEqual(page.requests, ['start', 'restart', 'stop'].map((action) => ({ url: '/api/action', data: { action, workdir: '/tmp/labs_4170' } })));
  assert.equal(page.state.exiting, false);
  assert.equal(page.state.connected, true);
});

for (const action of ['delete', 'delete-images']) {
  test(`${action} in Monitor confirms immediate cleanup without changing the exit preference`, async () => {
    const page = fixture({ mode: 'stop' });
    page.element('#workdir-base').value = '/tmp/unsaved';
    await page.fire(`[data-action="${action}"]`, 'click');
    assert.equal(page.element('#cleanup-dialog').open, true);
    assert.equal(page.element('#cleanup-kicker').textContent, 'DELETE NOW');
    assert.equal(page.element('#cleanup-title').textContent, `Stop and delete (${action === 'delete' ? 'w/o' : 'with'} images)?`);
    assert.equal(page.element('#confirm-cleanup').textContent, 'Delete now');
    assert.match(page.element('#cleanup-description').textContent, /entire deployment directory \(\/tmp\/labs_4170\)/);
    assert.doesNotMatch(page.element('#cleanup-description').textContent, /unsaved|stale/);
    assert.match(page.element('#cleanup-description').textContent, /dashboard stays open/);
    assert.doesNotMatch(page.element('#cleanup-description').textContent, /Nothing is deleted until/);
    assert.equal(page.requests.length, 0);
    page.element('#confirmation').value = 'delete';
    await page.fire('#cleanup-form', 'submit');
    assert.equal(page.requests.length, 0);
    page.element('#confirmation').value = 'DELETE';
    await page.fire('#cleanup-form', 'submit');
    assert.deepEqual(page.requests, [{ url: '/api/action', data: { action, confirmation: 'DELETE', workdir: '/tmp/labs_4170' } }]);
    assert.equal(page.state.config.exitMode, 'stop');
    assert.equal(page.state.exiting, false);
    assert.equal(page.state.connected, true);
    assert.equal(page.element('#cleanup-dialog').open, false);
    assert.equal(page.element('#log-details').open, true);
  });
}

test('canceling immediate cleanup cannot send an action or leak into an exit preference', async () => {
  const page = fixture();
  await page.fire('[data-action="delete-images"]', 'click');
  await page.fire('#cancel-cleanup', 'click');
  page.element('#confirmation').value = 'DELETE';
  await page.fire('#cleanup-form', 'submit');
  assert.equal(page.requests.length, 0);
  page.element('#exit-mode').value = 'delete';
  await page.fire('#exit-mode', 'change');
  assert.equal(page.element('#cleanup-kicker').textContent, 'DELETE ON EXIT');
  assert.equal(page.element('#confirm-cleanup').textContent, 'Save exit mode');
  page.element('#confirmation').value = 'DELETE';
  await page.fire('#cleanup-form', 'submit');
  assert.deepEqual(page.requests, [{ url: '/api/settings', data: { exitMode: 'delete', confirmation: 'DELETE', workdir: '/tmp/labs_4170' } }]);
});

for (const immediate of [false, true]) {
  test(`${immediate ? 'immediate' : 'exit-mode'} confirmation submits the path shown even if another client changes it`, async () => {
    const page = fixture();
    if (immediate) await page.fire('[data-action="delete"]', 'click');
    else {
      page.element('#exit-mode').value = 'delete';
      await page.fire('#exit-mode', 'change');
    }
    page.state.status.deployment.workdir = '/tmp/other_4170';
    page.element('#confirmation').value = 'DELETE';
    await page.fire('#cleanup-form', 'submit');
    assert.equal(page.requests[0].data.workdir, '/tmp/labs_4170');
    assert.equal(page.requests[0].url, immediate ? '/api/action' : '/api/settings');
  });
}

test('a failed immediate cleanup keeps the dashboard and saved exit behavior available', async () => {
  const page = fixture({ mode: 'stop', failAction: true });
  await page.fire('[data-action="delete"]', 'click');
  page.element('#confirmation').value = 'DELETE';
  await page.fire('#cleanup-form', 'submit');
  assert.match(page.element('#notice').textContent, /Connection failed/);
  assert.equal(page.state.submitting, false);
  assert.equal(page.state.connected, true);
  assert.equal(page.state.exiting, false);
  assert.equal(page.state.config.exitMode, 'stop');
});

test('cleanup allows orphan resources without containers and all actions lock while busy or disconnected', () => {
  const page = fixture();
  page.updateControls();
  assert.equal(page.element('[data-action="stop"]').disabled, true);
  for (const action of ['delete', 'delete-images']) assert.equal(page.element(`[data-action="${action}"]`).disabled, false);
  page.state.status.job = { status: 'running' };
  page.updateControls();
  for (const action of ['start', 'restart', 'stop', 'delete', 'delete-images']) assert.equal(page.element(`[data-action="${action}"]`).disabled, true);
  page.state.status.job = null;
  page.state.connected = false;
  page.updateControls();
  for (const action of ['start', 'restart', 'stop', 'delete', 'delete-images']) assert.equal(page.element(`[data-action="${action}"]`).disabled, true);
});

test('submitting a canceled deletion confirmation cannot trigger immediate cleanup', async () => {
  const page = fixture();
  page.element('#exit-mode').value = 'delete-images';
  await page.fire('#exit-mode', 'change');
  await page.fire('#cancel-cleanup', 'click');
  page.element('#confirmation').value = 'DELETE';
  await page.fire('#cleanup-form', 'submit');
  assert.equal(page.requests.length, 0);
  assert.equal(page.state.config.exitMode, 'keep');
});
