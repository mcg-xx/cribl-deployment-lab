# Scenario deployment guide and validation report

The dashboard now offers eight named exercises alongside the six architecture presets. Each exercise creates a separate lab and prepares its synthetic samples, Sources, routes and pipelines. Existing deployments keep their configuration. The two outage exercises enable the existing **Sample data** option automatically.

## Start an exercise

Run `python3 ui/server.py`, select a scenario in **Deployment preset**, choose a version and a fresh deployment directory, review the assigned ports, and create it. The selected scenario's instructions and success criteria appear in the dashboard. Log in as `admin` using **Copy admin password**. Complete any registration or licensing required by your Cribl release.

The CLI uses the same deployment types:

```bash
WORKDIR=/absolute/fresh/security-lab bash script.sh stack 4.19.2 security-onboarding
```

Replace the directory and final scenario ID for each lab. CLI `WORKDIR` is the exact directory; the dashboard adds its version suffix. Always use the dashboard's assigned UI/intake ports. Each lab has its own Docker network, volumes and credentials, plus a `SCENARIO.json` instruction receipt.

Use synthetic data only. Finished events go to DevNull and are discarded. Inspect output with pipeline **Preview** or **Live capture** before it reaches DevNull. Custom Datagen Sources have **Send to Routes** enabled; leave the project-managed `lab_datagen` unchanged. For output Live capture, select **Before Destination** (level 3). The direct `lab_datagen` connection bypasses Routes, so a route-stage capture can be empty. Allow reloads to finish after restarting a node.

## Exercises

| Deployment type | Prepared resources and what to do | Verified outcome |
| --- | --- | --- |
| **Security log onboarding** — `security-onboarding` (`minimal`) | Pipeline and Datagen Source `scenario_security_onboarding`; sample `scenario_security_onboarding.log`; TCP Syslog Source `scenario_syslog` on container port 9514. Preview the fixed authentication/firewall records, then send the generated `sample-syslog.txt` from the host using the command below. Compare Preview with Live capture. | Consistent `username`, `src_ip`, `action`, `timestamp` fields; the incomplete record has `tags: ["needs_review"]`. |
| **Sensitive-data removal** — `sensitive-data` (`minimal`) | Pipeline and Datagen Source `scenario_sensitive_data`; sample `scenario_sensitive_data.log`. Compare input/output through Parser, Eval and Mask. Search every output field and `_raw` for the original fake email addresses, passwords and API tokens. | None of the original sensitive values remains. Credentials are removed and email identifiers are masked. |
| **Noise reduction without losing security events** — `noise-reduction` (`minimal`) | Pipeline and Datagen Source `scenario_noise_reduction`; sample `scenario_noise_reduction.log`. Compare fixed `event_id` values before/after processing. Inspect the failed-login tags. | Only health check `n1` disappears; `n2`–`n5` remain. Failed logins have `authentication_failure`; the server error survives. |
| **Compare two processing approaches** — `processing-comparison` (`multi-instance`) | Both independent UIs have pipeline/Datagen Source `scenario_processing_comparison` and identical sample `scenario_processing_comparison.log`. Preview the sample in both. Approach A keeps all events and identifiers; B drops health checks and masks email addresses. Edit either pipeline independently. | A produces five sample events, B four. The `approach` field identifies A/B; compare preserved fields and verify edits leave the other instance unchanged. |
| **Deploy consistent configuration** — `configuration-rollout` (`scaled`) | Worker Group `default` has pipeline/Datagen Source `scenario_configuration_rollout` and sample `scenario_configuration_rollout.log`. Capture `pipeline_revision: "v1"` on all four Workers. Change the Eval value to `"v2"`, **Commit and Deploy** through the Leader, then restart one Worker with its dashboard control. | All four Workers show `v2`, including the restarted Worker. |
| **Worker interruption and recovery** — `worker-recovery` (`cluster`) | `lab_datagen` is already enabled on both Workers and sends directly to DevNull. Confirm activity through each Worker's own UI. Stop **Worker 2 only**, capture Worker 1 activity, then start Worker 2 and inspect reconnection. | Worker 1 keeps generating its own events; Worker 2 reconnects and resumes processing. This demonstrates Worker independence; there is no automatic traffic redistribution. |
| **Processing during a Leader outage** — `leader-outage` (`cluster`) | `lab_datagen` is already enabled. Open both Workers' own UI ports before stopping **the Leader only**. Capture Worker events during the outage, restart the Leader, then inspect management connectivity. | Existing processing continues on both Workers and management returns afterward. This lab has one Leader and no standby Leader. |
| **Edge-to-Stream collection** — `edge-to-stream` (`hybrid`) | Fleet `default_fleet` has Datagen Source/pipeline `scenario_edge_to_stream`, sample `scenario_edge_to_stream.log`, and TCP JSON Destination `scenario_stream` pointing to `worker1:10080`. Stream Worker Group `default` has Source `scenario_edge_tcp` and pipeline `scenario_edge_to_stream`. Capture Stream output. | Events contain origins `edge1` and `edge2`, plus `collection_stage: "stream"`, before DevNull. Collection stays inside the Docker network. |

## Send the security sample from the host

Replace `/absolute/security-lab` with the exact created deployment directory. This reads its actual assigned intake port from the generated Compose file:

```bash
python3 - /absolute/security-lab <<'PY'
import json
from pathlib import Path
import socket
import sys

lab = Path(sys.argv[1])
config = json.loads((lab / "stack-compose.yml").read_text())
ports = config["services"]["stream"]["ports"]
port = next(int(item["published"]) for item in ports if item["target"] == 9514)
with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
    connection.sendall((lab / "sample-syslog.txt").read_bytes())
print(f"Sent synthetic Syslog to 127.0.0.1:{port}")
PY
```

Open Live capture for the Syslog Source before sending. The Datagen Source also emits the fixed sample, so filter on `scenario_syslog` when checking host intake specifically.

## Architecture images

Eight 1536 × 1024 PNGs use the same pastel style as the original preset images. All fourteen preset and scenario diagrams use the same two-rack server symbol for deployed containers. Dashed lavender links show management; solid teal arrows show event data. Small text-only processing boxes represent functions within a container. Outage images show the exercise state.

| Scenario | PNG |
| --- | --- |
| Security log onboarding | [security-onboarding.png](../output/imagegen/architectures/security-onboarding.png) |
| Sensitive-data removal | [sensitive-data.png](../output/imagegen/architectures/sensitive-data.png) |
| Noise reduction | [noise-reduction.png](../output/imagegen/architectures/noise-reduction.png) |
| Compare two processing approaches | [processing-comparison.png](../output/imagegen/architectures/processing-comparison.png) |
| Deploy consistent configuration | [configuration-rollout.png](../output/imagegen/architectures/configuration-rollout.png) |
| Worker interruption and recovery | [worker-recovery.png](../output/imagegen/architectures/worker-recovery.png) |
| Processing during a Leader outage | [leader-outage.png](../output/imagegen/architectures/leader-outage.png) |
| Edge-to-Stream collection | [edge-to-stream.png](../output/imagegen/architectures/edge-to-stream.png) |

[Download all eight images](../output/imagegen/architectures/cribl-scenario-architectures.zip) · [Generation prompts](../output/imagegen/architectures/scenario-prompts.json). Created with the built-in imagegen tool.

## Validation results

**All eight scenarios passed live on 2026-11-01 using Cribl 4.19.2 and Docker Desktop on Linux.** The verified outcomes above came from real API Preview, Before Destination Live capture, host TCP intake, committed configuration deployment, and actual container interruption/restart. In particular, all four Workers produced both revisions, both Workers processed during the Leader outage, and both Edge origins arrived at Stream. Every temporary test lab was removed afterward.

The final regression checks passed **197 Python tests**, **96 JavaScript tests**, and the Bash launcher checks. The live tests exposed and fixed pipeline API startup timing, premature Fleet readiness, and repeat Sample data setup producing an empty commit.

See [the machine-readable results](../output/scenario-validation.json). To repeat all eight exercises (creates and removes temporary labs), run:

```bash
python3 tests/live_scenarios.py
```

Append one or more scenario IDs to run a subset. The runner honors the normal deployment/port catalog and leaves deployment files in place if Docker cleanup fails.

Other Cribl versions and rendered browser inspection were not checked. The redaction exercise targets the supplied top-level `password`/`api_token` fields and email identifiers; adjust it for other schemas.

These are local processing and operations exercises. DevNull provides no retained evidence, and the labs do not implement SIEM detections. Stop keeps lab data; dashboard delete removes that selected lab's containers, volumes, network and directory.

Cribl references: [Datagen Source](https://docs.cribl.io/stream/sources-datagens/), [Mask Function](https://docs.cribl.io/stream/mask-function/), [Worker autonomy](https://docs.cribl.io/stream/deploy-distributed/), [Edge TCP JSON Destination](https://docs.cribl.io/edge/destinations-tcp-json/).
