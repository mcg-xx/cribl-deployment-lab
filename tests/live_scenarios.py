#!/usr/bin/env python3
"""Opt-in Docker exercises: python3 tests/live_scenarios.py [scenario IDs]."""
import concurrent.futures
import datetime
import json
from pathlib import Path
import socket
import shutil
import sys
import tempfile
import time
import urllib.request
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
from deployments import Catalog
from runtime import Deployment, HTTP, api, authenticate
from scenarios import SCENARIOS, SAMPLE_EVENTS, config_for

VERSION = '4.19.2'


def capture(deployment, node, expression='true', *, send=None, maximum=12):
    port = deployment.ports()[node]
    token = authenticate(port, deployment.password)
    request = urllib.request.Request(
        f'http://127.0.0.1:{port}/api/v1/system/capture',
        data=json.dumps({'filter': expression, 'maxEvents': maximum, 'duration': 12, 'level': 3}).encode(),
        headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token})
    def read():
        with HTTP.open(request, timeout=25) as response:
            return [json.loads(line) for line in response if line.strip()]
    for attempt in range(5):
        try:
            if send:
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    pending = pool.submit(read)
                    time.sleep(1)
                    send()
                    events = pending.result()
            else:
                events = read()
            break
        except urllib.error.HTTPError as error:
            if error.code != 503 or attempt == 4:
                detail = error.read(2000).decode(errors='replace')
                raise RuntimeError(f'{node} capture HTTP {error.code}: {detail}') from None
            time.sleep(2)
    assert events, f'{node}: no captured events for {expression}'
    return events


def preview(deployment, port, scenario):
    token = authenticate(port, deployment.password)
    pipeline = config_for(scenario)['pipelines'][0]['id']
    result = api(port, 'preview', method='POST', token=token, timeout=30,
                 data={'mode': 'pipe', 'pipelineId': pipeline, 'sampleId': '',
                       'events': SAMPLE_EVENTS[scenario]})
    assert not result.get('error'), result
    return result['items']


def verify(deployment, scenario):
    ports = deployment.ports()
    source = "scenario_" + scenario.replace("-", "_")
    if scenario in {'security-onboarding', 'sensitive-data', 'noise-reduction', 'processing-comparison'}:
        events = preview(deployment, ports['stream'], scenario)
        kept = [event for event in events if not event.get('__dropped')]
        if scenario == 'security-onboarding':
            assert len(kept) == 3 and kept[0]['src_ip'] == '192.0.2.10', kept
            assert 'needs_review' in kept[2]['tags'] and kept[2]['src_ip'] is None, kept
            def send():
                with socket.create_connection(('127.0.0.1', 9514 + deployment.offset), timeout=5) as stream:
                    stream.sendall((deployment.workdir / 'sample-syslog.txt').read_bytes())
            captured = capture(deployment, 'stream', "__inputId.startsWith('syslog:scenario_syslog')", send=send, maximum=3)
            assert len(captured) == 3 and any('needs_review' in event.get('tags', []) for event in captured), captured
            return {'previewEvents': len(kept), 'tcpSyslogEvents': len(captured), 'incompleteTagged': True}
        if scenario == 'sensitive-data':
            encoded = json.dumps(kept)
            for original in SAMPLE_EVENTS[scenario]:
                for key in ('email', 'password', 'api_token'):
                    assert json.loads(original['_raw'])[key] not in encoded, encoded
            assert len(kept) == 2 and all('password' not in event and 'api_token' not in event for event in kept), kept
            captured = capture(deployment, 'stream', f"__inputId==='datagen:{source}'", maximum=4)
            for event in captured:
                assert '[masked-email]' in event['_raw'] and 'FakePassword' not in json.dumps(event) and 'fake_api_token' not in json.dumps(event), event
            return {'previewEvents': len(kept), 'capturedEvents': len(captured), 'originalSensitiveValuesRemaining': 0}
        expected = {'n2', 'n3', 'n4', 'n5'}
        if scenario == 'noise-reduction':
            assert {event['event_id'] for event in kept} == expected, kept
            assert all('authentication_failure' in event['tags'] for event in kept if event['event_id'] in {'n3', 'n5'}), kept
            captured = capture(deployment, 'stream', f"__inputId==='datagen:{source}'", maximum=12)
            assert {event['event_id'] for event in captured} == expected, captured
            return {'preservedEventIds': sorted(expected), 'droppedEventIds': ['n1'], 'liveCaptureVerified': True}
        other = preview(deployment, ports['stream2'], scenario)
        other = [event for event in other if not event.get('__dropped')]
        assert {event['event_id'] for event in kept} == expected | {'n1'}, kept
        assert {event['event_id'] for event in other} == expected, other
        assert any(event.get('email') == 'alice@example.invalid' for event in kept), kept
        assert all(event.get('email') == '[masked-email]' for event in other), other
        first_token = authenticate(ports['stream'], deployment.password)
        first_before = api(ports['stream'], f'pipelines/{source}', token=first_token)
        second_token = authenticate(ports['stream2'], deployment.password)
        second = api(ports['stream2'], f'pipelines/{source}', token=second_token)['items'][0]
        second['conf']['description'] = 'Independence checked live'
        api(ports['stream2'], f'pipelines/{source}', method='PATCH', data=second, token=second_token)
        assert api(ports['stream'], f'pipelines/{source}', token=first_token) == first_before
        return {'approachAEvents': len(kept), 'approachBEvents': len(other), 'sameInput': True, 'independentEdit': True}
    if scenario == 'configuration-rollout':
        def revisions(revision, nodes):
            with concurrent.futures.ThreadPoolExecutor() as pool:
                captures = list(pool.map(lambda node: capture(deployment, node, f"pipeline_revision==='{revision}'", maximum=4), nodes))
            assert all(len(events) == 4 and all(event['pipeline_revision'] == revision for event in events) for events in captures)
        nodes = [f'worker{i}' for i in range(1, 5)]
        revisions('v1', nodes)
        token = authenticate(ports['leader'], deployment.password)
        pipeline = config_for(scenario, revision='v2')['pipelines'][0]
        api(ports['leader'], f'm/default/pipelines/{source}', method='PATCH', data=pipeline, token=token)
        commit = api(ports['leader'], 'version/commit', method='POST', data={'message': 'Validate revision v2'}, token=token)['items'][0]['commit']
        api(ports['leader'], 'master/groups/default/deploy', method='PATCH', data={'version': commit}, token=token)
        api(ports['leader'], 'version/commit', method='POST', data={'message': 'Sync v2 deployment', 'files': ['local/cribl/groups.yml']}, token=token)
        deployment.ready(revision=commit)
        revisions('v2', nodes)
        deployment.compose('restart', 'worker4')
        deployment.ready(revision=commit)
        revisions('v2', ['worker4'])
        return {'v1Workers': nodes, 'v2Workers': nodes, 'v2AfterRestart': 'worker4'}
    if scenario in {'worker-recovery', 'leader-outage'}:
        deployment.add_datagen(VERSION)
        expression = "__inputId==='datagen:lab_datagen'"
        for node in ('worker1', 'worker2'):
            capture(deployment, node, expression, maximum=3)
        stopped = 'worker2' if scenario == 'worker-recovery' else 'leader'
        deployment.compose('stop', stopped)
        continuing = ['worker1'] if scenario == 'worker-recovery' else ['worker1', 'worker2']
        for node in continuing:
            capture(deployment, node, expression, maximum=3)
        deployment.compose('start', stopped)
        deployment.ready()
        capture(deployment, 'worker2', expression, maximum=3)
        return {'stoppedService': stopped, 'processingDuringOutage': continuing, 'reconnected': True, 'processingAfterRecovery': True}
    deployment.add_edge(VERSION)
    events = capture(deployment, 'worker1', "collection_stage==='stream'", maximum=20)
    origins = {event.get('origin') for event in events}
    assert origins == {'edge1', 'edge2'}, events
    assert all(event['__outputId'] == 'devnull:devnull' for event in events), events
    return {'capturedOrigins': sorted(origins), 'destination': 'devnull', 'transport': 'worker1:10080 on Docker network'}


def main():
    selected = sys.argv[1:] or list(SCENARIOS)
    if any(name not in SCENARIOS for name in selected):
        raise SystemExit('Unknown scenario ID')
    results = []
    destination = ROOT / 'docs/assets/scenario-validation.json'
    destination.parent.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='cribl-live-scenarios-'))
    catalog = Catalog()
    for scenario in selected:
        deployment = Deployment(base / scenario, catalog)
        started = time.monotonic()
        result = {'scenario': scenario, 'version': VERSION,
                  'testedAt': datetime.datetime.now(datetime.timezone.utc).isoformat()}
        try:
            deployment.create(VERSION, scenario)
            result['evidence'] = verify(deployment, scenario)
            result['status'] = 'passed'
        except Exception as error:
            result.update(status='failed', error=str(error))
        finally:
            try:
                deployment.cleanup()
            except Exception as error:
                result.update(status='failed', cleanupError=str(error), retainedDirectory=str(base))
        result['seconds'] = round(time.monotonic() - started, 1)
        results.append(result)
        destination.write_text(json.dumps(results, indent=2) + '\n')
        print(json.dumps(result), flush=True)
    if not any('cleanupError' in result for result in results):
        shutil.rmtree(base)
    return int(any(result['status'] != 'passed' for result in results))


if __name__ == '__main__':
    raise SystemExit(main())
