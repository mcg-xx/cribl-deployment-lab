#!/usr/bin/env python3
"""Generate the small, persistent Cribl Docker Compose lab topologies."""

import json
import re
import shlex


PRESETS = {
    "minimal": {"stream": "single"},
    "cluster": {"leader": "leader", "worker1": "worker", "worker2": "worker"},
    "scaled": {"leader": "leader", **{f"worker{i}": "worker" for i in range(1, 5)}},
    "edge": {"edge1": "edge"},
    "hybrid": {"leader": "leader", "worker1": "worker", "worker2": "worker",
               "edge1": "managed-edge", "edge2": "managed-edge"},
    "multi-instance": {"stream": "single", "stream2": "single"},
}
UI_PORTS = {"leader": 9000, "stream": 9000, "stream2": 9001,
            **{f"worker{i}": 9009 + i for i in range(1, 5)}, "edge1": 9420, "edge2": 9421}
DISTRIBUTED = {"cluster", "scaled", "hybrid"}


def validate_version(version):
    if not isinstance(version, str) or not re.fullmatch(r"[4-9]\.[0-9]{1,2}\.[0-9]{1,2}", version):
        raise ValueError("Choose a stable Cribl version such as 4.20.0 (major version 4–9).")
    return version


def bootstrap_command(mode, password):
    """Initialize only fresh volumes; subsequent UI configuration remains authoritative."""
    user = json.dumps({"username": "admin", "first": "Lab", "last": "Admin",
                       "roles": ["admin"], "disabled": False, "password": password})
    config = json.dumps({"api": {"host": "0.0.0.0", "port": 9420 if "edge" in mode else 9000},
                         "workers": {"count": 1, "minimum": 1, "memory": 1024}})
    directories = ["local/cribl"]
    if mode == "leader":
        directories += ["groups/default/local/cribl", "groups/default_fleet/local/cribl"]
    commands = ["set -eu", "umask 077", 'cd "$CRIBL_VOLUME_DIR"',
                "if [ ! -e .lab-initialized ]; then"]
    for directory in directories:
        node_config = config
        if "default_fleet" in directory:
            node_config = json.dumps({"api": {"host": "0.0.0.0", "port": 9420}})
        commands.extend([f"mkdir -p {directory}/auth",
                         f"printf '%s\\n' {shlex.quote(user)} > {directory}/auth/users.json",
                         f"printf '%s\\n' {shlex.quote(node_config)} > {directory}/cribl.yml"])
    commands.extend(["touch .lab-initialized", "fi"])
    # Compose consumes a dollar sign before the container shell sees it.
    return "; ".join(commands).replace("then;", "then").replace("$", "$$")


def service(name, mode, version, offset, password, token):
    edge = "edge" in mode
    port = 9420 if edge else 9000
    environment = {
        "CRIBL_DIST_MODE": mode,
        "CRIBL_VOLUME_DIR": "/opt/cribl/config-volume",
        "CRIBL_API_HOST": "0.0.0.0",
        "CRIBL_API_PORT": str(port),
        "CRIBL_BEFORE_START_CMD_1": bootstrap_command(mode, password),
    }
    if edge:
        environment["CRIBL_EDGE"] = "1"
    if mode in {"leader", "worker", "managed-edge"}:
        host = "0.0.0.0" if mode == "leader" else "leader"
        group = "?group=default_fleet" if edge else "?group=default" if mode == "worker" else ""
        environment["CRIBL_DIST_LEADER_URL"] = f"tcp://{token}@{host}:4200{group}"
    check = ("const h=require('http');const r=h.get('http://127.0.0.1:"
             + str(port) + "/api/v1/health',s=>{let b='';s.on('data',d=>b+=d);"
             "s.on('end',()=>{try{process.exit(s.statusCode===200&&JSON.parse(b).status==='healthy'?0:1)}"
             "catch(e){process.exit(1)}})});r.setTimeout(4000,()=>{r.destroy();process.exit(1)});"
             "r.on('error',()=>process.exit(1));")
    result = {
        "image": f"cribl/cribl:{version}", "hostname": name,
        "restart": "unless-stopped", "stop_grace_period": "30s", "init": True,
        "environment": environment,
        "ports": [{"target": port, "published": str(UI_PORTS[name] + offset),
                   "host_ip": "127.0.0.1", "protocol": "tcp"}],
        "volumes": [{"type": "volume", "source": f"{name}-data", "target": "/opt/cribl/config-volume"}],
        "healthcheck": {"test": ["CMD", "/opt/cribl/bin/cribl", "node", "-e", check],
                        "interval": "10s", "timeout": "6s", "retries": 30, "start_period": "30s"},
        "labels": {"io.cribl.lab.product": "cribl"},
    }
    if mode in {"worker", "managed-edge"}:
        result["depends_on"] = {"leader": {"condition": "service_healthy"}}
    return result


def build_compose(version, setup, offset, password, token, *, edge_only=False):
    validate_version(version)
    if setup not in PRESETS:
        raise ValueError("Choose a supported Cribl deployment setup.")
    if type(offset) is not int or offset not in range(0, 56001, 100):
        raise ValueError("Invalid deployment port offset.")
    if not isinstance(password, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", password):
        raise ValueError("Invalid generated administrator password.")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_]{16,128}", token):
        raise ValueError("Invalid Leader authentication token.")
    if edge_only and setup not in DISTRIBUTED:
        raise ValueError("Managed Edge nodes require a distributed Stream deployment.")
    modes = {"edge1": "managed-edge", "edge2": "managed-edge"} if edge_only else PRESETS[setup]
    services = {name: service(name, mode, version, offset, password, token) for name, mode in modes.items()}
    if not edge_only:
        receiver = "worker1" if setup in DISTRIBUTED else "edge1" if setup == "edge" else "stream"
        for port in (9514, 8088):
            services[receiver]["ports"].append({"target": port, "published": str(port + offset),
                                                "host_ip": "127.0.0.1", "protocol": "tcp"})
    return {"services": services, "volumes": {f"{name}-data": {} for name in modes}}
