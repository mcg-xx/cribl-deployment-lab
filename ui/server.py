#!/usr/bin/env python3
"""Local, dependency-free control panel for this repository's deployment script."""

import argparse
import copy
import datetime
import errno
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
PRODUCT_LOGOS = {"/icons/cribl.svg", "/icons/cribl-stream.svg", "/icons/cribl-edge.svg", "/icons/docker.svg", "/icons/cribl-deployment-lab.png"}
sys.path.insert(0, str(UI))
from deployments import Catalog, read_identity
from runtime import private_write
from scenarios import SCENARIOS
FEATURES = [
    {"id": "stack", "label": "Cribl core", "description": "Cribl Stream or Edge in the selected deployment setup. Required for every deployment."},
    {"id": "edge", "label": "Cribl Edge", "description": "Collect data at the edge; managed by the Leader in distributed labs.", "setups": ["cluster", "scaled", "edge", "hybrid"]},
    {"id": "datagen", "label": "Sample data", "description": "Native Cribl Datagen sends sample events to a DevNull destination for pipeline practice."},
]
FEATURE_IDS = [feature["id"] for feature in FEATURES]
SETUPS = [
    {"id": "minimal", "label": "Minimal lab", "components": "1 standalone Cribl Stream instance", "description": "Learning pipelines with lower resource use", "minMajor": 4, "features": []},
    {"id": "cluster", "label": "Distributed Stream lab", "components": "1 Leader + 2 Stream Workers", "description": "Worker Groups, routing and distributed processing", "minMajor": 4, "features": []},
    {"id": "scaled", "label": "Scaled Stream lab", "components": "1 Leader + 4 Stream Workers", "description": "Larger Worker Groups and processing capacity", "minMajor": 4, "features": []},
    {"id": "edge", "label": "Standalone Edge lab", "components": "1 standalone Cribl Edge instance", "description": "Explore collection and processing at the edge", "minMajor": 4, "features": ["edge"]},
    {"id": "hybrid", "label": "Stream + Edge lab", "components": "1 Leader + 2 Stream Workers + 2 managed Edge Nodes", "description": "Manage Stream Worker Groups and Edge Fleets together", "minMajor": 4, "features": ["edge"]},
    {"id": "multi-instance", "label": "Multi-instance lab", "components": "2 independent Cribl Stream instances", "description": "Compare pipelines and configurations in separate instances", "minMajor": 4, "features": []},
]
BASE_SETUPS = {setup["id"]: setup for setup in SETUPS}
SETUPS += [{**BASE_SETUPS[scenario["preset"]], "id": identifier, "preset": scenario["preset"],
            "label": scenario["title"], "description": scenario["description"],
            "features": scenario.get("features", BASE_SETUPS[scenario["preset"]]["features"]),
            "scenario": scenario}
           for identifier, scenario in SCENARIOS.items()]
ARCHITECTURE_IMAGES = {f"/architectures/{setup['id']}.png": ROOT / "docs/assets/imagegen/architectures" / f"{setup['id']}.png"
                       for setup in SETUPS}
VERSION_RE = re.compile(r"[4-9]\.[0-9]{1,2}\.[0-9]{1,2}\Z")
ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
SECRET_RE = re.compile(r"password|passwd|token|secret|credential|encryption.?key|to login|user[12]/user[12]|authorization|api.?key", re.I)
ONE_SHOT_SERVICES = {"setup"}


def deployment_status(containers):
    # shortcut: Summarizes observed containers; compare Compose services if missing-container detection is needed.
    if all(container["state"] in {"exited", "dead"} for container in containers):
        return "STOPPED"
    running = starting = stopped = degraded = unknown = False
    for container in containers:
        state, health = container["state"], container["health"]
        one_shot = container["service"] in ONE_SHOT_SERVICES
        if state in {"dead", "restarting", "paused"} or health == "unhealthy":
            degraded = True
        elif state == "exited":
            if not container["status"].startswith("Exited (0)"):
                degraded = True
            elif not one_shot:
                stopped = True
        elif state == "created" or (state == "running" and (health == "starting" or one_shot)):
            starting = True
        elif state == "running" and health in {"", "healthy"}:
            running = True
        else:
            unknown = True
    if degraded or (stopped and (running or starting)):
        return "DEGRADED"
    if unknown:
        return "UNKNOWN"
    if starting:
        return "STARTING"
    return "UP" if running else "STOPPED"


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def version_key(value):
    return tuple(int(part) for part in value.split("."))


def deployment_ports(offset, setup, features):
    if offset is None:
        return []
    setup = SCENARIOS.get(setup, {}).get("preset", setup)
    distributed = setup in {"cluster", "scaled", "hybrid"}
    return [{"service": label, "hostPort": host + offset, "containerPort": target, "protocol": "tcp", "enabled": enabled}
            for label, host, target, enabled in [
                ("Cribl Leader" if distributed else "Cribl Stream", 9000, 9000, "stack" in features and setup != "edge"),
                ("Secondary Cribl Stream", 9001, 9000, setup == "multi-instance"),
                ("Worker 1 UI", 9010, 9000, distributed),
                ("Worker 2 UI", 9011, 9000, distributed),
                ("Worker 3 UI", 9012, 9000, setup == "scaled"),
                ("Worker 4 UI", 9013, 9000, setup == "scaled"),
                ("Edge 1 UI", 9420, 9420, "edge" in features),
                ("Edge 2 UI", 9421, 9420, "edge" in features and setup != "edge"),
                ("Syslog TCP (configure Source)", 9514, 9514, "stack" in features),
                ("HTTP Event Collector (configure Source)", 8088, 8088, "stack" in features),
            ]]


def selected_workdir(value):
    if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError("Enter an absolute deployment directory or a path beginning with ~/.")
    try:
        path = Path(value.strip()).expanduser()
        if not path.is_absolute():
            raise ValueError("Enter an absolute deployment directory or a path beginning with ~/.")
        if path.is_symlink():
            raise ValueError("Choose a deployment directory, not a symbolic link.")
        path = path.resolve()
    except (OSError, RuntimeError) as error:
        raise ValueError("The deployment directory could not be resolved.") from error
    if path in {Path.home().resolve(), ROOT, *Path.home().resolve().parents, *ROOT.parents}:
        raise ValueError("Choose a dedicated deployment directory, not your home, project or a parent directory.")
    if path.exists() and not path.is_dir():
        raise ValueError("The deployment directory must be a directory, not a file.")
    return path


def selected_setup(value):
    if isinstance(value, str):
        for setup in SETUPS:
            if setup["id"] == value:
                return setup
    raise ValueError("Choose a supported deployment setup.")


def selected_features(value, setup="cluster"):
    if not isinstance(value, list) or any(not isinstance(item, str) or item not in FEATURE_IDS for item in value):
        raise ValueError("Choose only supported deployment components.")
    required = selected_setup(setup)["features"]
    selected = [feature for feature in FEATURE_IDS if feature == "stack" or feature in value or feature in required]
    setup = SCENARIOS.get(setup, {}).get("preset", setup)
    if "edge" in selected and setup not in {"cluster", "scaled", "edge", "hybrid"}:
        raise ValueError("Managed Edge Nodes require a distributed Stream setup.")
    return selected


def compatible(version, features, setup="cluster"):
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        return False
    selected = selected_setup(setup)
    setup = SCENARIOS.get(setup, {}).get("preset", setup)
    return (version_key(version)[0] >= selected["minMajor"]
            and all(feature in FEATURE_IDS for feature in features)
            and ("edge" not in features or setup in {"cluster", "scaled", "edge", "hybrid"}))


def image_repositories(version, features):
    return {"cribl/cribl"}


def safe_log(line):
    line = ANSI_RE.sub("", line)
    line = "".join(character for character in line if character.isprintable() or character == "\t").strip()
    line = line.lstrip("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏ ")
    if SECRET_RE.search(line):
        return "[Credential-related output hidden; see .env in the deployment directory locally.]"
    return line[:1000]


def read_catalog(url):
    with urllib.request.urlopen(url, timeout=20) as response:
        data = response.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise ValueError("Registry response is too large.")
        return data.decode("utf-8", errors="replace")


def fetch_tags(repository):
    path = f"/v2/repositories/{repository}/tags"
    url = f"https://hub.docker.com{path}?page_size=100"
    tags, seen = set(), set()
    for _ in range(200):
        if url in seen:
            raise ValueError("Unexpected registry pagination.")
        seen.add(url)
        payload = json.loads(read_catalog(url))
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise ValueError("The Cribl image catalog returned invalid image tags.")
        for image in payload["results"]:
            if not isinstance(image, dict) or not isinstance(image.get("name"), str):
                raise ValueError("The Cribl image catalog returned invalid image tags.")
            if VERSION_RE.fullmatch(image["name"]):
                tags.add(image["name"])
        next_url = payload.get("next")
        if next_url is None:
            if not tags:
                raise ValueError("The Cribl image catalog returned no stable image tags.")
            return tags
        if not isinstance(next_url, str):
            raise ValueError("Unexpected registry pagination.")
        parsed = urllib.parse.urlsplit(next_url)
        if parsed.scheme != "https" or parsed.netloc != "hub.docker.com" or parsed.path.rstrip("/") != path:
            raise ValueError("Unexpected registry pagination destination.")
        url = next_url
    raise ValueError("Unexpected registry pagination.")


class Registry:
    def __init__(self):
        self.cache = {}
        self.lock = threading.Lock()

    def versions(self, features, refresh=False, setup="cluster"):
        features = selected_features(features, setup)
        with self.lock:
            required = image_repositories("4.0.0", features)
            pending = [repo for repo in required if refresh or repo not in self.cache or time.monotonic() - self.cache[repo][1] > 900]
            errors = []
            if pending:
                limit = threading.Semaphore(4)

                def fetch(repo):
                    with limit:
                        try:
                            self.cache[repo] = (fetch_tags(repo), time.monotonic(), now())
                        except (OSError, ValueError, KeyError) as error:
                            errors.append(f"{repo}: {safe_log(str(error))}")

                # Registry requests must not keep Python alive after the HTTP server exits.
                workers = [threading.Thread(target=fetch, args=(repo,), daemon=True) for repo in pending]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join()
            missing = required.difference(self.cache)
            versions = []
            if not missing:
                candidates = self.cache["cribl/cribl"][0]
                versions = sorted((version for version in candidates if compatible(version, features, setup)
                                   and all(version in self.cache[repo][0] for repo in image_repositories(version, features))), key=version_key, reverse=True)
            result = {"versions": versions, "source": "Docker Hub · cribl/cribl", "updatedAt": min((self.cache[repo][2] for repo in required if repo in self.cache), default=None), "stale": bool(errors)}
            if errors:
                result["error"] = "Could not refresh the Cribl image registry. " + ("Showing cached versions. " if not missing else "No complete version catalog is available. ") + "; ".join(errors)
            return result


class Dashboard:
    def __init__(self, workdir=None):
        self.workdir_file = Path.home() / ".config" / "cribl-deployment-lab" / "workdir.json" if workdir is None else None
        self.workdir = selected_workdir(str(workdir) if workdir is not None else os.environ.get("WORKDIR", str(Path.home() / "cribl-lab")))
        self.workdir_base = self.workdir
        self.catalog = Catalog(self.workdir.parent / ".deployments.sqlite3") if workdir is not None else Catalog()
        saved = self.catalog.get_selected() if workdir is None else None
        if workdir is None and (saved or self.workdir_file.exists()):
            migrating = saved is None
            try:
                saved = saved or json.loads(self.workdir_file.read_text())
                saved_workdir = selected_workdir(saved["workdir"])
                saved_base = selected_workdir(saved["workdirBase"])
                if str(saved_workdir) != saved["workdir"]:
                    raise ValueError("The saved directory resolves to a different location.")
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise ValueError(f"Cannot restore the deployment directory. Inspect {self.workdir_file}: {error}") from error
            if "WORKDIR" not in os.environ or self.workdir in {saved_base, saved_workdir}:
                self.workdir, self.workdir_base = saved_workdir, saved_base
                self.catalog.select(str(saved_workdir), str(saved_base))
            else:
                self.catalog.remember(str(saved_workdir), str(saved_base))
            if migrating:
                self.workdir_file.rename(self.workdir_file.with_suffix(".json.migrated"))
        elif workdir is None and "WORKDIR" not in os.environ and not self.workdir.exists():
            known = self.catalog.list()
            if known:
                self.workdir = selected_workdir(known[0]["workdir"])
                self.workdir_base = selected_workdir(known[0]["workdirBase"])
        if self.workdir.exists():
            known = self.catalog.get(str(self.workdir))
            if known:
                self.workdir_base = selected_workdir(known["workdirBase"])
            if self.workdir_base == self.workdir:
                try:
                    version = (self.workdir / "VERSION").read_text().strip()
                    suffix = "_" + version.replace(".", "")
                    if VERSION_RE.fullmatch(version) and self.workdir.name.endswith(suffix) and len(self.workdir.name) > len(suffix):
                        self.workdir_base = selected_workdir(str(self.workdir)[:-len(suffix)])
                except OSError:
                    pass
            self.catalog.remember(str(self.workdir), str(self.workdir_base))
        self.registry = Registry()
        self.instance_id = secrets.token_hex(8)
        self.csrf_token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.operation_lock = threading.Lock()
        self.job = None
        self.worker = None
        self.process = None
        self.stopping = threading.Event()
        self.exit_mode = "keep"
        self._shutdown_started = False

    def config(self):
        return {"csrfToken": self.csrf_token, "instanceId": self.instance_id, "workdir": str(self.workdir), "workdirBase": str(self.workdir_base), "features": FEATURES, "setups": SETUPS,
                "exitMode": self.exit_mode,
                "envPath": str(self.workdir / ".env"), "registryUrl": "https://hub.docker.com/r/cribl/cribl/tags",
                "requirements": ["Docker running with Compose V2 installed", "Python 3 and Bash", "Internet access to Docker Hub; enough memory for the selected topology"]}

    def password(self, data):
        with self.operation_lock:
            if data.get("workdir") != str(self.workdir):
                raise ValueError("The deployment directory changed. Refresh and try again.")
            if selected_workdir(str(self.workdir)) != self.workdir:
                raise ValueError("The deployment directory changed. Refresh and try again.")
            try:
                read_identity(self.workdir)
                path = self.workdir / ".env"
                if path.is_symlink():
                    raise ValueError("The credentials file must not be a symbolic link.")
                matches = [match[1] for line in path.read_text().splitlines()
                           if (match := re.fullmatch(r"CRIBL_ADMIN_PASSWORD=(.+)", line))]
                if len(matches) == 1 and matches[0].strip():
                    return {"password": matches[0]}
            except (OSError, UnicodeError) as error:
                raise ValueError("Could not read this deployment's credentials. Check its .env file locally.") from error
            raise ValueError("The Cribl admin password is not available yet. Wait for setup to finish and check .env.")

    def settings(self, data):
        value = data.get("exitMode")
        if not isinstance(value, str) or value not in {"keep", "stop", "delete", "delete-images"}:
            raise ValueError("Choose a supported exit mode.")
        if value in {"delete", "delete-images"} and data.get("confirmation") != "DELETE":
            raise ValueError("Type DELETE to confirm removal of this deployment and its data when exiting.")
        with self.lock:
            if self.stopping.is_set():
                raise ValueError("The dashboard is shutting down.")
            self.check_cleanup_target(data)
            self.exit_mode = value
        return {"exitMode": value}

    def check_cleanup_target(self, data):
        if "workdir" in data and data["workdir"] != str(self.workdir):
            raise ValueError("The deployment directory changed. Review the current directory and try again.")

    def deployment(self, workdir=None, base=None):
        workdir = self.workdir if workdir is None else workdir
        try:
            version = (workdir / "VERSION").read_text().strip()
        except OSError:
            version = None
        marker = workdir / ".dashboard-incomplete"
        try:
            with open(marker, encoding="utf-8", opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as saved:
                info = os.fstat(saved.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Invalid marker file")
                incomplete = saved.read().strip()
        except FileNotFoundError:
            incomplete = None
        except (OSError, ValueError):
            incomplete = "An incomplete deployment marker could not be read. Inspect the deployment files before continuing."
        setup = "cluster"
        try:
            setup = (workdir / "SETUP").read_text().strip()
            selected_setup(setup)
        except FileNotFoundError:
            pass  # The default topology is a distributed Stream lab.
        except (OSError, ValueError):
            setup = None
            incomplete = incomplete or "The deployment setup is unreadable or unsupported. Inspect the SETUP file before continuing."
        features = [feature for feature in FEATURE_IDS if (workdir / f"{feature}-compose.yml").is_file()]
        if workdir.exists() and (not version or not VERSION_RE.fullmatch(version) or "stack" not in features):
            incomplete = incomplete or "The deployment directory is incomplete. Inspect its files. To intentionally delete its data and rebuild, use Stop and delete in Monitor and wait for cleanup to finish."
        offset = None
        try:
            identity = read_identity(workdir)
            saved = self.catalog.get(str(workdir))
            offset = identity[1] if identity else saved["port_offset"] if saved else None
        except (OSError, ValueError) as error:
            incomplete = incomplete or str(error)
        return {"exists": workdir.exists(), "version": version if version and VERSION_RE.fullmatch(version) else None,
                "setup": setup, "features": features, "incomplete": incomplete, "workdir": str(workdir), "workdirBase": str(base or self.workdir_base),
                "ports": deployment_ports(offset, setup, features)}

    def remember_workdir(self, base, workdir):
        try:
            self.catalog.select(str(workdir), str(base))
        except (OSError, sqlite3.Error) as error:
            raise ValueError("Could not save the deployment directory. No deployment was started.") from error

    def deployments(self):
        return [self.deployment(Path(row["workdir"]), Path(row["workdirBase"])) for row in self.catalog.list()]

    def select(self, data):
        with self.operation_lock:
            self.check_idle()
            if "currentWorkdir" in data:
                self.check_cleanup_target({"workdir": data["currentWorkdir"]})
            workdir = selected_workdir(data.get("workdir"))
            row = next((row for row in self.catalog.list() if row["workdir"] == str(workdir)), None)
            if row is None:
                raise ValueError("Choose a saved deployment from the list.")
            base = selected_workdir(row["workdirBase"])
            self.remember_workdir(base, workdir)
            with self.lock:
                if self.stopping.is_set():
                    raise ValueError("The dashboard is shutting down.")
                self.workdir, self.workdir_base = workdir, base
                self.exit_mode = "keep"
                self.job = None
            return self.config()

    def project(self, workdir=None):
        workdir = self.workdir if workdir is None else workdir
        identity = read_identity(workdir)
        row = self.catalog.get(str(workdir))
        if row and row["project"]:
            if identity and identity != (row["project"], row["port_offset"]):
                raise ValueError("The saved Docker project changed. Inspect the deployment files before continuing.")
            if row["initialized"] == 0 and identity is None:
                return None
            return row["project"]
        if identity:
            return identity[0]
        return "cribl_uncreated_" + hashlib.sha256(str(workdir).encode()).hexdigest()[:12]

    def containers(self, all_deployments=False):
        try:
            command = ["docker", "ps", "-a", "--filter"]
            output_format = "{{json .}}"
            if all_deployments:
                command.append("label=com.docker.compose.project")
                output_format = ('{"container":{{json .}},"project":{{json (.Label "com.docker.compose.project")}},'
                                 '"workdir":{{json (.Label "com.docker.compose.project.working_dir")}},'
                                 '"service":{{json (.Label "com.docker.compose.service")}}}')
            else:
                project = self.project()
                if project is None:
                    return {"available": True, "error": None}, []
                command.extend(["label=com.docker.compose.project=" + project, "--filter",
                                "label=com.docker.compose.project.working_dir=" + str(self.workdir)])
            result = subprocess.run([*command, "--format", output_format], capture_output=True, text=True, timeout=10, check=False)
            if result.returncode:
                return {"available": False, "error": safe_log(result.stderr) or "Docker is unavailable."}, []
            containers = []
            for line in result.stdout.splitlines():
                if not line.strip():
                    continue
                record = json.loads(line)
                row = record["container"] if all_deployments else record
                if all_deployments:
                    if any(not isinstance(record[key], str) for key in ("project", "workdir", "service")):
                        raise ValueError("Docker returned invalid deployment labels.")
                    service = record["service"]
                else:
                    labels = dict(pair.split("=", 1) for pair in row.get("Labels", "").split(",") if "=" in pair)
                    service = labels.get("com.docker.compose.service", "")
                health_match = re.search(r"\((healthy|unhealthy|health: starting)\)", row.get("Status", ""))
                container = {"id": row["ID"], "name": row.get("Names", ""), "image": row.get("Image", ""), "state": row.get("State", ""),
                             "status": row.get("Status", ""), "health": health_match.group(1).replace("health: ", "") if health_match else "",
                             "ports": row.get("Ports", ""), "service": service}
                if any(not isinstance(value, str) for value in container.values()):
                    raise ValueError("Docker returned invalid container information.")
                if all_deployments:
                    container.update(project=record["project"], workdir=record["workdir"])
                containers.append(container)
            return {"available": True, "error": None}, containers
        except (OSError, subprocess.TimeoutExpired, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as error:
            return {"available": False, "error": safe_log(str(error))}, []

    def images(self):
        repositories = {"cribl/cribl", "docker.io/cribl/cribl"}
        try:
            result = subprocess.run(["docker", "image", "ls", "--format", "{{json .}}"],
                                    capture_output=True, text=True, timeout=10, check=False)
            if result.returncode:
                return {"docker": {"available": False, "error": safe_log(result.stderr) or "Docker is unavailable."}, "images": []}
            images = {}
            for line in result.stdout.splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                image = {"repository": row["Repository"], "tag": row["Tag"], "id": row["ID"], "size": row["Size"]}
                if any(not isinstance(value, str) for value in image.values()):
                    raise ValueError("Docker returned invalid image information.")
                if image["repository"] in repositories:
                    images[(image["repository"], image["tag"], image["id"])] = image
            return {"docker": {"available": True, "error": None}, "images": [images[key] for key in sorted(images)]}
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, AttributeError) as error:
            return {"docker": {"available": False, "error": safe_log(str(error))}, "images": []}

    def status(self):
        with self.operation_lock:
            docker, snapshot = self.containers(all_deployments=True)
            groups = {}
            for container in snapshot:
                groups.setdefault((container["project"], container["workdir"]), []).append(container)
            deployment, deployments = self.deployment(), self.deployments()
            containers = []
            for entry in [*deployments, deployment]:
                entry["runtimeStatus"] = "UNKNOWN"
                if not docker["available"]:
                    continue
                try:
                    project = self.project(Path(entry["workdir"]))
                except (OSError, sqlite3.Error, ValueError) as error:
                    if entry is deployment:
                        docker = {"available": False, "error": safe_log(str(error))}
                    continue
                scoped = groups.get((project, entry["workdir"]), [])
                entry["runtimeStatus"] = deployment_status(scoped) if entry["exists"] or scoped else None
                entry["criblUrl"] = None
                for container in scoped:
                    port = 9420 if entry["setup"] == "edge" and container["service"] == "edge1" else 9000
                    accessible = container["service"] in {"leader", "stream", "stream2"} or (entry["setup"] == "edge" and container["service"] == "edge1")
                    match = re.search(rf"(?:^|, )127\.0\.0\.1:([0-9]+)->{port}/tcp(?:,|$)", container["ports"])
                    container["criblUrl"] = (f"http://127.0.0.1:{match[1]}" if accessible and match and container["state"] == "running" and 0 < int(match[1]) <= 65535 else None)
                    if container["criblUrl"] and (entry["criblUrl"] is None or container["service"] in {"leader", "stream"}):
                        entry["criblUrl"] = container["criblUrl"]
                if entry is deployment:
                    containers = scoped
            with self.lock:
                job = copy.deepcopy(self.job)
                exit_mode = self.exit_mode
            return {"instanceId": self.instance_id, "exitMode": exit_mode, "docker": docker, "deployment": deployment,
                    "deployments": deployments, "containers": containers, "criblUrl": deployment.get("criblUrl"), "job": job}

    def deployment_target(self, data):
        version = data.get("version")
        setup = data.get("setup", "cluster")
        features = selected_features(data.get("features"), setup)
        if not compatible(version, features, setup):
            raise ValueError("That version is not compatible with the selected setup and components.")
        if not isinstance(data.get("create", False), bool):
            raise ValueError("Choose whether to create a new deployment.")
        self.check_idle()
        if "currentWorkdir" in data:
            self.check_cleanup_target({"workdir": data["currentWorkdir"]})
        deployment = self.deployment()
        base = selected_workdir(data.get("workdir", str(self.workdir_base)))
        workdir = self.workdir
        if deployment["exists"] and not data.get("create"):
            if base != self.workdir_base:
                raise ValueError("The existing deployment keeps its directory. Clean it up before choosing a new directory.")
        else:
            suffix = "_" + version.replace(".", "")
            workdir = selected_workdir(str(base) if base.name.endswith(suffix) else str(base) + suffix)
            if base == workdir and len(base.name) > len(suffix):
                base = selected_workdir(str(base)[:-len(suffix)])
            if not data.get("create") and self.containers()[1]:
                raise ValueError("Deployment containers already exist. Reconnect to their deployment directory before creating a new lab.")
            deployment = self.deployment(workdir)
            if data.get("create") and deployment["exists"]:
                raise ValueError("That deployment directory already exists. Select it from the list or choose another base directory.")
            if deployment["incomplete"]:
                raise ValueError("The selected deployment directory already exists and is incomplete. Choose an unused directory or inspect its files before continuing.")
        if deployment["incomplete"]:
            raise ValueError(deployment["incomplete"])
        if deployment["exists"] and deployment["version"] != version:
            raise ValueError("The existing deployment has a different or unreadable version. Clean it up before choosing a new version.")
        if deployment["exists"] and deployment["setup"] != setup:
            raise ValueError("The existing deployment has a different setup. Clean it up before choosing a new setup.")
        if deployment["exists"] and "stack" not in deployment["features"]:
            raise ValueError("The deployment directory is incomplete. Inspect it and clean it up before deploying again.")
        if not compatible(version, selected_features(features + deployment["features"], setup), setup):
            raise ValueError("The selected components conflict with this deployment setup.")
        return version, setup, features, base, workdir, deployment

    def preview_deployment(self, data):
        with self.operation_lock:
            version, setup, features, base, workdir, deployment = self.deployment_target(data)
            if deployment["exists"]:
                raise ValueError("Select New deployment to review a separate version and directory.")
            try:
                _, offset = self.catalog.preview(str(workdir), version)
            except (OSError, sqlite3.Error) as error:
                raise ValueError("Could not check deployment ports. No deployment was started.") from error
            return {"version": version, "setup": setup, "workdir": str(workdir), "workdirBase": str(base),
                    "currentWorkdir": str(self.workdir), "portOffset": offset, "ports": deployment_ports(offset, setup, features)}

    def deploy(self, data):
        with self.operation_lock:
            version, setup, features, base, workdir, deployment = self.deployment_target(data)
            catalog = self.registry.versions(features, **({"setup": setup} if setup != "cluster" else {}))
            if version not in catalog["versions"]:
                raise ValueError("The selected version is not available for every component. Refresh versions and try again.")
            commands = [(feature, ["bash", str(ROOT / "script.sh"), feature, version]) for feature in features if feature not in deployment["features"]]
            if setup != "cluster":
                commands = [(feature, command + ([setup] if feature == "stack" else [])) for feature, command in commands]
            if not commands:
                raise ValueError("Every selected component is already configured.")
            if self.workdir.exists() and self.workdir != workdir:
                self.catalog.remember(str(self.workdir), str(self.workdir_base))
            if not deployment["exists"]:
                if "portOffset" in data and type(data["portOffset"]) is not int:
                    raise ValueError("Check deployment ports again before creating the deployment.")
                try:
                    self.catalog.reserve(str(workdir), version, expected_offset=data.get("portOffset"))
                except (OSError, sqlite3.Error) as error:
                    raise ValueError("Could not save the deployment directory or reserve host ports. No deployment was started.") from error
            self.remember_workdir(base, workdir)
            with self.lock:
                if self.stopping.is_set():
                    raise ValueError("The dashboard is shutting down.")
                if self.workdir != workdir:
                    self.exit_mode = "keep"
                self.workdir_base, self.workdir = base, workdir
            return self.start_job(commands)

    def action(self, data):
        action = data.get("action")
        if not isinstance(action, str) or action not in {"start", "stop", "restart", "delete", "delete-images"}:
            raise ValueError("Choose a supported deployment action.")
        destructive = action in {"delete", "delete-images"}
        container_id = data.get("containerId")
        if "containerId" in data:
            if not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{12,64}", container_id):
                raise ValueError("Choose a valid container identifier.")
            if destructive:
                raise ValueError("Individual containers support only start, stop and restart.")
        if destructive and data.get("confirmation") != "DELETE":
            raise ValueError("Type DELETE to confirm immediate removal of this deployment and its data.")
        with self.operation_lock:
            self.check_idle()
            self.check_cleanup_target(data)
            if destructive and selected_workdir(str(self.workdir)) != self.workdir:
                raise ValueError("The deployment directory now resolves to a different location. Inspect it before cleanup.")
            docker, containers = self.containers()
            if not docker["available"]:
                raise ValueError(docker["error"])
            if container_id is not None:
                containers = [container for container in containers if container["id"] == container_id]
                if not containers:
                    raise ValueError("The selected container is no longer available in this deployment. Refresh and try again.")
                if action != "stop" and containers[0]["service"] in ONE_SHOT_SERVICES:
                    raise ValueError("One-shot setup containers cannot be started or restarted.")
            if destructive or action == "stop":
                targets = containers if action == "stop" else [container for container in containers if container["state"] in {"running", "restarting", "paused"}]
                commands = self.stop_commands(targets)
                if destructive:
                    commands.append((action, ["bash", str(ROOT / "script.sh"), "cleanup"] + (["--images"] if action == "delete-images" else [])))
                if not commands:
                    raise ValueError("No deployment containers are available for this action.")
                return self.start_job(commands)
            targets = [container["id"] for container in containers if container["service"] not in ONE_SHOT_SERVICES]
            if not targets:
                raise ValueError("No deployment containers are available for this action.")
            if any(not re.fullmatch(r"[a-f0-9]{12,64}", target) for target in targets):
                raise ValueError("Docker returned an invalid container identifier.")
            commands = [(action, ["docker", action, *targets])]
            return self.start_job(commands)

    def check_idle(self):
        with self.lock:
            if self.stopping.is_set():
                raise ValueError("The dashboard is shutting down.")
            if self.job and self.job["status"] == "running":
                raise ValueError("A deployment action is already running.")

    def start_job(self, commands):
        with self.lock:
            if self.stopping.is_set():
                raise ValueError("The dashboard is shutting down.")
            self.job = {"id": secrets.token_hex(8), "status": "running", "phase": "queued", "feature": commands[0][0], "startedAt": now(), "finishedAt": None, "logs": [], "error": None}
            result = copy.deepcopy(self.job)
            self.worker = threading.Thread(target=self.run_job, args=(commands,), daemon=True)
            self.worker.start()
        return {"job": result}

    def append_log(self, line):
        line = safe_log(line)
        if not line:
            return
        with self.lock:
            logs = self.job["logs"]
            if not logs or logs[-1] != line:
                logs.append(line)
                del logs[:-200]
            if "Pulling " in line or "Pull complete" in line or "Downloading" in line:
                self.job["phase"] = "installing"
            elif "Starting" in line or "Creating" in line or "Deploying" in line:
                self.job["phase"] = "deploying"
            elif "Checking" in line or "Setting" in line or "Created" in line:
                self.job["phase"] = "configuring"

    def run_job(self, commands):
        failures = []
        try:
            for feature, command in commands:
                with self.lock:
                    if self.stopping.is_set():
                        raise RuntimeError("Dashboard exited; the deployment action was interrupted.")
                    self.job["feature"] = feature
                    self.job["phase"] = {"start": "starting", "unpause": "stopping", "stop": "stopping", "restart": "restarting", "delete": "cleaning", "delete-images": "cleaning"}.get(feature, "deploying")
                if feature in FEATURE_IDS and self.workdir.exists():
                    self.mark_incomplete(", ".join([*failures, feature]))
                self.append_log(f"Running {feature}…")
                environment = dict(os.environ, TERM="dumb", NO_COLOR="1", WORKDIR=str(self.workdir))
                with self.lock:
                    if self.stopping.is_set():
                        raise RuntimeError("Dashboard exited; the deployment action was interrupted.")
                    process = subprocess.Popen(command, cwd=ROOT, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                               stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1,
                                               start_new_session=True)
                    self.process = process
                try:
                    with process:
                        for line in iter(lambda: process.stdout.readline(4096), ""):
                            self.append_log(line)
                        if self.stopping.is_set():
                            raise RuntimeError("Dashboard exited; the deployment action was interrupted.")
                        # Still attempt a graceful stop if unpausing failed.
                        if process.wait() and feature != "unpause":
                            error = f"{feature} failed (exit {process.returncode}). Review the activity log and the deployment files before retrying."
                            if feature == "stack" or feature not in FEATURE_IDS:
                                raise RuntimeError(error)
                            failures.append(feature)
                            self.append_log(error + " Continuing with any remaining selected components.")
                finally:
                    with self.lock:
                        self.process = None
            error = None
            if failures:
                error = f"Deployment finished with failed components: {', '.join(failures)}. Review the activity log and deployment files before retrying."
                self.append_log(error)
            with self.lock:
                if self.stopping.is_set():
                    raise RuntimeError("Dashboard exited; the deployment action was interrupted.")
                if commands[-1][0] in FEATURE_IDS and self.workdir.exists():
                    if failures:
                        self.mark_incomplete(", ".join(failures))
                    else:
                        (self.workdir / ".dashboard-incomplete").unlink(missing_ok=True)
                self.job.update(status="failed" if failures else "succeeded", phase="failed" if failures else "completed", finishedAt=now(), error=error)
        except (OSError, RuntimeError) as error:
            if feature in FEATURE_IDS and self.workdir.exists():
                try:
                    self.mark_incomplete(", ".join(dict.fromkeys([*failures, feature])))
                except OSError as marker_error:
                    self.append_log(f"Could not save the incomplete deployment marker: {marker_error}")
            self.append_log(str(error))
            with self.lock:
                self.job.update(status="failed", phase="interrupted" if self.stopping.is_set() else "failed", finishedAt=now(), error=safe_log(str(error)))

    @staticmethod
    def stop_commands(containers):
        targets = [container["id"] for container in containers]
        if any(not re.fullmatch(r"[a-f0-9]{12,64}", target) for target in targets):
            raise ValueError("Docker returned an invalid container identifier.")
        paused = [container["id"] for container in containers if container["state"] == "paused"]
        commands = [("unpause", ["docker", "unpause", *paused])] if paused else []
        if targets:
            commands.append(("stop", ["docker", "stop", "--time", "10", *targets]))
        return commands

    def stop_containers(self):
        docker, containers = self.containers()
        if not docker["available"]:
            raise RuntimeError(docker["error"])
        try:
            commands = self.stop_commands([container for container in containers if container["state"] in {"running", "restarting", "paused"}])
        except ValueError as error:
            raise RuntimeError(str(error)) from error
        for feature, command in commands:
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=10 if feature == "unpause" else 30, check=False)
            except (OSError, subprocess.TimeoutExpired):
                if feature == "unpause":
                    continue  # Still attempt to stop every active container if unpause fails.
                raise
            if result.returncode and feature != "unpause":
                raise RuntimeError(safe_log(result.stderr) or "Docker could not stop all deployment containers.")

    def cleanup_deployment(self, remove_images=False):
        try:
            if selected_workdir(str(self.workdir)) != self.workdir:
                raise ValueError("The deployment directory now resolves to a different location.")
        except ValueError as error:
            raise RuntimeError(f"Refusing deployment cleanup: {error}") from error
        command = ["bash", str(ROOT / "script.sh"), "cleanup"]
        if remove_images:
            command.append("--images")
        timed_out = False
        with subprocess.Popen(command, cwd=ROOT, env=dict(os.environ, TERM="dumb", NO_COLOR="1", WORKDIR=str(self.workdir)),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, encoding="utf-8", errors="replace", start_new_session=True) as process:
            try:
                output, _ = process.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                output, _ = process.communicate()
        for line in output.splitlines():
            line = safe_log(line)
            if line:
                print(line, flush=True)
        if timed_out:
            raise RuntimeError("Deployment cleanup timed out and was interrupted. Review remaining resources before retrying.")
        if process.returncode:
            raise RuntimeError("Deployment cleanup failed. Review the output above for removed and remaining resources before retrying.")

    def shutdown(self):
        with self.lock:
            self.stopping.set()
            if self._shutdown_started:
                return
            self._shutdown_started = True
            process, worker = self.process, self.worker
            exit_mode = self.exit_mode
        success = True
        if process:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError as error:
                print(f"Could not interrupt the deployment action: {safe_log(str(error))}", file=sys.stderr, flush=True)
                success = False
        if worker:
            worker.join(timeout=5)
        if process:
            # The shell can exit before children that still hold its output pipe.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as error:
                print(f"Could not terminate the deployment action: {safe_log(str(error))}", file=sys.stderr, flush=True)
                success = False
        if worker and worker.is_alive():
            worker.join(timeout=5)
            if worker.is_alive():
                print("The deployment action did not finish shutting down.", file=sys.stderr, flush=True)
                success = False
        if exit_mode in {"delete", "delete-images"} and not success:
            print("Deployment cleanup skipped because its active action could not be stopped safely.", file=sys.stderr, flush=True)
            return False
        if exit_mode != "keep":
            try:
                self.stop_containers()
                if exit_mode == "stop":
                    print("Deployment containers stopped; files and data kept.", flush=True)
                else:
                    self.cleanup_deployment(remove_images=exit_mode == "delete-images")
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                print(f"Dashboard port released, but exit cleanup did not finish: {safe_log(str(error))}", file=sys.stderr, flush=True)
                return False
        return success

    def mark_incomplete(self, feature):
        private_write(
            self.workdir / ".dashboard-incomplete",
            f"Setup for {feature} is unfinished. Inspect the activity log and deployment files. To intentionally delete its data and rebuild, use Stop and delete in Monitor and wait for cleanup to finish.\n")


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CriblLocalDashboard"

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, format, *args):
        pass

    def respond(self, status, data, content_type="application/json; charset=utf-8"):
        body = json.dumps(data).encode() if content_type.startswith("application/json") else data
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def trusted_request(self, mutation=False):
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self.respond(403, {"error": "Use the local dashboard URL."})
            return False
        origin = self.headers.get("Origin")
        if (origin and origin != "http://" + host) or self.headers.get("Sec-Fetch-Site") == "cross-site":
            self.respond(403, {"error": "Cross-origin requests are not allowed."})
            return False
        if mutation and not secrets.compare_digest(self.headers.get("X-CSRF-Token", "").encode(), self.server.dashboard.csrf_token.encode()):
            self.respond(403, {"error": "Refresh this page before submitting an action."})
            return False
        return True

    def do_GET(self):
        if not self.trusted_request():
            return
        parsed = urllib.parse.urlsplit(self.path)
        dashboard = self.server.dashboard
        try:
            if parsed.path == "/api/config":
                self.respond(200, dashboard.config())
            elif parsed.path == "/api/status":
                self.respond(200, dashboard.status())
            elif parsed.path == "/api/images":
                self.respond(200, dashboard.images())
            elif parsed.path == "/api/versions":
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                setup = query.get("setup", ["cluster"])[0]
                features = selected_features(query.get("features", ["stack"])[0].split(","), setup)
                self.respond(200, dashboard.registry.versions(features, query.get("refresh") == ["1"], **({"setup": setup} if setup != "cluster" else {})))
            elif parsed.path in PRODUCT_LOGOS:
                content_type = "image/png" if parsed.path.endswith(".png") else "image/svg+xml"
                self.respond(200, (UI / parsed.path[1:]).read_bytes(), content_type)
            elif parsed.path in ARCHITECTURE_IMAGES:
                self.respond(200, ARCHITECTURE_IMAGES[parsed.path].read_bytes(), "image/png")
            elif parsed.path in {"/", "/index.html", "/ports", "/activity", "/images", "/app.js", "/styles.css"}:
                filename = "index.html" if parsed.path in {"/", "/ports", "/activity", "/images"} else parsed.path[1:]
                content_type = {"index.html": "text/html; charset=utf-8", "app.js": "text/javascript; charset=utf-8", "styles.css": "text/css; charset=utf-8"}[filename]
                self.respond(200, (UI / filename).read_bytes(), content_type)
            else:
                self.respond(404, {"error": "Not found."})
        except ValueError as error:
            self.respond(400, {"error": str(error)})
        except (OSError, sqlite3.Error):
            self.respond(500, {"error": "Unable to read dashboard files."})

    def do_POST(self):
        if not self.trusted_request(mutation=True):
            return
        try:
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("Chunked requests are not supported.")
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise ValueError("Send application/json.")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("Request body must be between 1 and 8192 bytes.")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Send a JSON object.")
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/deploy":
                result = self.server.dashboard.deploy(data)
            elif path == "/api/deploy-preview":
                self.respond(200, self.server.dashboard.preview_deployment(data))
                return
            elif path == "/api/select":
                self.respond(200, self.server.dashboard.select(data))
                return
            elif path == "/api/password":
                self.respond(200, self.server.dashboard.password(data))
                return
            elif path in {"/api/action", "/api/container-action"}:
                if path == "/api/container-action" and "containerId" not in data:
                    raise ValueError("Choose a container to control.")
                result = self.server.dashboard.action(data)
            elif path == "/api/settings":
                self.respond(200, self.server.dashboard.settings(data))
                return
            elif path == "/api/shutdown":
                with self.server.dashboard.lock:
                    if data.get("exitMode") != self.server.dashboard.exit_mode:
                        raise ValueError("The exit mode changed. Review the current exit setting before exiting.")
                    self.server.dashboard.check_cleanup_target(data)
                    self.server.dashboard.stopping.set()
                    exit_mode = self.server.dashboard.exit_mode
                try:
                    self.respond(202, {"stopping": True, "exitMode": exit_mode})
                finally:
                    self.server.request_shutdown()
                return
            else:
                self.respond(404, {"error": "Not found."})
                return
            self.respond(202, result)
        except (ValueError, UnicodeDecodeError) as error:
            self.respond(400, {"error": str(error)})
        except (OSError, sqlite3.Error):
            self.respond(500, {"error": "Unable to update the deployment catalog. No action was started."})


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    allow_reuse_port = False

    def __init__(self, port=8765, dashboard=None):
        self.dashboard = dashboard or Dashboard()
        self._shutdown_requested = False
        super().__init__(("127.0.0.1", port), Handler)

    def request_shutdown(self):
        if self._shutdown_requested:
            return
        self._shutdown_requested = True

        def stop():
            with self.dashboard.lock:
                self.dashboard.stopping.set()
            self.shutdown()

        # shutdown() must run outside serve_forever(), including in signal handlers.
        threading.Thread(target=stop, daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        server = Server(args.port)
    except (ValueError, sqlite3.Error) as error:
        parser.error(str(error))
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            parser.error(f"Port {args.port} is already in use. Open http://127.0.0.1:{args.port} and exit the existing dashboard, or choose another --port.")
        raise
    previous_handlers = {}
    try:
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                number = getattr(signal, name)
                previous_handlers[number] = signal.signal(number, lambda signum, frame: server.request_shutdown())
        print(f"Cribl dashboard: http://127.0.0.1:{args.port}", flush=True)
        print("Exit with Ctrl+C or the dashboard button. Exit behavior is selected in the dashboard; the default keeps containers running.", flush=True)
        server.serve_forever()
    finally:
        server.server_close()
        try:
            success = server.dashboard.shutdown()
        finally:
            for number, handler in previous_handlers.items():
                signal.signal(number, handler)
        print("Dashboard stopped; its listening port is released.", flush=True)
    if success is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
