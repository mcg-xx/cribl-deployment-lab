'use strict';

const $ = (selector) => document.querySelector(selector);
const state = { config: null, status: null, catalog: null, portsWorkdir: null, versionsLoading: false, submitting: false, previewing: false, connected: false, exiting: false, savingExit: false, copyingPassword: false, newDeployment: false, architectureOpen: false };
const oneShotServices = ['setup'];
const containerActionStates = { start: ['created', 'exited'], stop: ['running', 'restarting', 'paused'], restart: ['created', 'exited', 'running', 'restarting'] };
const componentHints = { edge: 'Collect at the edge', datagen: 'Sample events → DevNull' };
const exitHints = {
  keep: 'Containers keep running and their ports stay in use. Restart the dashboard to reconnect.',
  stop: 'Stop this stack’s containers and release their ports. Keep containers, networks, volumes, configuration and images.',
  delete: 'On exit, stop and delete this stack’s containers, networks, volumes and entire deployment directory ($WORKDIR), including all configuration and stored data. Keep images. Data deletion cannot be undone.',
  'delete-images': 'On exit, stop and delete this stack’s containers, networks, volumes, images and entire deployment directory ($WORKDIR), including all configuration and stored data. Images used by other containers are kept. Data deletion cannot be undone.',
};
let catalogRequest = 0;
let statusPending = null;
let imagesPending = null;
let initializedDeployment = null;
let pendingExitMode = null;
let pendingImmediateCleanup = false;
let pendingCleanupWorkdir = null;
let pendingDeployment = null;
let previousSetup = 'cluster';
let architectureZoom = 1;

function renderPage(focus = false) {
  const pages = {
    '/': ['overview', 'Overview', 'Deployment overview', 'Build your environment. Follow every service.'],
    '/ports': ['ports', 'Port assignments', 'Port assignments', 'Browse saved ports for running and stopped deployments.'],
    '/images': ['images', 'Docker images', 'Docker images', 'Browse downloaded Cribl lab images and their version tags.'],
    '/activity': ['activity', 'Activity', 'Activity', 'Follow image downloads, setup, and startup for the selected deployment.'],
  };
  const path = pages[window.location.pathname] ? window.location.pathname : '/';
  const [page, label, title, description] = pages[path];
  for (const section of document.querySelectorAll('[data-page]')) section.hidden = section.dataset.page !== page;
  for (const link of document.querySelectorAll('.nav-item')) {
    const active = link.getAttribute('href') === path;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  $('#page-eyebrow').textContent = `DEPLOYMENTS / ${label.toUpperCase()}`;
  $('#page-title').textContent = title;
  $('#page-description').textContent = description;
  document.title = `${title} · Cribl deployment lab`;
  if (page === 'images') refreshImages();
  if (focus) {
    $('#main').focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }
}

function initializeNavigation() {
  renderPage();
  window.addEventListener('popstate', () => renderPage(true));
  for (const link of document.querySelectorAll('[data-navigation]')) {
    link.addEventListener('click', (event) => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      const path = link.getAttribute('href');
      if (window.location.pathname !== path) window.history.pushState(null, '', path);
      renderPage(true);
    });
  }
}

function updateNoticeVisibility() {
  const job = state.status?.job;
  const dismissed = state.dismissedNoticeJob;
  const showJob = job && !(dismissed && dismissed.id === job.id && dismissed.status === job.status);
  $('#notice-bar').hidden = !showJob && !$('#notice').textContent;
}

function message(text, error = false, version = null) {
  state.noticeVersion = version;
  const notice = $('#notice');
  notice.textContent = text;
  notice.hidden = !text;
  $('#notice-bar').classList.toggle('danger', error);
  updateNoticeVisibility();
}

async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': state.config.csrfToken },
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `Request failed (${response.status}).`);
  return result;
}

function selectedFeatures() {
  return [...new Set(['stack', ...selectedSetup().features, ...Array.from(document.querySelectorAll('#components input:checked'), (input) => input.value)])];
}

function selectedSetup() {
  return state.config?.setups?.find((setup) => setup.id === $('#setup-variant').value)
    || { id: 'cluster', label: 'Distributed Stream', components: 'Leader + 2 Stream Workers', description: 'Routing, processing and distributed data collection', minMajor: 4, features: [] };
}

function renderSetups() {
  const select = $('#setup-variant');
  select.replaceChildren();
  for (const setup of state.config.setups) {
    const option = document.createElement('option');
    option.value = setup.id;
    option.textContent = setup.label;
    select.append(option);
  }
  select.value = 'cluster';
}

function zoomArchitecture(zoom) {
  architectureZoom = Math.min(3, Math.max(0.5, zoom));
  const size = `${architectureZoom * 100}%`;
  $('#architecture-image').style.width = size;
  $('#architecture-image').style.height = size;
  $('#architecture-zoom').textContent = size;
  $('#architecture-zoom-out').disabled = architectureZoom === 0.5;
  $('#architecture-zoom-in').disabled = architectureZoom === 3;
  $('#architecture-viewport').scrollTop = 0;
  $('#architecture-viewport').scrollLeft = 0;
}

function renderArchitecturePreview() {
  $('#preview-architecture').disabled = !state.config?.setups?.length;
  $('#preview-architecture').ariaExpanded = String(state.architectureOpen);
  $('#architecture-panel').hidden = !state.architectureOpen;
  if (!state.architectureOpen) return;
  const setup = selectedSetup();
  const image = $('#architecture-image');
  if (image.dataset.setup === setup.id) return;
  image.dataset.setup = setup.id;
  $('#architecture-title').textContent = setup.label;
  image.alt = `Architecture example for ${setup.label}: ${setup.components}.`;
  image.hidden = true;
  $('#architecture-loading').hidden = false;
  $('#architecture-error').hidden = true;
  image.src = `/architectures/${encodeURIComponent(setup.id)}.png`;
  zoomArchitecture(1);
}

function closeArchitecturePreview() {
  state.architectureOpen = false;
  renderArchitecturePreview();
  $('#preview-architecture').focus();
}

function busy() {
  return state.exiting || state.submitting || state.status?.job?.status === 'running';
}

function activeWorkdir() {
  return state.status?.deployment.workdir || state.config.workdir;
}

function exitHint(mode) {
  return exitHints[mode].replace('$WORKDIR', () => activeWorkdir() || '$WORKDIR');
}

function renderDeployments() {
  const deployments = [...(state.status.deployments || [])];
  if (!deployments.some((deployment) => deployment.workdir === activeWorkdir())) deployments.unshift(state.status.deployment);
  const portDeployment = deployments.find((deployment) => deployment.workdir === state.portsWorkdir) || state.status.deployment;
  for (const [selector, workdir] of [['#deployment-select', activeWorkdir()], ['#ports-deployment-select', portDeployment.workdir]]) {
    const select = $(selector);
    select.replaceChildren();
    select.className = '';
    for (const deployment of deployments) {
      const option = document.createElement('option');
      option.value = deployment.workdir;
      const runtimeStatus = deployment.runtimeStatus && (state.connected ? deployment.runtimeStatus : 'UNKNOWN');
      option.className = runtimeStatus ? `deployment-status-${runtimeStatus.toLowerCase()}` : '';
      option.textContent = `${runtimeStatus ? `${runtimeStatus} · ` : ''}${deployment.version || 'Not deployed'} · ${deployment.workdir}${deployment.incomplete ? ' · Needs attention' : ''}`;
      select.append(option);
      if (deployment.workdir === workdir) select.className = option.className;
    }
    select.value = workdir;
  }
  $('#ports-deployment-select').disabled = false;
  const ports = portDeployment.ports || [];
  $('#deployment-ports-empty').hidden = ports.length > 0;
  $('#deployment-ports-target').textContent = `${portDeployment.version ? `Cribl ${portDeployment.version}` : 'Not deployed'} · ${portDeployment.workdir}${state.connected ? '' : ' · Last saved view · Dashboard disconnected'}`;
  $('#activity-target').textContent = `${state.status.deployment.version ? `Cribl ${state.status.deployment.version}` : 'Not deployed'} · ${activeWorkdir()}`;
  renderPortRows('#deployment-port-rows', ports);
}

function renderPortRows(selector, ports) {
  const body = $(selector);
  body.replaceChildren();
  for (const port of ports) {
    const row = document.createElement('tr');
    for (const value of [port.service, `${port.hostPort}/${port.protocol}`, `${port.containerPort}/${port.protocol}`, port.enabled ? 'Enabled' : 'Reserved for optional component']) {
      const cell = document.createElement('td');
      cell.textContent = value;
      row.append(cell);
    }
    body.append(row);
  }
}

function resetDeploymentForm() {
  $('#deploy-error').hidden = true;
  const deployment = state.status?.deployment;
  $('#workdir-base').value = deployment?.workdirBase || state.config.workdirBase || state.config.workdir;
  $('#setup-variant').value = state.newDeployment ? 'cluster' : deployment?.setup || 'cluster';
  previousSetup = $('#setup-variant').value;
  for (const input of document.querySelectorAll('#components input')) {
    input.checked = !state.newDeployment && Boolean(deployment?.features.includes(input.value));
  }
  updateControls();
  loadVersions();
}

function supported(id, version) {
  const setup = selectedSetup();
  return (!version || Number(version.split('.')[0]) >= 4)
    && (id !== 'edge' || setup.features.includes(id) || ['cluster', 'scaled', 'hybrid'].includes(setup.preset || setup.id));
}

function renderComponents() {
  for (const feature of state.config.features.filter((feature) => feature.id !== 'stack')) {
    const label = document.createElement('label');
    label.className = 'component-option';
    label.title = feature.description;
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.value = feature.id;
    checkbox.name = 'components';
    const copy = document.createElement('span');
    const title = document.createElement('strong');
    title.textContent = feature.label;
    const hint = document.createElement('small');
    hint.textContent = componentHints[feature.id] || feature.description;
    copy.append(title, hint);
    label.append(checkbox, copy);
    $('#components').append(label);
  }
  $('#components').addEventListener('change', () => {
    updateControls();
    loadVersions();
  });
}

function updateExitPreference() {
  const mode = state.config.exitMode;
  const destructive = mode === 'delete' || mode === 'delete-images';
  $('#exit-mode').value = mode;
  $('#exit-hint').textContent = exitHint(mode);
  $('#exit-hint').classList.toggle('danger-text', destructive);
  $('#exit-dashboard').classList.toggle('destructive', destructive);
}

function updateControls() {
  const reviewing = state.previewing || Boolean(pendingDeployment);
  $('#copy-password').disabled = !state.connected || busy() || state.copyingPassword || !state.status?.deployment.exists;
  $('#exit-mode').disabled = !state.connected || state.exiting || state.savingExit || reviewing;
  $('#exit-dashboard').disabled = !state.connected || state.exiting || state.savingExit || state.submitting || reviewing;
  $('#confirm-deployment').disabled = !state.connected || busy();
  const deployment = state.newDeployment ? null : state.status?.deployment;
  const installed = deployment?.features || [];
  const active = busy();
  const selectionLocked = active || !state.connected || state.savingExit || $('#cleanup-dialog').open || reviewing;
  $('#deployment-select').disabled = Boolean(selectionLocked);
  $('#new-deployment').disabled = Boolean(selectionLocked);
  $('#new-deployment').textContent = state.newDeployment ? 'Cancel new deployment' : 'New deployment version';
  const creating = state.newDeployment || !deployment?.exists;
  $('#setup-title').textContent = creating ? 'Create a new deployment' : 'Deployment setup';
  $('#setup-mode').hidden = !creating;
  $('#setup').classList.toggle('creating-deployment', creating);
  $('#deployment-target').textContent = `Container controls and exit behavior apply to ${activeWorkdir() || 'the selected deployment'}.`;
  const fixedWorkdir = !state.newDeployment && Boolean(active || deployment?.exists || state.status?.containers.length);
  const base = $('#workdir-base').value.trim().replace(/\/+$/, '');
  const version = $('#version').value;
  $('#setup-mode').textContent = version ? `NEW · Cribl ${version}` : 'NEW DEPLOYMENT';
  if (state.noticeVersion && state.noticeVersion !== version) message('');
  const suffix = version ? `_${version.replaceAll('.', '')}` : '';
  $('#workdir-base').disabled = selectionLocked || fixedWorkdir;
  $('#workdir-preview-label').textContent = fixedWorkdir ? 'In use' : 'Will use';
  $('#workdir').textContent = fixedWorkdir ? deployment?.workdir || state.config.workdir
    : base ? `${base}${base.endsWith(suffix) ? '' : suffix}` : 'Enter a deployment directory';
  $('#workdir-hint').textContent = fixedWorkdir ? 'This directory belongs to the selected deployment. Choose New deployment to use another directory or version.'
    : 'The version suffix is added automatically: 4.17.0 uses _4170. Use an absolute path.';
  if (deployment?.exists) $('#setup-variant').value = deployment.setup || 'cluster';
  const setup = selectedSetup();
  $('#setup-variant').disabled = selectionLocked || Boolean(deployment?.exists);
  $('#setup-name').textContent = setup.label;
  $('#setup-components').textContent = setup.components;
  $('#setup-description').textContent = `Best for: ${setup.description}`;
  renderArchitecturePreview();
  $('#scenario-guide').hidden = !setup.scenario;
  $('#scenario-steps').replaceChildren();
  if (setup.scenario) {
    for (const instruction of setup.scenario.steps) {
      const step = document.createElement('li');
      step.textContent = instruction;
      $('#scenario-steps').append(step);
    }
    $('#scenario-success').textContent = `Success: ${setup.scenario.success}`;
  }
  $('#setup-hint').textContent = deployment?.exists ? 'This deployment keeps its preset. Choose New deployment for another architecture.'
    : 'Self-hosted Cribl Stream and Edge · Docker Compose V2 required.';
  for (const input of document.querySelectorAll('#components input')) {
    const present = installed.includes(input.value);
    const required = setup.features.includes(input.value);
    const incompatible = !supported(input.value, version);
    input.disabled = selectionLocked || present || required || incompatible;
    if (present || required) input.checked = true;
    else if (incompatible) input.checked = false;
    input.parentElement.querySelector('small').textContent = present ? 'Already configured' : required ? 'Included in this preset' : incompatible ? 'Unavailable for this setup' : componentHints[input.value];
  }
  const validVersion = Boolean($('#version').value) && Boolean(state.catalog?.versions.includes($('#version').value));
  const additions = selectedFeatures().filter((id) => !installed.includes(id));
  $('#version').disabled = selectionLocked || state.versionsLoading || Boolean(deployment?.exists) || !state.catalog?.versions.length;
  $('#refresh-versions').disabled = selectionLocked || state.versionsLoading;
  $('#deploy-button').disabled = selectionLocked || !state.status?.docker.available || state.versionsLoading || !validVersion || !base || additions.length === 0 || Boolean(deployment?.incomplete);
  $('#deploy-button').textContent = state.previewing ? 'Checking deployment ports…' : active ? 'Action in progress…' : deployment?.exists ? 'Add components' : `Review new Cribl ${version || ''} deployment`;
  $('#deploy-summary').textContent = deployment?.incomplete || (deployment?.exists
    ? `Version ${deployment.version || 'unknown'} is installed. Select additional components to extend this stack.`
    : `Creates a separate Cribl ${version || 'version'} deployment with its own directory, data and host ports. Review the version and port assignments before creating it.`);
  for (const button of document.querySelectorAll('[data-action]')) {
    const cleanup = button.dataset.action === 'delete' || button.dataset.action === 'delete-images';
    button.disabled = selectionLocked || !state.status?.docker.available || (!cleanup && !state.status?.containers.length);
    if (button.dataset.containerId) {
      const container = state.status?.containers.find((item) => item.id === button.dataset.containerId);
      button.disabled ||= !container || !containerActionStates[button.dataset.action]?.includes(container.state)
        || (button.dataset.action !== 'stop' && oneShotServices.includes(container.service));
    }
  }
}

async function loadVersions(refresh = false) {
  const request = ++catalogRequest;
  const previous = $('#version').value;
  state.versionsLoading = true;
  $('#version-hint').textContent = 'Checking Docker Hub for compatible Cribl releases…';
  updateControls();
  try {
    const setup = selectedSetup().id;
    const catalog = await api(`/api/versions?features=${selectedFeatures().join(',')}${setup === 'cluster' ? '' : `&setup=${setup}`}${refresh ? '&refresh=1' : ''}`);
    if (request !== catalogRequest) return;
    state.catalog = catalog;
    const select = $('#version');
    select.replaceChildren();
    const installed = !state.newDeployment && state.status?.deployment.version;
    let group;
    let major;
    for (const version of catalog.versions) {
      if (version.split('.')[0] !== major) {
        major = version.split('.')[0];
        group = document.createElement('optgroup');
        group.label = `Cribl ${major}.x`;
        select.append(group);
      }
      const option = document.createElement('option');
      option.value = version;
      option.textContent = version;
      group.append(option);
    }
    if (installed && state.status?.deployment.exists) {
      if (!catalog.versions.includes(installed)) {
        const option = document.createElement('option');
        option.value = installed;
        option.textContent = `${installed} — installed (not in available catalog)`;
        select.append(option);
      }
      select.value = installed;
    } else if (refresh && !catalog.stale && !catalog.error && catalog.versions.length) {
      select.value = catalog.versions[0];
    } else if (catalog.versions.includes(previous)) {
      select.value = previous;
    } else if (previous && catalog.versions.length) {
      message(`The selected components require a different release. Version ${select.value} is now selected; review it before deploying.`, false, select.value);
    }
    if (!select.options.length) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = 'No compatible releases available';
      select.append(option);
    }
    const date = catalog.updatedAt ? new Date(catalog.updatedAt).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
    const latest = !catalog.stale && !catalog.error && catalog.versions[0];
    let versionSummary = latest ? `Latest compatible release: ${latest}. ` : '';
    if (latest && installed && state.status?.deployment.exists && installed !== latest) {
      versionSummary += `Installed: ${installed}; existing stacks keep their version. `;
    }
    const releaseRange = '4.x and later';
    $('#version-hint').textContent = catalog.error || `${versionSummary}${catalog.versions.length} compatible releases · ${catalog.source}${date ? ` · checked ${date}` : ''}. Stable ${releaseRange} images only.`;
  } catch (error) {
    if (request !== catalogRequest) return;
    state.catalog = null;
    $('#version').replaceChildren(new Option('Unable to load releases', ''));
    $('#version-hint').textContent = `${error.message} Use Refresh releases to retry.`;
  } finally {
    if (request === catalogRequest) {
      state.versionsLoading = false;
      updateControls();
    }
  }
}

function containerBadge(container) {
  if (container.health === 'unhealthy') return ['Unhealthy', 'danger'];
  if (container.health === 'starting') return ['Starting', 'warning'];
  if (container.state === 'running') return [container.health === 'healthy' ? 'Healthy' : 'Running', 'success'];
  if (container.state === 'restarting') return ['Restarting', 'warning'];
  if (container.state === 'dead' || (container.state === 'exited' && !container.status.startsWith('Exited (0)'))) return ['Failed', 'danger'];
  if (container.state === 'exited' && oneShotServices.includes(container.service)) return ['Completed', 'neutral'];
  return [container.state ? container.state[0].toUpperCase() + container.state.slice(1) : 'Unknown', 'neutral'];
}

function containerLogo(container) {
  const image = container.image.split('/').pop().split(/[:@]/)[0].toLowerCase();
  if (image !== 'cribl' && image !== 'cribl-edge') return '/icons/docker.svg';
  const service = container.service || '';
  if (/^edge\d*$/.test(service) || image === 'cribl-edge') return '/icons/cribl-edge.svg';
  if (/^(?:worker|stream)\d*$/.test(service)) return '/icons/cribl-stream.svg';
  return '/icons/cribl.svg';
}

function containerUiUrl(container) {
  return container.state === 'running' && /^https?:\/\/(?:localhost|127\.0\.0\.1|\[::1\]):\d+\/?$/.test(container.criblUrl || '') ? container.criblUrl : null;
}

function renderContainers() {
  const focusedAction = document.activeElement?.dataset;
  const containers = state.status?.containers || [];
  const query = $('#container-search').value.trim().toLowerCase();
  const filtered = containers.filter((container) => `${container.name} ${container.image}`.toLowerCase().includes(query));
  const body = $('#container-rows');
  body.replaceChildren();
  for (const container of filtered) {
    const row = document.createElement('tr');
    const identity = document.createElement('td');
    const content = document.createElement('div');
    content.className = 'container-identity';
    const logo = document.createElement('img');
    logo.className = 'container-logo';
    logo.src = containerLogo(container);
    logo.alt = '';
    logo.width = 32;
    logo.height = 32;
    const copy = document.createElement('div');
    copy.className = 'container-copy';
    const name = document.createElement('span');
    name.className = 'container-name';
    name.textContent = container.name;
    const image = document.createElement('span');
    image.className = 'container-image';
    image.textContent = container.image;
    copy.append(name, image);
    const actions = document.createElement('div');
    actions.className = 'container-actions';
    actions.setAttribute('role', 'group');
    actions.setAttribute('aria-label', `Controls for ${container.name}`);
    for (const action of ['start', 'stop', 'restart']) {
      const button = document.createElement('button');
      const label = action[0].toUpperCase() + action.slice(1);
      button.type = 'button';
      button.className = 'button compact';
      button.textContent = label;
      button.dataset.action = action;
      button.dataset.containerId = container.id;
      button.setAttribute('aria-label', `${label} ${container.name}`);
      button.title = action !== 'stop' && oneShotServices.includes(container.service)
        ? 'One-time setup services cannot be started or restarted.' : `${label} ${container.name}`;
      const workdir = activeWorkdir();
      button.addEventListener('click', () => submit('/api/container-action', { action, containerId: container.id, workdir }));
      actions.append(button);
    }
    const url = containerUiUrl(container);
    if (url) {
      const link = document.createElement('a');
      link.className = 'button compact';
      link.href = url;
      link.target = '_blank';
      link.rel = 'noreferrer';
      link.textContent = 'Open UI ↗';
      link.setAttribute('aria-label', `Open Cribl UI for ${container.name} in a new tab`);
      actions.append(link);
    }
    copy.append(actions);
    content.append(logo, copy);
    identity.append(content);
    const statusCell = document.createElement('td');
    const badge = document.createElement('span');
    const [label, tone] = containerBadge(container);
    badge.className = `badge ${tone}`;
    badge.textContent = label;
    const detail = document.createElement('span');
    detail.className = 'container-status';
    detail.textContent = container.status;
    statusCell.append(badge, detail);
    const ports = document.createElement('td');
    ports.className = 'ports';
    ports.textContent = container.ports ? container.ports.split(', ').join('\n') : '—';
    row.append(identity, statusCell, ports);
    body.append(row);
  }
  $('#container-count').textContent = containers.length;
  $('#empty-state').hidden = filtered.length > 0;
  $('#empty-state h3').textContent = containers.length ? 'No matching containers' : 'Your services will appear here';
  $('#empty-state p').textContent = containers.length ? 'Try another name or image.' : 'Choose your version and components, then deploy your first Cribl deployment.';
  const primaryUrl = state.status?.criblUrl;
  const primaryLink = $('#cribl-link');
  primaryLink.hidden = !primaryUrl || !containers.some((container) => containerUiUrl(container) === primaryUrl);
  if (!primaryLink.hidden) primaryLink.href = primaryUrl;
  updateControls();
  if (focusedAction?.containerId) {
    const button = Array.from(document.querySelectorAll('[data-action]')).find((item) =>
      item.dataset.containerId === focusedAction.containerId && item.dataset.action === focusedAction.action);
    if (button && !button.disabled) button.focus({ preventScroll: true });
  }
}

function refreshImages() {
  if (!imagesPending) imagesPending = readImages().finally(() => { imagesPending = null; });
  return imagesPending;
}

async function readImages() {
  $('#refresh-images').disabled = true;
  $('#images-loading').hidden = $('#image-rows').children.length > 0;
  $('#images-error').hidden = true;
  try {
    const result = await api('/api/images');
    if (!result.docker.available) throw new Error(result.docker.error || 'Docker is unavailable.');
    const body = $('#image-rows');
    body.replaceChildren();
    const groups = new Map();
    for (const image of result.images) {
      if (!groups.has(image.repository)) groups.set(image.repository, []);
      groups.get(image.repository).push(image);
    }
    for (const [repository, images] of groups) {
      for (const [index, image] of images.entries()) {
        const row = document.createElement('tr');
        if (index === 0) {
          row.className = 'image-group-start';
          const identity = document.createElement('td');
          identity.className = 'image-group-identity';
          identity.rowSpan = images.length;
          const content = document.createElement('div');
          content.className = 'container-identity';
          const logo = document.createElement('img');
          logo.className = 'container-logo';
          logo.src = containerLogo({ image: repository });
          logo.alt = '';
          logo.width = 32;
          logo.height = 32;
          const copy = document.createElement('div');
          copy.className = 'container-copy';
          const name = document.createElement('span');
          name.className = 'container-name';
          const product = repository.split('/').pop();
          name.textContent = {
            cribl: 'Cribl Stream / Edge', 'cribl-edge': 'Cribl Edge',
            '<none>': 'Untagged image',
          }[product] || product;
          const source = document.createElement('span');
          source.className = 'container-image';
          source.textContent = repository;
          copy.append(name, source);
          content.append(logo, copy);
          identity.append(content);
          row.append(identity);
        }
        for (const value of [image.tag === '<none>' ? 'Untagged' : image.tag, image.id, image.size]) {
          const cell = document.createElement('td');
          cell.textContent = value;
          row.append(cell);
        }
        body.append(row);
      }
    }
    $('#image-count').textContent = result.images.length;
    $('#images-empty').hidden = result.images.length > 0;
  } catch (error) {
    $('#image-rows').replaceChildren();
    $('#image-count').textContent = '—';
    $('#images-empty').hidden = true;
    $('#images-error').textContent = `Unable to load downloaded images. ${error.message}`;
    $('#images-error').hidden = false;
  } finally {
    $('#refresh-images').disabled = false;
    $('#images-loading').hidden = true;
  }
}

function renderJob() {
  const job = state.status?.job;
  $('#monitor-job').hidden = !job;
  $('#notice-job').hidden = !job;
  updateNoticeVisibility();
  if (!job) {
    $('#job-badge').textContent = 'Idle';
    $('#job-badge').className = 'badge neutral';
    $('#job-indicator').textContent = '○';
    $('#job-indicator').classList.remove('busy');
    $('#job-title').textContent = 'Ready when you are';
    $('#job-detail').textContent = 'Container state is read directly from Docker.';
    $('#job-log').textContent = 'No activity in this dashboard session.';
    $('#log-count').textContent = '0 lines';
    return;
  }
  const running = job.status === 'running';
  const failed = job.status === 'failed';
  const label = job.phase.charAt(0).toUpperCase() + job.phase.slice(1);
  $('#job-badge').textContent = label;
  $('#job-badge').className = `badge ${running ? 'info' : failed ? 'danger' : 'success'}`;
  const feature = state.config.features.find((feature) => feature.id === job.feature)?.label || job.feature;
  for (const prefix of ['job', 'monitor-job', 'notice-job']) {
    $(`#${prefix}-indicator`).textContent = running ? '◌' : failed ? '!' : '✓';
    $(`#${prefix}-indicator`).classList.toggle('busy', running);
    $(`#${prefix}-title`).textContent = running ? `${label} · ${feature}` : failed ? 'Action needs attention' : 'Action completed';
    $(`#${prefix}-detail`).textContent = job.error || (running || prefix === 'notice-job' ? '' : prefix === 'monitor-job' ? 'See container health below for current service readiness.' : 'See Overview for current container health.');
  }
  const log = $('#job-log');
  const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 50;
  const content = job.logs.join('\n') || 'Waiting for output…';
  if (content !== log.textContent) {
    log.textContent = content;
    if (atBottom) log.scrollTop = log.scrollHeight;
  }
  $('#log-count').textContent = `${job.logs.length} lines`;
  if (failed) $('#log-details').open = true;
}

function refreshStatus() {
  if (!statusPending) statusPending = readStatus().finally(() => { statusPending = null; });
  return statusPending;
}

async function readStatus() {
  try {
    const status = await api('/api/status');
    const reconnecting = !state.connected || state.exiting || status.instanceId !== state.config.instanceId;
    if (reconnecting) {
      const config = await api('/api/config');
      if (state.exiting && config.csrfToken === state.config.csrfToken) return;
      const restarted = state.config && config.csrfToken !== state.config.csrfToken;
      state.config = config;
      state.exiting = false;
      updateExitPreference();
      if (restarted) message('Dashboard reconnected. Existing containers have been detected.');
    }
    const switched = status.deployment.workdir !== state.status?.deployment.workdir;
    if ((switched || reconnecting) && pendingDeployment) {
      pendingDeployment = null;
      $('#deployment-dialog').close();
      message('The selected deployment or dashboard session changed. Review the new deployment again.', true);
    }
    if (switched) state.newDeployment = false;
    if (reconnecting || switched || status.deployment.workdirBase !== state.status?.deployment.workdirBase) {
      $('#deploy-error').hidden = true;
      $('#workdir-base').value = status.deployment.workdirBase || state.config.workdirBase || state.config.workdir;
    }
    state.status = status;
    state.connected = true;
    if (!state.savingExit && pendingExitMode === null) {
      state.config.exitMode = status.exitMode;
      updateExitPreference();
    }
    $('#connection-error').hidden = true;
    $('#docker-error').textContent = status.docker.error || '';
    $('#docker-error').hidden = status.docker.available;
    $('#live-status').classList.toggle('offline', !status.docker.available);
    $('#live-status').replaceChildren();
    const dot = document.createElement('span');
    dot.className = 'dot';
    $('#live-status').append(dot, document.createTextNode(status.docker.available ? 'Live · every 3s' : 'Docker unavailable'));
    $('#stack-version').textContent = status.deployment.version || 'Not deployed';
    $('#stack-caption').textContent = status.deployment.exists ? `${status.deployment.features.length} components configured` : 'Create your first stack';
    const running = status.containers.filter((container) => container.state === 'running').length;
    $('#running-count').textContent = status.docker.available ? String(running).padStart(2, '0') : '—';
    $('#running-caption').textContent = status.docker.available ? `of ${status.containers.length} containers` : 'Check Docker connection';
    const published = new Set();
    for (const container of status.containers) {
      for (const match of container.ports.matchAll(/:(\d+)->\d+\/(tcp|udp)/g)) published.add(`${match[1]}/${match[2]}`);
    }
    $('#ports-count').textContent = status.docker.available ? String(published.size).padStart(2, '0') : '—';
    const key = JSON.stringify([status.deployment.workdir, status.deployment.exists, status.deployment.version, status.deployment.setup, status.deployment.features]);
    const changed = initializedDeployment !== key;
    const wasInitialized = initializedDeployment !== null;
    const previouslyBusy = state.wasJobRunning;
    state.wasJobRunning = status.job?.status === 'running';
    if (changed && !state.newDeployment) {
      initializedDeployment = key;
      if (!status.deployment.exists && wasInitialized) $('#setup-variant').value = 'cluster';
      previousSetup = status.deployment.exists ? status.deployment.setup || 'cluster' : $('#setup-variant').value;
      for (const input of document.querySelectorAll('#components input')) {
        if (status.deployment.features.includes(input.value)) input.checked = true;
        else if (switched || (!status.deployment.exists && wasInitialized)) input.checked = false;
        else if (status.deployment.exists && !supported(input.value, status.deployment.version)) input.checked = false;
      }
    }
    renderDeployments();
    renderContainers();
    renderJob();
    updateControls();
    if ((changed && wasInitialized || previouslyBusy && !state.wasJobRunning) && !busy() && !state.previewing && !pendingDeployment) loadVersions();
  } catch (error) {
    state.connected = false;
    $('#connection-error').textContent = `Dashboard connection lost. ${error.message} Start the local server to reconnect.`;
    $('#connection-error').hidden = state.exiting;
    $('#live-status').textContent = state.exiting ? 'Dashboard exited' : 'Disconnected';
    $('#live-status').classList.add('offline');
    if (state.status) renderDeployments();
    updateControls();
  }
}

async function reviewDeployment(data) {
  const errorNotice = $('#deploy-error');
  errorNotice.hidden = true;
  state.previewing = true;
  updateControls();
  message('');
  const instanceId = state.config.instanceId;
  try {
    const preview = await api('/api/deploy-preview', data);
    if (!state.connected || activeWorkdir() !== data.currentWorkdir || preview.currentWorkdir !== data.currentWorkdir || instanceId !== state.config.instanceId) {
      throw new Error('The selected deployment or dashboard session changed. Review the new deployment again.');
    }
    pendingDeployment = { ...data, portOffset: preview.portOffset };
    $('#deployment-review-title').textContent = `Create NEW deployment — Cribl ${preview.version}`;
    $('#deployment-review-workdir').textContent = preview.workdir;
    const selected = state.status.deployment;
    $('#deployment-review-current').textContent = selected.exists
      ? `Your selected Cribl ${selected.version} deployment at ${selected.workdir} continues separately. This creates another deployment; it does not upgrade that version.`
      : 'This creates a new deployment with its own configuration and data.';
    renderPortRows('#deployment-review-ports', preview.ports);
    $('#confirm-deployment').textContent = `Create Cribl ${preview.version} deployment`;
    $('#deployment-dialog').showModal();
  } catch (error) {
    pendingDeployment = null;
    errorNotice.textContent = `Could not review the new deployment: ${error.message}`;
    errorNotice.hidden = false;
    message(errorNotice.textContent, true);
  } finally {
    state.previewing = false;
    updateControls();
  }
}

async function submit(path, data) {
  state.submitting = true;
  updateControls();
  message('');
  try {
    const result = await api(path, data);
    if (path === '/api/deploy' && data.create) state.newDeployment = false;
    state.status.job = result.job;
    $('#log-details').open = true;
    renderJob();
    if (statusPending) await statusPending;
    await refreshStatus();
  } catch (error) {
    message(error.message + (data.portOffset !== undefined && path === '/api/deploy' ? ' Review the new deployment again to check its ports.' : ''), true);
  } finally {
    state.submitting = false;
    updateControls();
  }
}

async function saveExitMode(exitMode, confirmation, workdir = activeWorkdir()) {
  state.savingExit = true;
  updateControls();
  try {
    const settings = await api('/api/settings', { exitMode, confirmation, workdir });
    state.config.exitMode = settings.exitMode;
    message('Exit behavior saved for this session. ' + exitHint(settings.exitMode));
  } catch (error) {
    message(`Exit preference was not changed: ${error.message}`, true);
  } finally {
    state.savingExit = false;
    updateExitPreference();
    updateControls();
  }
}

function confirmDeletion(exitMode, immediate = false) {
  pendingExitMode = exitMode;
  pendingImmediateCleanup = immediate;
  pendingCleanupWorkdir = activeWorkdir();
  const number = exitMode === 'delete' ? '3' : '4';
  $('#cleanup-kicker').textContent = immediate ? 'DELETE NOW' : 'DELETE ON EXIT';
  $('#cleanup-title').textContent = immediate ? `Stop and delete (${exitMode === 'delete' ? 'w/o' : 'with'} images)?` : `Enable Exit ${number}?`;
  $('#cleanup-description').textContent = immediate
    ? `${exitHint(exitMode).replace('On exit, stop', 'Stop')} The dashboard stays open. Your saved exit behavior is unchanged.`
    : `${exitHint(exitMode)} This arms deletion for Exit dashboard, Ctrl+C and terminal closure. Nothing is deleted until the server exits.`;
  $('#confirm-cleanup').textContent = immediate ? 'Delete now' : 'Save exit mode';
  $('#confirmation').value = '';
  $('#cleanup-dialog').showModal();
  updateControls();
}

$('#ports-deployment-select').addEventListener('change', () => {
  state.portsWorkdir = $('#ports-deployment-select').value;
  renderDeployments();
});
$('#deployment-select').addEventListener('change', async () => {
  if ($('#deployment-select').disabled) return;
  const workdir = $('#deployment-select').value;
  if (workdir === activeWorkdir()) return;
  state.submitting = true;
  updateControls();
  try {
    await api('/api/select', { workdir, currentWorkdir: activeWorkdir() });
    state.newDeployment = false;
    message('Deployment selected. Exit behavior has been reset to keep containers running.');
    if (statusPending) await statusPending;
    await refreshStatus();
  } catch (error) {
    $('#deployment-select').value = activeWorkdir();
    message(`Could not select deployment: ${error.message}`, true);
  } finally {
    state.submitting = false;
    updateControls();
    loadVersions();
  }
});
$('#new-deployment').addEventListener('click', () => {
  if ($('#new-deployment').disabled) return;
  state.newDeployment = !state.newDeployment;
  message('');
  resetDeploymentForm();
});
$('#exit-mode').addEventListener('change', () => {
  const mode = $('#exit-mode').value;
  if (mode === 'delete' || mode === 'delete-images') {
    updateExitPreference();
    confirmDeletion(mode);
  } else saveExitMode(mode);
});
$('#exit-dashboard').addEventListener('click', async () => {
  state.exiting = true;
  updateControls();
  try {
    const exitMode = state.config.exitMode;
    const workdir = activeWorkdir();
    const result = await api('/api/shutdown', { exitMode, workdir });
    state.connected = false;
    message('Exit requested. ' + exitHint(result.exitMode) + ' Check the terminal for completion or errors.');
  } catch (error) {
    state.exiting = false;
    message(`Could not exit the dashboard: ${error.message}`, true);
  } finally {
    updateControls();
  }
});

$('#copy-password').addEventListener('click', async () => {
  if ($('#copy-password').disabled) return;
  const workdir = activeWorkdir();
  state.copyingPassword = true;
  updateControls();
  try {
    if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') throw new Error('Clipboard access is unavailable. Open the dashboard at its localhost URL or copy CRIBL_ADMIN_PASSWORD from .env.');
    const contents = api('/api/password', { workdir }).then(({ password }) => {
      if (workdir !== activeWorkdir()) throw new Error('The selected deployment changed. Try again.');
      return new Blob([password], { type: 'text/plain' });
    });
    // Clipboard access can be rejected before the browser consumes this promise.
    contents.catch(() => {});
    try {
      // Start the write during the click so Safari retains its required user gesture.
      await navigator.clipboard.write([new ClipboardItem({ 'text/plain': contents })]);
    } catch {
      await contents;
      throw new Error('Clipboard access was denied. Allow clipboard access in your browser or copy CRIBL_ADMIN_PASSWORD from .env.');
    }
    message('Password for the admin user copied to clipboard.');
  } catch (error) {
    message(`Could not copy the password: ${error.message}`, true);
  } finally {
    state.copyingPassword = false;
    updateControls();
  }
});

$('#preview-architecture').addEventListener('click', () => {
  if (state.architectureOpen) return closeArchitecturePreview();
  state.architectureOpen = true;
  $('#architecture-image').dataset.setup = '';
  renderArchitecturePreview();
  $('#architecture-title').focus();
});
$('#close-architecture').addEventListener('click', closeArchitecturePreview);
$('#architecture-panel').addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    event.preventDefault();
    closeArchitecturePreview();
  }
});
$('#architecture-zoom-in').addEventListener('click', () => zoomArchitecture(architectureZoom + 0.25));
$('#architecture-zoom-out').addEventListener('click', () => zoomArchitecture(architectureZoom - 0.25));
$('#architecture-fit').addEventListener('click', () => zoomArchitecture(1));
$('#architecture-image').addEventListener('load', () => {
  $('#architecture-loading').hidden = true;
  $('#architecture-image').hidden = false;
});
$('#architecture-image').addEventListener('error', () => {
  $('#architecture-loading').hidden = true;
  $('#architecture-image').hidden = true;
  $('#architecture-error').hidden = false;
});
$('#setup-variant').addEventListener('change', () => {
  const setup = selectedSetup();
  const prior = state.config.setups.find((item) => item.id === previousSetup);
  for (const feature of prior?.features || []) {
    if (!setup.features.includes(feature) && (state.newDeployment || !state.status?.deployment.features.includes(feature))) {
      $(`#components input[value="${feature}"]`).checked = false;
    }
  }
  previousSetup = setup.id;
  updateControls();
  loadVersions();
});
$('#version').addEventListener('change', updateControls);
$('#workdir-base').addEventListener('input', updateControls);
$('#refresh-versions').addEventListener('click', () => loadVersions(true));
$('#notice-close').addEventListener('click', () => {
  const job = state.status?.job;
  state.dismissedNoticeJob = job && { id: job.id, status: job.status };
  message('');
});
$('#refresh-status').addEventListener('click', refreshStatus);
$('#refresh-images').addEventListener('click', refreshImages);
$('#container-search').addEventListener('input', renderContainers);
$('#deploy-form').addEventListener('input', () => { $('#deploy-error').hidden = true; });
$('#deploy-form').addEventListener('submit', (event) => {
  event.preventDefault();
  if ($('#deploy-button').disabled) return;
  const data = { version: $('#version').value, setup: selectedSetup().id, features: selectedFeatures(), workdir: $('#workdir-base').value, currentWorkdir: activeWorkdir(), create: state.newDeployment };
  return state.newDeployment || !state.status.deployment.exists ? reviewDeployment(data) : submit('/api/deploy', data);
});
$('#cancel-deployment').addEventListener('click', () => $('#deployment-dialog').close());
$('#deployment-dialog').addEventListener('close', () => { pendingDeployment = null; updateControls(); });
$('#deployment-review-form').addEventListener('submit', (event) => {
  event.preventDefault();
  if (!pendingDeployment || !state.connected || busy()) return;
  const data = pendingDeployment;
  pendingDeployment = null;
  $('#deployment-dialog').close();
  if (data.currentWorkdir !== activeWorkdir()) {
    message('The selected deployment changed. Review the new deployment again.', true);
    return;
  }
  return submit('/api/deploy', data);
});
for (const button of document.querySelectorAll('[data-action]')) {
  button.addEventListener('click', () => {
    const action = button.dataset.action;
    if (action === 'delete' || action === 'delete-images') confirmDeletion(action, true);
    else return submit('/api/action', { action, workdir: activeWorkdir() });
  });
}
$('#cancel-cleanup').addEventListener('click', () => $('#cleanup-dialog').close());
$('#cleanup-dialog').addEventListener('close', () => { pendingExitMode = null; pendingImmediateCleanup = false; pendingCleanupWorkdir = null; updateControls(); });
$('#cleanup-form').addEventListener('submit', (event) => {
  event.preventDefault();
  if ($('#confirmation').value !== 'DELETE' || !pendingExitMode) return;
  const mode = pendingExitMode;
  const immediate = pendingImmediateCleanup;
  const workdir = pendingCleanupWorkdir;
  $('#cleanup-dialog').close();
  if (immediate) return submit('/api/action', { action: mode, confirmation: 'DELETE', workdir });
  return saveExitMode(mode, 'DELETE', workdir);
});

async function initialize() {
  initializeNavigation();
  try {
    state.config = await api('/api/config');
    $('#workdir-base').value = state.config.workdirBase || state.config.workdir;
    updateExitPreference();
    renderSetups();
    renderComponents();
    await refreshStatus();
    loadVersions();
    setInterval(() => {
      refreshStatus();
      if (window.location.pathname === '/images') refreshImages();
    }, 3000);
  } catch (error) {
    message(`Unable to initialize the dashboard: ${error.message}. Reload the page to retry.`, true);
  }
}
initialize();
