#!/usr/bin/env python3
"""Create, extend, and remove isolated local Cribl Docker deployments."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    from .deployments import Catalog, canonical_path, read_identity
    from .topologies import DISTRIBUTED, PRESETS, build_compose, validate_version
    from .scenarios import SCENARIOS, SAMPLE_EVENTS, config_for, preset_for
except ImportError:
    from deployments import Catalog, canonical_path, read_identity
    from topologies import DISTRIBUTED, PRESETS, build_compose, validate_version
    from scenarios import SCENARIOS, SAMPLE_EVENTS, config_for, preset_for


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, *args, **kwargs):
        return None


HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")


def private_write(path, value):
    """Atomic writes protect existing configuration if generation fails."""
    descriptor, temporary = tempfile.mkstemp(prefix=".lab-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as output:
            output.write(value)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_compose(path, config):
    private_write(path, json.dumps(config, indent=2) + "\n")


def deployment_path(version=None):
    explicit = os.environ.get("WORKDIR")
    if explicit is None:
        if version is None:
            raise ValueError("Provide a version or an explicit WORKDIR for cleanup.")
        explicit = str(Path.home() / ("cribl-lab_" + version.replace(".", "")))
    if any(part in {".", ".."} for part in explicit.split("/")):
        raise ValueError("The deployment directory must not contain . or .. components.")
    path = Path(canonical_path(explicit))
    home = Path.home().resolve()
    if path == home or path in home.parents:
        raise ValueError("The deployment directory cannot be the home directory or one of its ancestors.")
    if path.exists() and not path.is_dir():
        raise ValueError("The deployment path is not a directory.")
    return path


def run(command, *, cwd=None, timeout=60, capture=True):
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=capture, timeout=timeout, check=False)
    if result.returncode:
        # Commands never carry secrets; avoid echoing generated Compose content from diagnostics.
        raise RuntimeError(f"{' '.join(command[:3])} failed (exit {result.returncode}). Check Docker and the deployment activity log.")
    return result.stdout.strip() if capture else ""


def container_images(containers):
    if not containers or any(not re.fullmatch(r"[a-f0-9]{12,64}", identifier) for identifier in containers):
        raise ValueError("Docker did not return valid deployment container identifiers.")
    images = run(["docker", "inspect", "--format", "{{.Image}}", *containers]).splitlines()
    if len(images) != len(containers) or any(not IMAGE_ID.fullmatch(image) for image in images):
        raise ValueError("Docker returned incomplete or invalid container image identifiers.")
    return set(images)


def write_image_receipt(path, images):
    private_write(path, "\n".join(sorted(images)) + "\n")


def compose_command():
    for command in (["docker", "compose"], ["docker-compose"]):
        try:
            result = subprocess.run([*command, "version"], capture_output=True, timeout=15, check=False)
            if result.returncode == 0:
                return command
        except FileNotFoundError:
            pass
    raise RuntimeError("Docker Compose is unavailable. Install docker compose or docker-compose.")


def api(port, path, *, method="GET", data=None, token=None, timeout=10):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/{path}",
                                     data=json.dumps(data).encode() if data is not None else None,
                                     headers=headers, method=method)
    try:
        with HTTP.open(request, timeout=timeout) as response:
            result = json.loads(response.read(2_000_000))
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Cribl {method} {path} returned HTTP {error.code}. Inspect Cribl's logs and license/registration status.") from None
    except (OSError, urllib.error.URLError, ValueError) as error:
        raise RuntimeError(f"Cribl {method} {path} did not return a valid response.") from error
    if not isinstance(result, dict):
        raise RuntimeError(f"Cribl {method} {path} returned an unexpected response.")
    return result


def wait_ready(ports, timeout=300):
    pending = dict(ports)
    deadline = time.monotonic() + timeout
    while pending:
        for name, port in list(pending.items()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Timed out waiting for healthy Cribl nodes: " + ", ".join(pending) + ". Files and volumes were kept for inspection.")
            try:
                if api(port, "health", timeout=min(5, remaining)).get("status") == "healthy":
                    del pending[name]
            except RuntimeError:
                pass
        if pending:
            time.sleep(min(2, max(0, deadline - time.monotonic())))


def authenticate(port, password, timeout=10):
    result = api(port, "auth/login", method="POST", data={"username": "admin", "password": password}, timeout=timeout)
    token = result.get("token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("Cribl did not return an authentication token. Check the saved administrator password.")
    return token


def read_api(port, path, token, timeout=60):
    """Configuration helpers can restart after a commit while health remains green."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"Timed out waiting for Cribl configuration API {path}.")
        try:
            return api(port, path, token=token, timeout=min(5, remaining))
        except RuntimeError:
            time.sleep(min(2, max(0, deadline - time.monotonic())))


def wait_enrolled(port, password, expected, timeout=300, revision=None, edge_revision=None):
    """A healthy process is not sufficient: managed nodes must reach their Leader."""
    pending = dict(expected)
    deadline = time.monotonic() + timeout
    token = None
    errors = {}
    while pending:
        for product, names in list(pending.items()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                detail = "; ".join(f"{product}: {error}" for product, error in errors.items() if product in pending)
                raise RuntimeError("Timed out waiting for managed Cribl nodes to enroll with their Leader: "
                                   + ", ".join(sorted(name for group in pending.values() for name in group))
                                   + (". Last Leader API error: " + detail if detail else ""))
            try:
                if token is None:
                    token = authenticate(port, password, timeout=min(5, remaining))
                # Older Cribl releases expose only this combined Worker/Edge endpoint.
                result = api(port, "master/workers", token=token, timeout=min(5, remaining))
                members = result.get("items")
                if not isinstance(members, list):
                    raise RuntimeError("Cribl returned an invalid managed-node list.")
                group = "default" if product == "stream" else "default_fleet"
                connected = {item.get("info", {}).get("hostname") for item in members
                             if isinstance(item, dict) and isinstance(item.get("info"), dict)
                             and isinstance(item["info"].get("hostname"), str)
                             and item.get("status") == "healthy" and item.get("disconnected", False) is False
                             and item.get("group") == group
                             and (revision is None or product != "stream"
                                  or item["info"].get("cribl", {}).get("config", {}).get("version") == revision)
                             and (edge_revision is None or product != "edge"
                                  or item["info"].get("cribl", {}).get("config", {}).get("version") == edge_revision)}
                errors.pop(product, None)
                if names.issubset(connected):
                    del pending[product]
            except (RuntimeError, TypeError, AttributeError) as error:
                errors[product] = str(error)
        if pending:
            time.sleep(min(2, max(0, deadline - time.monotonic())))


class Deployment:
    def __init__(self, workdir, catalog=None):
        self.workdir = workdir
        self.catalog = catalog or Catalog()
        self.command = None
        self.project = None
        self.offset = None

    def compose(self, *arguments, capture=False):
        if self.command is None:
            self.command = compose_command()
        files = [self.workdir / "stack-compose.yml"]
        files += [self.workdir / f"{feature}-compose.yml" for feature in ("edge", "datagen")
                  if (self.workdir / f"{feature}-compose.yml").is_file()]
        return run([*self.command, "-p", self.project, "--project-directory", str(self.workdir),
                    "--env-file", str(self.workdir / ".env"),
                    *[argument for file in files for argument in ("-f", str(file))], *arguments],
                   cwd=self.workdir, timeout=600, capture=capture)

    def load(self, version=None):
        identity = read_identity(self.workdir)
        if identity is None:
            raise ValueError("This directory is not an initialized Cribl deployment.")
        self.project, self.offset = identity
        row = self.catalog.get(str(self.workdir))
        if row and row["project"] and (row["project"], row["port_offset"]) != identity:
            raise ValueError("The deployment identity differs from its catalog reservation.")
        with self.catalog.connection() as database:
            self.catalog.check_identity(database, str(self.workdir), *identity)
        installed = (self.workdir / "VERSION").read_text().strip()
        validate_version(installed)
        if version is not None and installed != version:
            raise ValueError("The requested version does not match this deployment. Select its installed version.")
        self.version = installed
        saved_setup = (self.workdir / "SETUP").read_text().strip()
        self.scenario = saved_setup if saved_setup in SCENARIOS else None
        self.setup = preset_for(saved_setup)
        if self.setup not in PRESETS:
            raise ValueError("The saved Cribl setup is invalid.")
        values = {}
        for line in (self.workdir / ".env").read_text().splitlines():
            key, separator, value = line.partition("=")
            if separator and key in {"CRIBL_ADMIN_PASSWORD", "CRIBL_DIST_TOKEN"}:
                if key in values:
                    raise ValueError("Duplicate Cribl credential in the deployment .env file.")
                values[key] = value
        self.password, self.token = values.get("CRIBL_ADMIN_PASSWORD"), values.get("CRIBL_DIST_TOKEN")
        # Validate stored credentials without executing the .env file.
        build_compose(self.version, self.setup, self.offset, self.password, self.token)

    def ports(self):
        result = {}
        for file in self.workdir.glob("*-compose.yml"):
            config = json.loads(file.read_text())
            for name, node in config.get("services", {}).items():
                for port in node.get("ports", []):
                    if port["target"] in {9000, 9420}:
                        result[name] = int(port["published"])
        return result

    def incomplete(self, action):
        private_write(self.workdir / ".dashboard-incomplete", f"Cribl {action} is unfinished. Inspect the activity log before retrying or deleting this lab.\n")

    def ready(self, revision=None, edge_revision=None):
        print("Waiting for every Cribl node to report healthy…", flush=True)
        ports = self.ports()
        wait_ready(ports)
        if self.setup in DISTRIBUTED:
            expected = {"stream": {name for name in ports if name.startswith("worker")}}
            edge_nodes = {name for name in ports if name.startswith("edge")}
            if edge_nodes:
                expected["edge"] = edge_nodes
            wait_enrolled(9000 + self.offset, self.password, expected, revision=revision,
                          **({"edge_revision": edge_revision} if edge_revision is not None else {}))
        (self.workdir / ".dashboard-incomplete").unlink(missing_ok=True)

    def create(self, version, setup):
        validate_version(version)
        scenario = setup if setup in SCENARIOS else None
        saved_setup = setup
        setup = preset_for(setup)
        if setup not in PRESETS:
            raise ValueError("Choose a supported Cribl deployment setup.")
        if self.workdir.exists():
            raise ValueError("The deployment directory already exists. Select it to manage the lab, or choose a new directory.")
        run(["docker", "info"])
        self.command = compose_command()
        self.project, self.offset = self.catalog.reserve(str(self.workdir), version)
        for kind in ("container", "network", "volume"):
            flags = ["-a", "-q"] if kind == "container" else ["-q"]
            if run(["docker", kind, "ls", *flags, "--filter", f"label=com.docker.compose.project={self.project}"]):
                raise ValueError("Docker resources already exist for this deployment identity. Inspect them before creating the lab.")
        self.workdir.parent.mkdir(parents=True, exist_ok=True)
        self.workdir.mkdir(mode=0o700)
        private_write(self.workdir / "PRODUCT", "cribl\n")
        self.catalog.mark_initialized(self.workdir, self.project, self.offset)
        self.version, self.setup, self.scenario = version, setup, scenario
        # Fixed category characters satisfy Cribl's password complexity rule.
        self.password = "LabA1_" + secrets.token_hex(24)
        self.token = secrets.token_hex(32)
        private_write(self.workdir / ".env", f"COMPOSE_PROJECT_NAME={self.project}\nPORT_OFFSET={self.offset}\nCRIBL_ADMIN_PASSWORD={self.password}\nCRIBL_DIST_TOKEN={self.token}\n")
        private_write(self.workdir / "VERSION", version + "\n")
        private_write(self.workdir / "SETUP", saved_setup + "\n")
        write_compose(self.workdir / "stack-compose.yml", build_compose(version, setup, self.offset, self.password, self.token))
        self.incomplete("deployment")
        self.compose("config", "--quiet", capture=True)
        print(f"Deploying Cribl {version} ({setup}) in {self.workdir}", flush=True)
        self.compose("pull")
        self.compose("up", "-d")
        containers = run(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}",
                          "--filter", f"label=com.docker.compose.project.working_dir={self.workdir}"]).split()
        write_image_receipt(self.workdir / ".deployment-images", container_images(containers))
        self.ready()
        self.incomplete("initial configuration commit")
        admin_ports = [9420 + self.offset] if setup == "edge" else [9000 + self.offset]
        if setup == "multi-instance":
            admin_ports.append(9001 + self.offset)
        for port in admin_ports:
            token = authenticate(port, self.password)
            api(port, "version/commit", method="POST", data={"message": "Initialize local Cribl lab"}, token=token)
        (self.workdir / ".dashboard-incomplete").unlink(missing_ok=True)
        if setup in {"edge", "hybrid"}:
            write_compose(self.workdir / "edge-compose.yml", {"services": {}})
        if scenario:
            self.configure_scenario()
        print(f"Cribl is ready. Open http://127.0.0.1:{(9420 if setup == 'edge' else 9000) + self.offset} and use the dashboard's Copy admin password control.", flush=True)

    def configure_scenario(self):
        """Install exercises only on a newly created lab; never rewrite a user's lab."""
        self.incomplete("scenario setup")
        if self.scenario in {"worker-recovery", "leader-outage"}:
            self.add_datagen(self.version)
            self.incomplete("scenario setup")
        else:
            port = 9000 + self.offset
            token = authenticate(port, self.password)
            targets = [(port, token, "m/default/" if self.setup in DISTRIBUTED else "", False, 0)]
            if self.setup == "multi-instance":
                targets.append((9001 + self.offset, authenticate(9001 + self.offset, self.password), "", False, 1))
            if self.setup == "hybrid":
                targets.append((port, token, "m/default_fleet/", True, 0))
            for target_port, session, prefix, edge, variant in targets:
                read_api(target_port, prefix + "pipelines", session)
                config = config_for(self.scenario, variant=variant, edge=edge)
                for kind, endpoint in (("samples", "system/samples"), ("outputs", "system/outputs"),
                                       ("pipelines", "pipelines"), ("inputs", "system/inputs")):
                    for payload in config[kind]:
                        api(target_port, prefix + endpoint, method="POST", data=payload, token=session)
                if config["routes"]:
                    tables = read_api(target_port, prefix + "routes", session).get("items")
                    if (not isinstance(tables, list) or len(tables) != 1 or not isinstance(tables[0], dict)
                            or tables[0].get("id") != "default" or not isinstance(tables[0].get("routes"), list)):
                        raise RuntimeError("Cribl returned an invalid default route table; scenario routes were not changed.")
                    routes = tables[0]
                    routes["routes"] = config["routes"] + routes["routes"]
                    api(target_port, prefix + "routes/default", method="PATCH", data=routes, token=session)
                committed = api(target_port, "version/commit", method="POST",
                                data={"message": "Prepare " + self.scenario + (" Edge" if edge else "")}, token=session)
                if self.setup in DISTRIBUTED:
                    try:
                        revision = committed["items"][0]["commit"]
                    except (KeyError, IndexError, TypeError):
                        raise RuntimeError("Cribl did not return a scenario commit revision; configuration was not deployed.") from None
                    if not isinstance(revision, str) or not revision:
                        raise RuntimeError("Cribl returned an invalid scenario commit revision; configuration was not deployed.")
                    group = "default_fleet" if edge else "default"
                    api(target_port, f"master/groups/{group}/deploy", method="PATCH", data={"version": revision}, token=session)
                    api(target_port, "version/commit", method="POST",
                        data={"message": "Sync scenario deployment", "files": ["local/cribl/groups.yml"]}, token=session)
                    if edge:
                        self.ready(edge_revision=revision)
                    else:
                        self.ready(revision=revision)
                    self.incomplete("scenario setup")
        private_write(self.workdir / "SCENARIO.json", json.dumps(SCENARIOS[self.scenario], indent=2) + "\n")
        if self.scenario == "security-onboarding":
            private_write(self.workdir / "sample-syslog.txt", "\n".join(event["_raw"] for event in SAMPLE_EVENTS[self.scenario]) + "\n")
        (self.workdir / ".dashboard-incomplete").unlink(missing_ok=True)
        print(f"Scenario {self.scenario} is prepared. Follow the dashboard exercise steps.", flush=True)

    def add_edge(self, version):
        self.load(version)
        if self.setup in {"edge", "hybrid"}:
            self.ready()
            if not (self.workdir / "edge-compose.yml").exists():
                write_compose(self.workdir / "edge-compose.yml", {"services": {}})
            print("Edge is already included in this deployment.", flush=True)
            return
        config = build_compose(self.version, self.setup, self.offset, self.password, self.token, edge_only=True)
        self.incomplete("Edge setup")
        if not (self.workdir / "edge-compose.yml").exists():
            write_compose(self.workdir / "edge-compose.yml", config)
        self.compose("config", "--quiet", capture=True)
        self.compose("up", "-d", "edge1", "edge2")
        self.ready()
        print("Two managed Cribl Edge nodes are ready in default_fleet.", flush=True)

    def add_datagen(self, version):
        self.load(version)
        wait_ready(self.ports())
        ports = [9420 + self.offset] if self.setup == "edge" else [9000 + self.offset]
        if self.setup == "multi-instance":
            ports.append(9001 + self.offset)
        sessions = []
        for port in ports:
            token = authenticate(port, self.password)
            statuses = read_api(port, "version/status", token).get("items")
            if (not isinstance(statuses, list) or len(statuses) != 1 or not isinstance(statuses[0], dict)
                    or not isinstance(statuses[0].get("files"), list)):
                raise RuntimeError("Cribl returned an invalid configuration status. Datagen was not changed.")
            if any(statuses[0].get(key) for key in ("files", "not_added", "conflicted", "created", "deleted", "modified", "renamed", "staged")):
                raise ValueError("Cribl has pending configuration changes. Commit and deploy them, or revert them, in Cribl before adding Datagen. No configuration was changed.")
            sessions.append((port, token))
        self.incomplete("Datagen setup")
        revision = None
        for port, token in sessions:
            prefix = "m/default/" if self.setup in DISTRIBUTED else ""
            samples = read_api(port, prefix + "system/samples", token).get("items", [])
            if not isinstance(samples, list):
                raise RuntimeError("Cribl returned an invalid list of Datagen templates.")
            sample = next((item.get("id") for item in samples if isinstance(item, dict)
                           and item.get("sampleName") == "weblog.log" and item.get("isTemplate") is True), None)
            if not isinstance(sample, str) or not sample:
                raise RuntimeError("The bundled weblog.log Datagen template is unavailable in this Cribl version.")
            desired = {"id": "lab_datagen", "type": "datagen", "disabled": False,
                       "samples": [{"sample": sample, "eventsPerSec": 10}],
                       "sendToRoutes": False, "connections": [{"output": "devnull"}]}
            inputs = read_api(port, prefix + "system/inputs", token).get("items")
            if not isinstance(inputs, list):
                raise RuntimeError("Cribl returned an invalid list of Sources.")
            existing = next((item for item in inputs if isinstance(item, dict) and item.get("id") == "lab_datagen"), None)
            if existing is not None:
                matches = all(existing.get(key) == desired[key] for key in ("type", "disabled", "sendToRoutes"))
                for key in ("samples", "connections"):
                    actual = existing.get(key)
                    matches = matches and isinstance(actual, list) and len(actual) == 1 and isinstance(actual[0], dict)
                    if matches:
                        matches = all(actual[0].get(field) == value for field, value in desired[key][0].items())
                if not matches:
                    raise ValueError("A different Source named lab_datagen exists. Rename it in Cribl before adding the lab Datagen.")
                if (self.workdir / "datagen-compose.yml").is_file():
                    # A completed Source needs no empty commit or redeploy.
                    continue
            else:
                api(port, prefix + "system/inputs", method="POST", data=desired, token=token)
            data = {"message": "Enable lab Datagen to DevNull"}
            if self.setup in DISTRIBUTED:
                data.update({"group": "default", "files": ["groups/default/local/cribl/inputs.yml"]})
            else:
                data["files"] = ["local/edge/inputs.yml" if self.setup == "edge" else "local/cribl/inputs.yml"]
            committed = api(port, "version/commit", method="POST", data=data, token=token)
            if self.setup in DISTRIBUTED:
                try:
                    revision = committed["items"][0]["commit"]
                except (KeyError, IndexError, TypeError):
                    raise RuntimeError("Cribl did not return a commit revision; Datagen was not deployed.") from None
                if not isinstance(revision, str) or not revision:
                    raise RuntimeError("Cribl returned an invalid commit revision; Datagen was not deployed.")
                api(port, "master/groups/default/deploy", method="PATCH", data={"version": revision}, token=token)
                api(port, "version/commit", method="POST", data={"message": "Sync lab Datagen deployment", "files": ["local/cribl/groups.yml"]}, token=token)
        self.ready(revision=revision)
        write_compose(self.workdir / "datagen-compose.yml", {"services": {}})
        print("Native Datagen is enabled at 10 events/second per node, connected directly to DevNull. Inspect it in Cribl Monitoring or Live capture.", flush=True)

    def cleanup(self, version=None, images=False):
        self.catalog.check_cleanup(str(self.workdir))
        row = self.catalog.get(str(self.workdir))
        if not self.workdir.exists():
            if not row or not row["project"]:
                self.catalog.forget(str(self.workdir))
                print("No deployment directory exists.", flush=True)
                return
            identity = None
        else:
            marker = self.workdir / "PRODUCT"
            if marker.is_symlink() or not marker.is_file() or marker.read_text().strip() != "cribl":
                raise ValueError("Refusing cleanup: this is not a Cribl lab directory.")
            identity = read_identity(self.workdir)
        if identity is None and row and row["initialized"] == 0:
            self.catalog.forget(self.workdir, reservation_only=True)
            print("Released the unused deployment reservation. Docker resources and files were kept.", flush=True)
            return
        disk_identity = identity
        if identity is None:
            if not row or not row["project"]:
                raise ValueError("Refusing cleanup: the partial deployment has no catalog identity.")
            identity = row["project"], row["port_offset"]
        if row and row["project"] and identity != (row["project"], row["port_offset"]):
            raise ValueError("Refusing cleanup: the deployment identity differs from its catalog reservation.")
        with self.catalog.connection() as database:
            self.catalog.check_identity(database, str(self.workdir), *identity)
        self.project, self.offset = identity
        if version is not None and (self.workdir / "VERSION").exists() and (self.workdir / "VERSION").read_text().strip() != version:
            raise ValueError("The requested cleanup version does not match this deployment.")
        containers = run(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}"]).split()
        if any(not re.fullmatch(r"[a-f0-9]{12,64}", value) for value in containers):
            raise ValueError("Docker returned an invalid container identifier.")
        if containers:
            owners = run(["docker", "inspect", "--format", '{{index .Config.Labels "com.docker.compose.project.working_dir"}}', *containers]).splitlines()
            if len(owners) != len(containers) or any(owner != str(self.workdir) for owner in owners):
                raise ValueError("Refusing cleanup: a container with this project name belongs to another directory.")
        networks = run(["docker", "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={self.project}"]).split()
        volumes = run(["docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={self.project}"]).split()
        if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value) for value in networks + volumes):
            raise ValueError("Docker returned an invalid network or volume identifier.")
        if row and row["project"] and row["initialized"] != 1:
            if disk_identity or containers:
                # Preserve verified ownership if cleanup removes containers but later fails on a volume.
                self.catalog.mark_initialized(self.workdir, *identity)
            elif networks or volumes or self.workdir.exists():
                raise ValueError("Refusing cleanup: the legacy catalog reservation cannot establish ownership of the remaining files or Docker resources.")
        image_ids = set()
        if images:
            if containers:
                image_ids = container_images(containers)
            receipt = self.workdir / ".deployment-images"
            try:
                with open(receipt, encoding="utf-8", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as saved:
                    info = os.fstat(saved.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("Invalid deployment image receipt.")
                    for line in saved:
                        reference = line.rstrip("\n")
                        if IMAGE_ID.fullmatch(reference):
                            image_ids.add(reference)
                        elif not re.fullmatch(r"cribl/cribl:[4-9]\.[0-9]{1,2}\.[0-9]{1,2}", reference):
                            raise ValueError("The saved deployment image reference is invalid.")
                if not image_ids:
                    print("Kept the image because the legacy receipt contains only a tag and no deployment container identifies it.", flush=True)
            except FileNotFoundError:
                pass
            if containers and self.workdir.exists():
                # Save the evidence before removing the containers so cleanup can be retried.
                write_image_receipt(receipt, image_ids)
            if image_ids:
                image_ids.intersection_update(run(["docker", "image", "ls", "-a", "-q", "--no-trunc"]).split())
        if containers:
            run(["docker", "stop", "--time", "30", *containers], timeout=120)
            run(["docker", "rm", *containers])
        if networks:
            run(["docker", "network", "rm", *networks])
        if volumes:
            run(["docker", "volume", "rm", *volumes])
        for image in sorted(image_ids):
            if run(["docker", "ps", "-aq", "--filter", f"ancestor={image}"]):
                print("Kept a Cribl image used by another container.", flush=True)
            else:
                run(["docker", "image", "rm", image])
        if self.workdir.exists():
            shutil.rmtree(self.workdir)
        self.catalog.forget(str(self.workdir))
        print(f"Removed Cribl deployment: {self.workdir}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    stack = actions.add_parser("stack", aliases=["build", "start"], help="Create a new Cribl lab")
    stack.add_argument("version", type=validate_version)
    stack.add_argument("setup", choices=[*PRESETS, *SCENARIOS], default="cluster", nargs="?")
    for name in ("edge", "datagen"):
        addon = actions.add_parser(name, help="Add " + name + " to an existing Cribl lab")
        addon.add_argument("version", type=validate_version)
    cleanup = actions.add_parser("cleanup", help="Delete only the selected Cribl lab and its data")
    cleanup.add_argument("version", type=validate_version, nargs="?")
    cleanup.add_argument("--images", action="store_true", help="Also remove images unused by other containers")
    args = parser.parse_args(argv)
    try:
        deployment = Deployment(deployment_path(args.version))
        if args.action in {"stack", "build", "start"}:
            deployment.create(args.version, args.setup)
        elif args.action == "edge":
            deployment.add_edge(args.version)
        elif args.action == "datagen":
            deployment.add_datagen(args.version)
        else:
            deployment.cleanup(args.version, args.images)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        print(f"Cribl lab action failed: {error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
