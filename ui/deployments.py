#!/usr/bin/env python3
"""Remember local deployment paths and reserve their Compose names and host ports."""

import argparse
from contextlib import contextmanager, ExitStack
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys


BASE_PORTS = (9000, 9001, 9010, 9011, 9012, 9013, 9420, 9421, 9514, 8088)
OFFSETS = range(0, 56001, 100)
FIELDS = "workdir, workdirBase, project, port_offset"


def canonical_path(value):
    value = os.fspath(value)
    if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError("The deployment directory must be an absolute path.")
    path = Path(value).expanduser()
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("The deployment directory must be an absolute path, not a symbolic link.")
    return str(path.resolve())


def read_identity(workdir):
    """Read only deployment identity; credentials and live state stay in WORKDIR."""
    workdir = Path(canonical_path(workdir))
    env_file = workdir / ".env"
    marker = workdir / "PRODUCT"
    if marker.is_symlink() or env_file.is_symlink():
        raise ValueError("Deployment metadata must not be a symbolic link.")
    if any((workdir / name).exists() for name in (".env", "VERSION", "stack-compose.yml", "PRODUCT")):
        if not marker.is_file() or marker.read_text().strip() != "cribl":
            raise ValueError("This directory is not a Cribl lab. Choose a separate deployment directory.")
    try:
        lines = env_file.read_text().splitlines()
    except FileNotFoundError:
        return None
    values = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if separator and key in {"COMPOSE_PROJECT_NAME", "PORT_OFFSET"}:
            if key in values:
                raise ValueError(f"Duplicate deployment identity in {env_file}.")
            values[key] = value.strip()
    project = values.get("COMPOSE_PROJECT_NAME", "")
    offset = values.get("PORT_OFFSET", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project) or not re.fullmatch(r"[0-9]{1,5}", offset):
        raise ValueError(f"Invalid deployment identity in {env_file}.")
    offset = int(offset)
    if offset not in OFFSETS:
        raise ValueError(f"Invalid deployment port offset in {env_file}.")
    return project, offset


def ports_available(ports):
    try:
        with ExitStack() as sockets:
            for port in ports:
                connection = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                connection.bind(("0.0.0.0", port))
                if socket.has_ipv6:
                    try:
                        connection = sockets.enter_context(socket.socket(socket.AF_INET6, socket.SOCK_STREAM))
                        connection.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                        connection.bind(("::", port))
                    except OSError as error:
                        if error.errno not in {errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT}:
                            raise
        return True
    except OSError:
        return False


def docker_reservations():
    """Include stopped containers: their configured forwarding must remain available."""
    try:
        result = subprocess.run(["docker", "ps", "-a", "--format", "{{.ID}}"],
                                capture_output=True, text=True, timeout=10, check=False)
        if result.returncode:
            raise ValueError("Docker could not list existing deployments. Check Docker before creating another deployment.")
        identifiers = result.stdout.split()
        if not identifiers:
            return set(), set()
        result = subprocess.run(["docker", "inspect", "--format",
                                 '{{json .HostConfig.PortBindings}}\t{{json .NetworkSettings.Ports}}\t{{json .Config.Labels}}',
                                 *identifiers], capture_output=True, text=True, timeout=10, check=False)
        if result.returncode:
            raise ValueError("Docker could not inspect existing port forwarding. Check Docker before creating another deployment.")
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("Docker could not list existing deployments and port forwarding. Check Docker before creating another deployment.") from error
    try:
        lines = result.stdout.splitlines()
        if len(lines) != len(identifiers):
            raise ValueError("Incomplete container inspection")
        ports, legacy_paths = set(), set()
        for line in lines:
            configured, active, labels = [json.loads(value) or {} for value in line.split("\t")]
            for mappings in (configured, active):
                for bindings in mappings.values():
                    for binding in bindings or []:
                        if binding.get("HostPort"):
                            port = int(binding["HostPort"])
                            if not 0 <= port <= 65535:
                                raise ValueError("Invalid published port")
                            if port:
                                ports.add(port)
            if labels.get("com.docker.compose.project", "").startswith("cribl_") and labels.get("com.docker.compose.project.working_dir"):
                legacy_paths.add(labels["com.docker.compose.project.working_dir"])
        return ports, legacy_paths
    except (TypeError, AttributeError, ValueError) as error:
        raise ValueError("Docker returned invalid port forwarding information. Check Docker before creating another deployment.") from error


class Catalog:
    def __init__(self, path=None):
        self.home = Path.home() if path is None else None
        self.path = Path(path) if path is not None else Path.home() / ".config/cribl-deployment-lab/deployments.sqlite3"

    @contextmanager
    def connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.home is not None:
            self.path.parent.chmod(0o700)
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        database = sqlite3.connect(self.path, timeout=30)
        database.row_factory = sqlite3.Row
        try:
            if database.execute("PRAGMA user_version").fetchone()[0] == 0:
                database.execute("BEGIN IMMEDIATE")
                database.execute("""CREATE TABLE IF NOT EXISTS deployments (
                    workdir TEXT PRIMARY KEY,
                    workdirBase TEXT NOT NULL,
                    project TEXT UNIQUE,
                    port_offset INTEGER,
                    selected INTEGER NOT NULL DEFAULT 0 CHECK (selected IN (0, 1)),
                    CHECK ((project IS NULL) = (port_offset IS NULL))
                )""")
                # Older reservations have unknown ownership until verified from disk or Docker.
                if "initialized" not in {row["name"] for row in database.execute("PRAGMA table_info(deployments)")}:
                    database.execute("ALTER TABLE deployments ADD COLUMN initialized INTEGER CHECK (initialized IN (0, 1))")
                database.execute("CREATE UNIQUE INDEX IF NOT EXISTS selected_deployment ON deployments(selected) WHERE selected = 1")
                database.execute("PRAGMA user_version = 1")
                database.commit()
            yield database
            database.commit()
        except BaseException:
            database.rollback()
            raise
        finally:
            database.close()

    def list(self):
        with self.connection() as database:
            return [dict(row) for row in database.execute(f"SELECT {FIELDS} FROM deployments ORDER BY workdir")]

    def get_selected(self):
        with self.connection() as database:
            row = database.execute(f"SELECT {FIELDS} FROM deployments WHERE selected = 1").fetchone()
            return dict(row) if row else None

    def get(self, workdir):
        workdir = canonical_path(workdir)
        if not self.path.exists():
            return None
        with self.connection() as database:
            row = database.execute(f"SELECT {FIELDS}, initialized FROM deployments WHERE workdir = ?", (workdir,)).fetchone()
            return dict(row) if row else None

    def check_identity(self, database, workdir, project, offset):
        ports = {port + offset for port in BASE_PORTS}
        for row in database.execute("SELECT workdir, project, port_offset FROM deployments WHERE project IS NOT NULL AND workdir != ?", (workdir,)):
            if project == row["project"] or ports.intersection(port + row["port_offset"] for port in BASE_PORTS):
                raise ValueError(f"Deployment identity or ports conflict with {row['workdir']}. Keep the existing deployment identity unchanged.")

    def check_catalog_location(self, workdir):
        if self.path.resolve().is_relative_to(Path(workdir)):
            raise ValueError("The deployment directory must not contain the deployment catalog.")

    def remember_in(self, database, workdir, base=None):
        self.check_catalog_location(workdir)
        directory = Path(workdir)
        for registered in database.execute("SELECT workdir FROM deployments WHERE workdir != ?", (workdir,)):
            other = Path(registered["workdir"])
            if directory in other.parents or other in directory.parents:
                raise ValueError(f"Deployment directories must not contain one another: {workdir} and {other}.")
        row = database.execute(f"SELECT {FIELDS} FROM deployments WHERE workdir = ?", (workdir,)).fetchone()
        identity = read_identity(workdir)
        disk_initialized = 1 if identity is not None else None
        if row and row["project"] is not None:
            reserved = row["project"], row["port_offset"]
            if identity is not None and identity != reserved:
                raise ValueError(f"The deployment identity in {workdir} differs from its reservation. Inspect its .env file.")
            identity = reserved
        if identity is not None:
            self.check_identity(database, workdir, *identity)
        project, offset = identity or (None, None)
        base = base if base is not None else row["workdirBase"] if row else workdir
        database.execute("""INSERT INTO deployments (workdir, workdirBase, project, port_offset, initialized) VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(workdir) DO UPDATE SET workdirBase = excluded.workdirBase,
                                project = excluded.project, port_offset = excluded.port_offset,
                                initialized = COALESCE(excluded.initialized, deployments.initialized)""",
                         (workdir, base, project, offset, disk_initialized))
        return {"workdir": workdir, "workdirBase": base, "project": project, "port_offset": offset}

    def remember(self, workdir, base):
        workdir, base = canonical_path(workdir), canonical_path(base)
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            return self.remember_in(database, workdir, base)

    def select(self, workdir, base):
        workdir, base = canonical_path(workdir), canonical_path(base)
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            row = self.remember_in(database, workdir, base)
            database.execute("UPDATE deployments SET selected = 0 WHERE selected = 1")
            database.execute("UPDATE deployments SET selected = 1 WHERE workdir = ?", (workdir,))
            return row

    def preview(self, workdir, version):
        return self.reserve(workdir, version, preview=True)

    def reserve(self, workdir, version, expected_offset=None, *, preview=False):
        if not isinstance(version, str) or not re.fullmatch(r"[4-9]\.[0-9]{1,2}\.[0-9]{1,2}", version):
            raise ValueError("Choose a supported Cribl version before reserving deployment ports.")
        if expected_offset is not None and (type(expected_offset) is not int or expected_offset not in OFFSETS):
            raise ValueError("Check deployment ports again before creating the deployment.")
        workdir = canonical_path(workdir)
        with self.connection() as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                return self.reserve_in(database, workdir, version, expected_offset)
            finally:
                if preview:
                    database.rollback()

    def reserve_in(self, database, workdir, version, expected_offset):
        existing = database.execute("SELECT 1 FROM deployments WHERE workdir = ?", (workdir,)).fetchone()
        base = workdir.removesuffix("_" + version.replace(".", ""))
        row = self.remember_in(database, workdir, None if existing else base)
        if expected_offset is not None and row["port_offset"] is not None and row["port_offset"] != expected_offset:
            raise ValueError("The deployment ports have changed. Check ports again before creating the deployment.")
        if row["project"] is not None and read_identity(workdir) is not None:
            return row["project"], row["port_offset"]
        docker_ports = set()
        if self.home is not None:
            docker_ports, legacy_paths = docker_reservations()
            candidates = {}
            for value in legacy_paths:
                legacy_path = canonical_path(value)
                directory = Path(legacy_path)
                if (directory / "VERSION").is_file() and (directory / "stack-compose.yml").is_file():
                    legacy_version = (directory / "VERSION").read_text().strip()
                    if re.fullmatch(r"[4-9]\.[0-9]{1,2}\.[0-9]{1,2}", legacy_version):
                        candidates[legacy_path] = legacy_path.removesuffix("_" + legacy_version.replace(".", ""))
            for legacy_path, base in candidates.items():
                if read_identity(legacy_path) is not None:
                    legacy_path = canonical_path(legacy_path)
                    existing = database.execute("SELECT 1 FROM deployments WHERE workdir = ?", (legacy_path,)).fetchone()
                    self.remember_in(database, legacy_path, None if existing else base)
        reserved_ports = {port + other[0] for other in database.execute(
            "SELECT port_offset FROM deployments WHERE port_offset IS NOT NULL AND workdir != ?", (workdir,)) for port in BASE_PORTS}
        reserved_ports.update(docker_ports)
        required_offset = row["port_offset"] if row["port_offset"] is not None else expected_offset
        for offset in OFFSETS if required_offset is None else [required_offset]:
            ports = {port + offset for port in BASE_PORTS}
            if not ports.intersection(reserved_ports) and ports_available(ports):
                project = row["project"] or "cribl_" + version.replace(".", "") + "_" + hashlib.sha256(workdir.encode()).hexdigest()[:12]
                database.execute("""UPDATE deployments SET initialized = CASE WHEN project IS NULL THEN 0 ELSE initialized END,
                                    project = ?, port_offset = ? WHERE workdir = ?""", (project, offset, workdir))
                return project, offset
        if required_offset is not None:
            raise ValueError("The reviewed or reserved host ports are no longer available. Free those ports and check ports again before creating the deployment.")
        raise ValueError("No free port range is available for another deployment. Remove an unused deployment or free its host ports.")

    def mark_initialized(self, workdir, project, offset):
        with self.connection() as database:
            updated = database.execute("UPDATE deployments SET initialized = 1 WHERE workdir = ? AND project = ? AND port_offset = ?",
                                       (canonical_path(workdir), project, offset))
            if updated.rowcount != 1:
                raise ValueError("The deployment reservation changed. Check its directory and ports before continuing.")

    def forget(self, workdir, *, reservation_only=False):
        workdir = canonical_path(workdir)
        if not self.path.exists():
            return
        with self.connection() as database:
            if reservation_only:
                deleted = database.execute("DELETE FROM deployments WHERE workdir = ? AND initialized = 0", (workdir,))
                if deleted.rowcount != 1:
                    raise ValueError("The deployment reservation changed. Review the deployment before cleaning up.")
            else:
                database.execute("DELETE FROM deployments WHERE workdir = ?", (workdir,))

    def check_cleanup(self, workdir):
        workdir = canonical_path(workdir)
        self.check_catalog_location(workdir)
        if not self.path.exists():
            return
        with self.connection() as database:
            for row in database.execute("SELECT workdir FROM deployments WHERE workdir != ?", (workdir,)):
                if Path(workdir) in Path(row["workdir"]).parents:
                    raise ValueError(f"Cannot clean up {workdir}: it contains another saved deployment, {row['workdir']}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create-config")
    create.add_argument("workdir")
    create.add_argument("version")
    remove = actions.add_parser("remove")
    remove.add_argument("workdir")
    lookup = actions.add_parser("lookup")
    lookup.add_argument("workdir")
    cleanup = actions.add_parser("check-cleanup")
    cleanup.add_argument("workdir")
    args = parser.parse_args()
    try:
        catalog = Catalog()
        if args.action == "create-config":
            print(*catalog.reserve(args.workdir, args.version))
        elif args.action == "lookup":
            row = catalog.get(args.workdir)
            if row and row["project"] is not None:
                print(row["project"], row["port_offset"])
        elif args.action == "check-cleanup":
            catalog.check_cleanup(args.workdir)
        else:
            catalog.forget(args.workdir)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Could not update deployment catalog: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
