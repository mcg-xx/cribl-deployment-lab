"""Small, synthetic exercises built on the existing local lab architectures."""

import json


SCENARIOS = {
    "security-onboarding": {
        "preset": "minimal", "title": "Security log onboarding",
        "description": "Parse synthetic authentication and firewall Syslog, and flag incomplete records.",
        "steps": ["Open scenario_security_onboarding and preview scenario_security_onboarding.log.",
                  "The TCP Syslog Source scenario_syslog listens on container port 9514. Send sample-syslog.txt to the assigned host intake port, then inspect Live capture.",
                  "Compare username, src_ip, action, timestamp and needs_review on complete and incomplete events."],
        "success": "Complete events have consistent fields; incomplete events carry the needs_review tag.",
    },
    "sensitive-data": {
        "preset": "minimal", "title": "Sensitive-data removal",
        "description": "Remove fake credentials and mask email addresses in structured fields and _raw.",
        "steps": ["Open scenario_sensitive_data and preview scenario_sensitive_data.log.",
                  "Inspect the Parser, Eval and Mask Functions, comparing input and output.",
                  "Search output fields and _raw for every original email, password and API token in the sample."],
        "success": "None of the original synthetic sensitive values remains in output Preview.",
    },
    "noise-reduction": {
        "preset": "minimal", "title": "Noise reduction without losing security events",
        "description": "Drop only health checks while retaining successful requests, failed logins and server errors.",
        "steps": ["Open scenario_noise_reduction and preview scenario_noise_reduction.log.",
                  "Compare the fixed input event_id values with output; the health_check event alone should disappear.",
                  "Check that failed logins carry authentication_failure and every server error remains."],
        "success": "Only the health check is dropped; failed logins and server errors are preserved.",
    },
    "processing-comparison": {
        "preset": "multi-instance", "title": "Compare two processing approaches",
        "description": "Run the same fixed sample through independent keep-all and reduce-and-mask pipelines.",
        "steps": ["Open both independent Stream UIs and select scenario_processing_comparison.",
                  "Use scenario_processing_comparison.log in both Preview panes; both contain the same events.",
                  "Approach A keeps all events and identifiers; approach B drops health checks and masks email addresses. Edit either pipeline independently."],
        "success": "Both approaches process identical inputs and expose exactly which events and fields differ.",
    },
    "configuration-rollout": {
        "preset": "scaled", "title": "Deploy consistent configuration",
        "description": "Deploy a pipeline revision from one Leader to four Workers.",
        "steps": ["In Worker Group default, inspect scenario_configuration_rollout and its routed Datagen Source.",
                  "Capture v1 events on all four Workers. Change pipeline_revision to v2, then Commit and Deploy through the Leader.",
                  "Capture v2 on every Worker, restart one Worker using its dashboard control, then capture v2 there again."],
        "success": "All four Workers show the deployed revision, including after a Worker restart.",
    },
    "worker-recovery": {
        "preset": "cluster", "title": "Worker interruption and recovery", "features": ["datagen"],
        "description": "Observe independent Worker processing while another Worker stops and reconnects.",
        "steps": ["Sample data is enabled. Confirm lab_datagen activity on Worker 1 and Worker 2 using Live capture before Destination.",
                  "Stop only Worker 2 with its dashboard control; inspect Worker 1's own UI and Live capture.",
                  "Start Worker 2 and verify reconnection and resumed processing."],
        "success": "Worker 1 keeps generating its own events; Worker 2 reconnects. This does not demonstrate automatic traffic redistribution.",
    },
    "leader-outage": {
        "preset": "cluster", "title": "Processing during a Leader outage", "features": ["datagen"],
        "description": "Observe autonomous Worker processing while the single Leader is stopped.",
        "steps": ["Sample data is enabled. Capture lab_datagen before Destination through each Worker's own UI.",
                  "Stop only the Leader using its dashboard control. Continue capturing through both Worker UI ports.",
                  "Start the Leader again and verify healthy management connectivity."],
        "success": "Existing Datagen processing continues on both Workers and management returns; there is no standby Leader.",
    },
    "edge-to-stream": {
        "preset": "hybrid", "title": "Edge-to-Stream collection",
        "description": "Forward origin-tagged synthetic data from both managed Edge nodes to Stream over TCP JSON.",
        "steps": ["In Fleet default_fleet, inspect scenario_edge_to_stream Datagen, origin pipeline and TCP JSON Destination.",
                  "The Destination connects to worker1:10080 inside Docker; Worker Group default has the matching scenario_edge_tcp Source.",
                  "Capture Stream output and confirm origin values edge1 and edge2 before events reach DevNull."],
        "success": "Stream captures tagged events from both Edge nodes using the existing Docker network.",
    },
}


def preset_for(setup):
    return SCENARIOS.get(setup, {}).get("preset", setup)


_SECURITY = [
    "<134>1 2026-11-01T12:00:00Z labhost auth - - - kind=authentication username=alice src_ip=192.0.2.10 action=failed timestamp=2026-11-01T12:00:00Z",
    "<134>1 2026-11-01T12:00:01Z labhost firewall - - - kind=firewall username=bob src_ip=198.51.100.20 action=deny timestamp=2026-11-01T12:00:01Z",
    "<134>1 2026-11-01T12:00:02Z labhost auth - - - kind=authentication username=carol action=failed timestamp=2026-11-01T12:00:02Z",
]
_SENSITIVE = [
    {"event_id": "s1", "username": "alice", "email": "alice@example.invalid", "password": "FakePasswordA1!", "api_token": "fake_api_token_alpha", "action": "login"},
    {"event_id": "s2", "username": "bob", "email": "bob@example.invalid", "password": "FakePasswordB2!", "api_token": "fake_api_token_beta", "action": "request"},
]
_NOISE = [
    {"event_id": "n1", "kind": "health_check", "path": "/health", "status": 200, "email": "health@example.invalid"},
    {"event_id": "n2", "kind": "request", "path": "/api/orders", "status": 200, "email": "alice@example.invalid"},
    {"event_id": "n3", "kind": "authentication", "action": "failed", "status": 401, "username": "alice", "email": "alice@example.invalid"},
    {"event_id": "n4", "kind": "server_error", "path": "/api/orders", "status": 500, "email": "bob@example.invalid"},
    {"event_id": "n5", "kind": "authentication", "action": "failed", "status": 403, "username": "bob", "email": "bob@example.invalid"},
]
SAMPLE_EVENTS = {
    "security-onboarding": [{"_raw": line} for line in _SECURITY],
    "sensitive-data": [{"_raw": json.dumps(event)} for event in _SENSITIVE],
    "noise-reduction": [{"_raw": json.dumps(event)} for event in _NOISE],
    "processing-comparison": [{"_raw": json.dumps(event)} for event in _NOISE],
    "configuration-rollout": [{"_raw": '{"event_id":"r1","message":"Synthetic revision check"}'}],
    "edge-to-stream": [{"_raw": '{"event_id":"e1","message":"Synthetic Edge collection"}'}],
}


def config_for(scenario, variant=0, revision="v1", *, edge=False):
    """Return fresh API payloads; routes must be prepended to the existing default table."""
    if scenario not in SCENARIOS:
        raise ValueError("Choose a supported lab scenario.")
    if variant not in (0, 1) or type(variant) is not int:
        raise ValueError("Choose comparison variant 0 or 1.")
    if revision not in ("v1", "v2"):
        raise ValueError("Choose pipeline revision v1 or v2.")
    if edge and scenario != "edge-to-stream":
        raise ValueError("Only Edge-to-Stream has Fleet configuration.")
    result = {name: [] for name in ("pipelines", "routes", "inputs", "outputs", "samples")}
    if scenario in {"worker-recovery", "leader-outage"}:
        return result
    name = "scenario_" + scenario.replace("-", "_")
    parse_json = {"id": "serde", "filter": "true", "conf": {"mode": "extract", "type": "json", "srcField": "_raw", "overwrite": True}}
    email_mask = {"id": "mask", "filter": "true", "conf": {
        "fields": ["email", "_raw"], "rules": [{"matchRegex": r"/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g", "replaceExpr": "'[masked-email]'"}]}}
    auth_tag = {"id": "eval", "filter": "kind === 'authentication' && action === 'failed'", "conf": {"add": [{"name": "tags", "value": "['authentication_failure']"}]}}
    drop_health = {"id": "drop", "filter": "kind === 'health_check'", "conf": {}}
    functions = [parse_json]
    output = "devnull"
    input_id = name
    if scenario == "security-onboarding":
        functions = [
            {"id": "serde", "filter": "true", "conf": {"mode": "extract", "type": "kvp", "srcField": "_raw", "overwrite": True}},
            {"id": "eval", "filter": "!username || !src_ip || !action || !timestamp", "conf": {"add": [{"name": "tags", "value": "['needs_review']"}]}},
            {"id": "eval", "filter": "true", "conf": {"add": [{"name": field, "value": f"{field} || null"} for field in ("username", "src_ip", "action", "timestamp")]}},
        ]
        result["inputs"].append({"id": "scenario_syslog", "type": "syslog", "host": "0.0.0.0", "tcpPort": 9514, "disabled": False, "sendToRoutes": True})
    elif scenario == "sensitive-data":
        # shortcut: targets the supplied top-level credential fields; extend for other schemas.
        functions += [
            {"id": "eval", "filter": "true", "conf": {"remove": ["password", "api_token"]}},
            {"id": "serde", "filter": "true", "conf": {"mode": "reserialize", "type": "json", "srcField": "_raw", "remove": ["password", "api_token"]}},
            email_mask,
        ]
    elif scenario == "noise-reduction":
        functions += [drop_health, auth_tag]
    elif scenario == "processing-comparison":
        if variant:
            functions += [drop_health, email_mask]
        functions += [auth_tag, {"id": "eval", "filter": "true", "conf": {"add": [{"name": "approach", "value": json.dumps("B" if variant else "A")} ]}}]
    elif scenario == "configuration-rollout":
        functions += [{"id": "eval", "filter": "true", "conf": {"add": [{"name": "pipeline_revision", "value": json.dumps(revision)}]}}]
    elif edge:
        functions += [{"id": "eval", "filter": "true", "conf": {"add": [{"name": "origin", "value": "C.os.hostname()"}]}}]
        output = "scenario_stream"
        result["outputs"].append({"id": output, "type": "tcpjson", "host": "worker1", "port": 10080, "loadBalanced": False, "compression": "none", "sendHeader": False, "tls": {"disabled": True}})
    else:
        functions = [{"id": "eval", "filter": "true", "conf": {"add": [{"name": "collection_stage", "value": "'stream'"}]}}]
        input_id = "scenario_edge_tcp"
        result["inputs"].append({"id": input_id, "type": "tcpjson", "host": "0.0.0.0", "port": 10080, "disabled": False, "sendToRoutes": True})
    if scenario != "edge-to-stream" or edge:
        result["samples"].append({"id": name, "sampleName": name + ".log", "isTemplate": True,
                                  "description": "Fixed synthetic events for " + SCENARIOS[scenario]["title"],
                                  "context": {"events": [dict(event) for event in SAMPLE_EVENTS[scenario]]}})
        result["inputs"].append({"id": input_id, "type": "datagen", "disabled": False, "sendToRoutes": True,
                                 "samples": [{"sample": name, "eventsPerSec": 2}]})
    result["pipelines"].append({"id": name, "conf": {"description": SCENARIOS[scenario]["description"], "functions": functions}})
    source_filter = f"__inputId === 'datagen:{input_id}'"
    if scenario == "security-onboarding":
        source_filter += " || __inputId.startsWith('syslog:scenario_syslog:')"
    elif scenario == "edge-to-stream" and not edge:
        source_filter = "__inputId === 'tcpjson:scenario_edge_tcp'"
    result["routes"].append({"id": name, "name": name, "filter": source_filter, "pipeline": name,
                             "output": output, "final": True, "disabled": False})
    return result
