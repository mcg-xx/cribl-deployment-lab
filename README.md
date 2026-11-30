<p align="center">
  <img src="ui/icons/cribl-deployment-lab.png" alt="Cribl deployment lab" width="500">
</p>

# Cribl deployment lab

A local web dashboard for deploying, comparing, monitoring, and removing self-hosted Cribl Stream and Edge labs with Docker Compose. The dashboard and deployment tools use Python's standard library; no Python packages or Node installation are needed to run them.

## Start

Install Python 3.10+, Bash, Docker Engine or Docker Desktop, and Docker Compose V2 or newer. Docker must be running and accessible to your user. Internet access is needed for the Docker Hub release catalog and image downloads.

```bash
python3 ui/server.py
```

Open **http://127.0.0.1:8765**. Use `python3 ui/server.py --port 8766` if the port is occupied. On Windows, run the project inside WSL 2 with Docker Desktop's WSL integration enabled. Linux containers observe the Linux/WSL environment; collecting native Windows events requires a Windows Edge installation.

Allow enough memory and CPU for the chosen number of Cribl containers. Minimal is the smallest starting point; distributed and combined Stream/Edge labs need substantially more resources. Consult [Cribl's deployment requirements](https://docs.cribl.io/stream/deploy-single-instance/) for your selected version and workload. A container reporting healthy is a readiness check, not a performance or capacity guarantee.

## Deployment options

| Preset | ID | Deployment |
| --- | --- | --- |
| Minimal lab | `minimal` | One standalone Stream instance |
| Distributed lab | `cluster` | One Leader and two Stream Workers in the default Worker Group |
| Scaled lab | `scaled` | One Leader and four Stream Workers in the default Worker Group |
| Standalone Edge lab | `edge` | One standalone Edge instance |
| Stream + Edge lab | `hybrid` | One Leader, two Stream Workers, and two managed Edge Nodes |
| Multi-instance lab | `multi-instance` | Two independent Stream instances |

The `hybrid` ID here means a local Stream + Edge lab. It does not provision a Cribl.Cloud Leader or a cloud hybrid deployment. The independent Stream instances do not replicate data or perform cross-cluster search.

Eight additional scenario deployment types prepare the exercises automatically: security onboarding, sensitive-data removal, noise reduction, processing comparison, configuration rollout, Worker recovery, Leader outage, and Edge-to-Stream collection. Choose their names in the preset picker. See the [scenario guide and validation report](docs/scenarios.md) for IDs, prepared resources, commands, and success checks.

Choose **Cribl Edge** to add managed Edge Nodes to a distributed or scaled lab. Edge is included in the standalone Edge and Stream + Edge presets. **Sample data** configures native Datagen with a DevNull destination so you can practice pipelines and see activity without external data or storage. DevNull discards events; change the destination in Cribl to retain data.

The version picker discovers stable numbered `cribl/cribl` tags from Docker Hub and supports the 4.x–9.x version format. It does not deploy a floating `latest` tag. A published tag does not guarantee that every old release supports your machine or all recent Cribl behavior. Registry failures are shown explicitly; cached results are labeled stale.

## Use the dashboard

1. Choose a preset, optional components, a version, and an absolute deployment base directory. The default base is `~/cribl-lab`.
2. Review the exact versioned directory and port assignments, then create the lab. For example, version `4.19.2` uses `~/cribl-lab_4192`. Review does not create containers or reserve a lab; creation rechecks the reviewed ports.
3. Follow **Activity** for downloads, startup, and errors. Open **Cribl** from the monitor when a UI is reachable. Log in as **admin** and use **Copy admin password** for this lab's generated password. Complete any first-use registration/license steps required by the product.
4. Monitor container state, Docker health, image version, and published ports. Use the per-container buttons or the whole-deployment controls to start, stop, or restart services.
5. Choose **New deployment** to create another version or architecture without replacing the selected lab. Use the deployment selector to switch between saved labs, including stopped ones. Add-ons keep the existing version, preset, and directory.
6. Use **Port assignments** to browse saved mappings and **Docker images** for locally downloaded Cribl images. Both preserve the existing multiple-deployment workflow.

Use **Preview** beside **Deployment preset** to view that type's architecture example above Monitor. The panels share the same size; zoom in or out, use **Fit**, or close the preview to bring Monitor back up. An open preview follows preset and saved-deployment changes. These images illustrate the preset; optional components may differ.

Creation waits for every node to become healthy and for managed Workers/Edge Nodes to enroll with their Leader. Sample-data deployment also waits for Stream Workers to apply the committed configuration. The Edge-to-Stream scenario also waits for both Edge Nodes to report the deployed Fleet revision.

The dashboard refreshes runtime state every three seconds. **UP**, **STARTING**, **STOPPED**, **DEGRADED**, and **UNKNOWN** summarize observed containers. UP does not detect a deleted/missing service container or certify that Workers have joined the Leader. Cribl's own Workers/Fleets and Monitoring views provide product-level topology, throughput, sources, destinations, and pipeline health.

Before adding Sample data, commit and deploy or revert pending changes in Cribl. The helper refuses to publish unrelated pending configuration. Fresh deployments commit their generated initial configuration automatically.

A command failing marks the deployment incomplete and preserves its files for inspection. Later add-on commands cannot mask an earlier failure. Inspect the activity log before deliberately cleaning up and rebuilding. Changing a deployment's version or preset in place is intentionally rejected; create another lab instead.

## Isolation, ports, and credentials

Each deployment has its own Docker network, persistent volumes, Compose project, credentials, and directory. The catalog at `~/.config/cribl-deployment-lab/deployments.sqlite3` stores paths and reservations, not passwords. The deployment directory contains `PRODUCT`, `VERSION`, `SETUP`, `.env`, and generated Compose/configuration files. Keep it on a local filesystem and keep deployment directories separate from one another.

Base host ports are below. An available offset is added for each lab, including optional component reservations. Always use the dashboard's actual assignments rather than assuming offset zero.

| Purpose | Base host port | Container port |
| --- | --- | --- |
| Stream or Leader UI/API | 9000 | 9000 |
| Second standalone Stream UI/API | 9001 | 9000 |
| Worker UI/API | 9010–9013 | 9000 |
| Edge UI/API | 9420–9421 | 9420 |
| Syslog TCP intake | 9514 | 9514 |
| HTTP Event Collector intake | 8088 | 8088 |

Ports depend on the selected topology. Intake port forwarding does **not** configure or enable a Source: configure Syslog/HEC in Cribl, including HEC credentials, before sending events. Distributed intake targets the first Worker; this lab does not install a load balancer. Leader communications use container-network port 4200.

Published ports and the dashboard bind to loopback. The lab uses local HTTP and token-authenticated Leader communication on its isolated Docker network; it does not provision production TLS. Do not expose the dashboard or lab ports publicly. Edge runs as a container lab without privileged host filesystem or Docker-socket access; full host collection requires a deliberately configured host deployment.

Generated passwords and Leader tokens stay in owner-readable files. Status responses exclude credentials; password retrieval requires the dashboard's same-origin request token and disables caching. If you change the admin password inside Cribl, the stored bootstrap password is no longer current. Secrets are also present in Docker configuration and are accessible to people with Docker administration privileges.

Stopped labs retain their reservations. Other programs can still occupy these ports; Docker will report a conflict on restart. Cleanup and container actions target one saved project and directory, never a global Docker prune.

## Stop and cleanup

**Stop** keeps containers, volumes, configuration, and images. **Start** resumes them. The dashboard's delete controls require typing `DELETE` and remove the selected deployment's containers, networks, volumes, and entire deployment directory. The image-removal option also removes unused images belonging to that deployment and preserves images used by other containers.

Cleanup identifies images by the immutable IDs used by the lab’s containers. If an older lab has only a saved tag and its containers are already gone, cleanup leaves the image installed.

The **Exit behavior** menu offers keep running (default), stop and keep data, delete and keep images, or delete including unused images. Choosing a destructive exit mode requires confirmation and arms cleanup for normal server termination. Closing the browser alone does not stop Python. Force-killing the server cannot run graceful cleanup. Exit behavior applies only to the selected deployment and resets when switching labs or restarting the dashboard.

## Command line

The dashboard calls the same launcher available directly:

```bash
bash script.sh stack 4.19.2 minimal
bash script.sh datagen 4.19.2
```

Use a separate base directory for another preset at the same version, or a different version for the default base. An explicit `WORKDIR` is an exact path:

```bash
WORKDIR="$HOME/cribl-distributed_4192" bash script.sh stack 4.19.2 cluster
WORKDIR="$HOME/cribl-distributed_4192" bash script.sh edge 4.19.2
WORKDIR="$HOME/cribl-distributed_4192" bash script.sh datagen 4.19.2
```

To open the dashboard with that lab selected:

```bash
WORKDIR="$HOME/cribl-distributed_4192" python3 ui/server.py
```

CLI cleanup is destructive and does not show the dashboard confirmation dialog:

```bash
WORKDIR="$HOME/cribl-distributed_4192" bash script.sh cleanup
# Add --images only when you also want to remove unused deployment images.
```


## Checks

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
node --test tests/test_*.js
bash tests/test_script.sh
```

Tests cover configuration generation, deployment/catalog isolation, port reservation, validation and failure paths, dashboard actions and request security, release discovery, and browser UI behavior. The current checks pass 199 Python tests and 100 JavaScript tests, including real Compose normalization of all six presets. Live checks used Cribl 4.19.2: standalone Stream and Edge through create → sample data → cleanup, a Leader with two Workers and two managed Edge Nodes, generated admin login, actual Worker/Edge enrollment, and Datagen events reaching DevNull. The live Docker Hub catalog was also checked. Other Cribl releases and full host collection were not validated; rendered browser inspection was unavailable in the execution environment.
