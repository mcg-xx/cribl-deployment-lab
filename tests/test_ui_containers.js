'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../ui/app.js'), 'utf8').replace(/\ninitialize\(\);\s*$/, '');
const html = readFileSync(path.join(__dirname, '../ui/index.html'), 'utf8');

function container(id, state = 'running', overrides = {}) {
  return {
    id, name: `stream${id}`, service: `stream${id}`, image: 'cribl/cribl:4.19.1', state,
    status: state === 'exited' ? 'Exited (137) 2 minutes ago' : 'Up 3 minutes', ports: '',
    ...overrides,
  };
}

function fixture(containers, { failAction = false, deferAction = false, criblUrl = null } = {}) {
  const elements = new Map();
  let activeElement = null;
  function node(tagName = 'div') {
    return {
      tagName: tagName.toUpperCase(), children: [], dataset: {}, attributes: {}, listeners: {},
      value: '', className: '', hidden: false, disabled: false, open: false, _text: '',
      classList: { toggle() {}, add() {}, remove() {} },
      get textContent() { return this._text + this.children.map((child) => child.textContent).join(''); },
      set textContent(value) { this._text = String(value); this.children = []; },
      set innerHTML(value) { throw new Error(`HTML interpolation is unsafe: ${value}`); },
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) {
        if (descendants(this).includes(activeElement)) activeElement = null;
        this._text = '';
        this.children = children;
      },
      setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name.startsWith('data-')) this.dataset[name.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase())] = String(value);
      },
      getAttribute(name) { return this.attributes[name]; },
      addEventListener(event, listener) { this.listeners[event] = listener; },
      focus(options) { if (!this.disabled) { activeElement = this; this.focusOptions = options; } },
      showModal() { this.open = true; },
      close() { this.open = false; this.listeners.close?.(); },
    };
  }
  function element(selector) {
    if (!elements.has(selector)) elements.set(selector, node());
    return elements.get(selector);
  }
  function descendants(parent) {
    return parent.children.flatMap((child) => [child, ...descendants(child)]);
  }
  const stackActions = [...html.matchAll(/data-action="([^"]+)"/g)].map(([, action], index) => {
    const button = node('button');
    button.dataset.action = action;
    elements.set(`stack-action-${index}`, button);
    return button;
  });
  const rowActions = () => descendants(element('#container-rows')).filter((child) => child.dataset.action);
  const requests = [];
  let releaseAction;
  const context = vm.createContext({
    document: {
      get activeElement() { return activeElement; },
      querySelector: element,
      querySelectorAll: (selector) => selector === '[data-action]' ? [...stackActions, ...rowActions()] : [],
      createElement: node,
    },
    async fetch(url, options) {
      requests.push({ url, data: JSON.parse(options.body) });
      if (deferAction) await new Promise((resolve) => { releaseAction = resolve; });
      return { ok: !failAction, async json() {
        return failAction ? { error: 'Container could not be restarted' } : { job: { status: 'running', phase: 'queued', feature: 'stack', logs: [] } };
      } };
    },
  });
  vm.runInContext(source, context);
  const renderJob = context.renderJob;
  vm.runInContext(`
    state.config = { csrfToken: 'test', features: [], exitMode: 'keep' };
    state.status = { docker: { available: true }, deployment: { exists: true, features: ['stack'], workdir: '/tmp/labs_4191' }, containers: [] };
    state.connected = true;
    refreshStatus = async () => {};
  `, context);
  const state = vm.runInContext('state', context);
  state.status.containers = containers;
  state.status.criblUrl = criblUrl;
  context.renderContainers();
  return {
    element, state, requests, rowActions, stackActions,
    get activeElement() { return activeElement; },
    render: context.renderContainers, renderJob, message: context.message, updateControls: context.updateControls,
    descendants: () => descendants(element('#container-rows')),
    action(id, action) {
      const button = rowActions().find((button) => button.dataset.containerId === id && button.dataset.action === action);
      assert.ok(button, `${action} button for ${id}`);
      return button;
    },
    async click(button) {
      if (!button.disabled) await button.listeners.click({ target: button, currentTarget: button, preventDefault() {} });
    },
    releaseAction() { releaseAction(); },
  };
}

for (const action of ['start', 'stop', 'restart']) {
  test(`${action} targets the selected container rather than another row or the whole stack`, async () => {
    const page = fixture([container('healthy'), container('crashed', action === 'stop' ? 'running' : 'exited')]);
    const button = page.action('crashed', action);
    assert.equal(button.disabled, false);
    assert.equal(button.getAttribute('aria-label'), `${action[0].toUpperCase() + action.slice(1)} streamcrashed`);
    await page.click(button);
    assert.deepEqual(page.requests, [{ url: '/api/container-action', data: { action, containerId: 'crashed', workdir: '/tmp/labs_4191' } }]);
    assert.equal(page.element('#log-details').open, true);
    assert.equal(page.element('#notice-bar').hidden, false);
    assert.equal(page.element('#notice-job-title').textContent, 'Queued · stack');
  });
}

test('Open Cribl follows the running Leader and standalone UI links provided by the server', () => {
  const link = html.match(/<a\b[^>]*id="cribl-link"[^>]*>/)[0];
  assert.match(link, /class="button primary compact"/);
  assert.match(link, /title="Opens the Cribl UI in a new tab\."/);
  assert.match(link, /target="_blank"/);
  for (const service of ['leader', 'stream', 'stream2', 'edge1']) {
    const cribl = container('cribl-id', 'running', { name: `${service}_4170`, service, criblUrl: 'http://localhost:19000', ports: '127.0.0.1:19000->9000/tcp' });
    const page = fixture([cribl], { criblUrl: cribl.criblUrl });
    assert.equal(page.element('#cribl-link').hidden, false);
    assert.equal(page.element('#cribl-link').href, 'http://localhost:19000');
    const rowLink = page.descendants().find((node) => node.tagName === 'A');
    assert.equal(rowLink.href, 'http://localhost:19000');
    assert.equal(rowLink.target, '_blank');
    assert.match(rowLink.getAttribute('aria-label'), /Open Cribl UI/);
    cribl.state = 'exited';
    page.render();
    assert.equal(page.element('#cribl-link').hidden, true);
    assert.ok(page.descendants().every((node) => node.tagName !== 'A'));
  }
});

test('primary UI prefers the Leader and never invents worker links or accepts unsafe URLs', () => {
  const page = fixture([
    container('stream', 'running', { service: 'stream', criblUrl: 'http://localhost:19010' }),
    container('worker', 'running', { service: 'worker1', ports: '127.0.0.1:19020->9000/tcp' }),
    container('leader', 'running', { service: 'leader', criblUrl: 'http://localhost:19000' }),
    container('unsafe', 'running', { criblUrl: 'javascript:alert(1)' }),
    container('remote', 'running', { criblUrl: 'https://example.com:443' }),
  ], { criblUrl: 'http://localhost:19000' });
  assert.equal(page.element('#cribl-link').href, 'http://localhost:19000');
  assert.equal(page.descendants().filter((node) => node.tagName === 'A').length, 2);
  for (const url of ['javascript:alert(1)', 'https://example.com:443', 'http://localhost:19999']) {
    page.state.status.criblUrl = url;
    page.render();
    assert.equal(page.element('#cribl-link').hidden, true);
  }
});

test('Open Cribl follows the primary Stream instance when Docker returns stream2 first', () => {
  const first = container('first', 'running', { service: 'stream', criblUrl: 'http://localhost:9000' });
  const second = container('second', 'running', { service: 'stream2', criblUrl: 'http://localhost:9001' });
  const page = fixture([second, first], { criblUrl: first.criblUrl });
  assert.equal(page.element('#cribl-link').hidden, false);
  assert.equal(page.element('#cribl-link').href, first.criblUrl);
  assert.deepEqual(page.descendants().filter((node) => node.tagName === 'A').map((node) => node.href), [second.criblUrl, first.criblUrl]);
});

test('Monitor follows action progress and errors, points to health below, and clears on deployment switch', () => {
  const page = fixture([]);
  page.renderJob();
  assert.equal(page.element('#monitor-job').hidden, true);
  for (const status of ['running', 'completed', 'failed']) {
    page.state.status.job = { status, phase: 'starting', feature: 'stack', logs: ['Starting containers'], error: status === 'failed' ? '<failed to start>' : '' };
    page.renderJob();
    assert.equal(page.element('#monitor-job').hidden, false);
    for (const suffix of ['indicator', 'title']) {
      assert.equal(page.element(`#monitor-job-${suffix}`).textContent, page.element(`#job-${suffix}`).textContent);
    }
    if (status === 'completed') {
      assert.equal(page.element('#monitor-job-title').textContent, 'Action completed');
      assert.match(page.element('#monitor-job-detail').textContent, /health below/);
      assert.equal(page.element('#job-detail').textContent, 'See Overview for current container health.');
    } else {
      assert.equal(page.element('#monitor-job-detail').textContent, page.element('#job-detail').textContent);
    }
    if (status === 'failed') assert.equal(page.element('#monitor-job-detail').textContent, '<failed to start>');
  }
  page.state.status.job = null;
  page.renderJob();
  assert.equal(page.element('#monitor-job').hidden, true);
});

test('shared banner follows Activity status and clears with the selected deployment without losing other notices', () => {
  const page = fixture([]);
  page.renderJob();
  assert.equal(page.element('#notice-bar').hidden, true);
  assert.equal(page.element('#notice-job').hidden, true);
  for (const [status, title] of [['running', 'Starting · stack'], ['succeeded', 'Action completed'], ['failed', 'Action needs attention']]) {
    page.state.status.job = { status, phase: 'starting', feature: 'stack', logs: [], error: status === 'failed' ? '<failed to start>' : null };
    page.renderJob();
    assert.equal(page.element('#notice-bar').hidden, false);
    assert.equal(page.element('#notice-job').hidden, false);
    assert.equal(page.element('#notice-job-title').textContent, title);
    for (const suffix of ['indicator', 'title']) {
      assert.equal(page.element(`#notice-job-${suffix}`).textContent, page.element(`#job-${suffix}`).textContent);
    }
    assert.equal(page.element('#notice-job-detail').textContent, status === 'failed' ? '<failed to start>' : '');
    if (status === 'running') {
      for (const prefix of ['job', 'monitor-job', 'notice-job']) assert.equal(page.element(`#${prefix}-detail`).textContent, '');
    }
  }
  page.message('Could not copy the password: Clipboard access was denied.', true);
  page.renderJob();
  assert.match(page.element('#notice').textContent, /Clipboard access was denied/);
  assert.equal(page.element('#notice').hidden, false);
  page.message('');
  assert.equal(page.element('#notice-bar').hidden, false);
  page.state.status.job = null;
  page.renderJob();
  assert.equal(page.element('#notice-bar').hidden, true);
  assert.equal(page.element('#notice-job').hidden, true);
  page.message('Deployment selected.');
  page.renderJob();
  assert.equal(page.element('#notice-bar').hidden, false);
  assert.equal(page.element('#notice').textContent, 'Deployment selected.');
});

test('row controls respect container states and cannot rerun one-shot setup services', async () => {
  const states = ['created', 'exited', 'running', 'restarting', 'paused', 'dead', 'removing', ''];
  const page = fixture([
    ...states.map((state, index) => container(String(index), state)),
    ...['setup'].map((service) => container(service, 'exited', { service, status: 'Exited (0) 2 minutes ago' })),
  ]);
  for (const [index, state] of states.entries()) {
    assert.equal(page.action(String(index), 'start').disabled, !['created', 'exited'].includes(state), `start in ${state}`);
    assert.equal(page.action(String(index), 'stop').disabled, !['running', 'restarting', 'paused'].includes(state), `stop in ${state}`);
    assert.equal(page.action(String(index), 'restart').disabled, !['created', 'exited', 'running', 'restarting'].includes(state), `restart in ${state}`);
  }
  for (const service of ['setup']) {
    for (const action of ['start', 'stop', 'restart']) {
      const button = page.action(service, action);
      assert.equal(button.disabled, true, `${action} ${service}`);
      await page.click(button);
    }
  }
  assert.equal(page.requests.length, 0);
});

test('busy, disconnected and unavailable Docker lock controls, including newly filtered rows', () => {
  const page = fixture([container('running'), container('crashed', 'exited')]);
  const locks = [
    () => { page.state.status.job = { status: 'running' }; },
    () => { page.state.submitting = true; },
    () => { page.state.exiting = true; },
    () => { page.state.connected = false; },
    () => { page.state.status.docker.available = false; },
  ];
  for (const lock of locks) {
    lock();
    page.updateControls();
    assert.ok([...page.rowActions(), ...page.stackActions].every((button) => button.disabled));
    page.element('#container-search').value = 'crashed';
    page.render();
    assert.equal(page.rowActions().length, 3);
    assert.ok(page.rowActions().every((button) => button.disabled));
    page.state.status.job = null;
    page.state.submitting = false;
    page.state.exiting = false;
    page.state.connected = true;
    page.state.status.docker.available = true;
    page.element('#container-search').value = '';
    page.render();
    assert.equal(page.action('running', 'stop').disabled, false);
    assert.equal(page.action('crashed', 'start').disabled, false);
  }
});

test('pending requests lock rerendered controls and errors restore them with a visible notice', async () => {
  const page = fixture([container('healthy'), container('crashed', 'exited')], { failAction: true, deferAction: true });
  const pending = page.click(page.action('crashed', 'restart'));
  assert.equal(page.state.submitting, true);
  page.element('#container-search').value = 'crashed';
  page.render();
  for (const button of page.rowActions()) {
    assert.equal(button.disabled, true);
    await page.click(button);
  }
  assert.equal(page.requests.length, 1);
  page.releaseAction();
  await pending;
  assert.equal(page.state.submitting, false);
  assert.equal(page.action('crashed', 'start').disabled, false);
  assert.equal(page.action('crashed', 'restart').disabled, false);
  assert.equal(page.element('#notice').hidden, false);
  assert.match(page.element('#notice').textContent, /Container could not be restarted/);
});

test('polling preserves the focused container action without stealing focus from other controls', () => {
  const page = fixture([container('first'), container('second')]);
  const previous = page.action('second', 'restart');
  previous.focus();
  page.state.status.containers.reverse();
  page.render();
  const current = page.action('second', 'restart');
  assert.notEqual(current, previous);
  assert.equal(page.activeElement, current);
  assert.equal(current.focusOptions.preventScroll, true);
  const search = page.element('#container-search');
  search.focus();
  page.render();
  assert.equal(page.activeElement, search);
  page.action('second', 'restart').focus();
  page.state.submitting = true;
  page.render();
  assert.equal(page.action('second', 'restart').disabled, true);
  assert.equal(page.activeElement, null);
});

test('container names and images remain text and filtering preserves action identity', async () => {
  const name = '<img src=x onerror=alert(1)>';
  const image = '<script>alert(2)</script>';
  const page = fixture([container('safe'), container('unsafe', 'exited', { name, image })]);
  assert.ok(page.descendants().some((node) => node.className === 'container-name' && node.textContent === name));
  assert.ok(page.descendants().some((node) => node.className === 'container-image' && node.textContent === image));
  assert.ok(page.descendants().some((node) => node.className === 'container-actions'));
  const logos = page.descendants().filter((node) => node.tagName === 'IMG');
  assert.equal(logos.length, 2);
  assert.ok(logos.every((node) => node.className === 'container-logo' && node.alt === '' && node.src.startsWith('/icons/')));
  assert.equal(logos[1].src, '/icons/docker.svg');
  assert.ok(page.descendants().every((node) => node.tagName !== 'SCRIPT'));
  page.element('#container-search').value = 'alert(2)';
  page.render();
  assert.equal(page.element('#container-rows').children.length, 1);
  assert.equal(page.element('#container-count').textContent, '2');
  await page.click(page.action('unsafe', 'start'));
  assert.deepEqual(page.requests, [{ url: '/api/container-action', data: { action: 'start', containerId: 'unsafe', workdir: '/tmp/labs_4191' } }]);
});

test('shared Cribl image uses the official symbol for each service role', () => {
  const cases = [
    ['worker1', 'cribl-stream.svg'],
    ['worker2', 'cribl-stream.svg'],
    ['worker4', 'cribl-stream.svg'],
    ['stream', 'cribl-stream.svg'],
    ['stream2', 'cribl-stream.svg'],
    ['edge1', 'cribl-edge.svg'],
    ['edge2', 'cribl-edge.svg'],
    ['leader', 'cribl.svg'],
  ];
  const page = fixture(cases.map(([service], index) => container(String(index), 'running', {
    image: 'cribl/cribl:4.1.3', service, name: `cribl_413_lab-${service}-1`,
  })));
  const logos = page.descendants().filter((node) => node.className === 'container-logo');
  assert.deepEqual(logos.map((logo) => logo.src), cases.map(([, file]) => `/icons/${file}`));
});

test('product logos follow images across versions, registries and setup containers', () => {
  const cases = [
    ['cribl/cribl:4.17.0', 'cribl.svg'],
    ['docker.io/cribl/cribl:4.16.0', 'cribl.svg'],
    ['registry.example:5000/team/cribl@sha256:abcdef', 'cribl.svg'],
    ['cribl-edge:4.17.0', 'cribl-edge.svg'],
    ['unknown:latest', 'docker.svg'],
  ];
  const page = fixture(cases.map(([image], index) => container(String(index), 'running', { image, service: 'setup' })));
  const identities = page.descendants().filter((node) => node.className === 'container-identity');
  for (const [index, [, file]] of cases.entries()) {
    const [logo, copy] = identities[index].children;
    assert.equal(logo.src, `/icons/${file}`);
    assert.ok(readFileSync(path.join(__dirname, '../ui', logo.src)));
    assert.equal(copy.className, 'container-copy');
    assert.deepEqual(copy.children.map((node) => node.className), ['container-name', 'container-image', 'container-actions']);
  }
});
