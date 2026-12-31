#!/usr/bin/env python3
"""ROMForge: manage independently synced Android ROM workspaces."""

import argparse
import base64
from contextlib import closing, contextmanager, nullcontext
import ctypes
import errno
import fcntl
import filecmp
from fnmatch import fnmatchcase
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shlex
import signal
import shutil
import subprocess
import sqlite3
import stat
import struct
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
import tomllib
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from uuid import uuid4
import xml.etree.ElementTree as ET
import zipfile


class ForgeError(Exception):
    pass


def profile_id(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value):
        raise ForgeError("Profile ID must be 1–64 lowercase letters, digits, hyphens or underscores")
    return value


def relative_path(value):
    if not isinstance(value, str) or not value.isprintable() or "\\" in value or any(
        part in {"", ".", "..", ".repo", ".git"} for part in value.split("/")
    ):
        raise ForgeError(f"Unsafe relative path: {value!r}")
    return value


def positive_int(value):
    value = int(value)
    if value < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return value


PROJECT_REVISION_CHECK = ('test "$head" = "$(git rev-parse --verify "$REPO_LREV^{commit}")" || '
                          '{ echo "Revision mismatch: $REPO_PATH" >&2; exit 1; }; ')


def command_env():
    # In particular, never inherit Git redirection, Bash startup, or Android target variables.
    return ({key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "LANG", "SSH_AUTH_SOCK")
             if key in os.environ} | {"PATH": os.defpath + ":/usr/local/bin",
                                     "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})


def canonical_url(url):
    parsed = urlsplit(url)
    if parsed.scheme in {"https", "http", "file", "ssh"} and not (parsed.query or parsed.fragment):
        netloc = parsed.netloc if parsed.username else parsed.netloc.lower()
        return urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))
    return url


_BWRAP_OVERLAY = None


def avb_public_key(pem):
    """AVB public key blob for an RSA private key: byte-identical to `avbtool extract_public_key`."""
    try:
        out = subprocess.run(["openssl", "rsa", "-in", str(pem), "-modulus", "-noout"], capture_output=True,
                             text=True, check=True, env=command_env()).stdout
        modulus = int(out.strip().split("=", 1)[1], 16)
    except (OSError, subprocess.CalledProcessError, ValueError, IndexError) as exc:
        raise ForgeError(f"Cannot read RSA key {pem}") from exc
    bits = (modulus.bit_length() + 7) // 8 * 8
    word = 2 ** 32
    n0inv = word - pow(modulus % word, -1, word)
    rr = pow(2, bits * 2, modulus)
    return struct.pack("!II", bits, n0inv) + modulus.to_bytes(bits // 8, "big") + rr.to_bytes(bits // 8, "big")
AVBPUBKEY_SYNC = r"""if [[ -d vendor/lineage-priv/keys && -f external/avb/avbtool.py ]]; then
  for key in vendor/lineage-priv/keys/*.pem; do
    [[ -f "$key" && "$key" != *.x509.pem ]] || continue
    pub="${key%.pem}.avbpubkey"; fresh="$(mktemp)"
    if python3 external/avb/avbtool.py extract_public_key --key "$key" --output "$fresh" 2>/dev/null; then
      cmp -s "$fresh" "$pub" 2>/dev/null || { cp "$fresh" "$pub"; echo "romforge: wrote ${pub#vendor/lineage-priv/keys/}"; }
    fi
    rm -f "$fresh"
  done
fi"""


class Forge:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()

    def path(self, relative):
        path = self.root
        parts = Path(relative).parts
        if Path(relative).is_absolute() or ".." in parts:
            raise ForgeError(f"Unsafe managed path: {relative!r}")
        for part in parts:
            path /= part
            if path.is_symlink():
                raise ForgeError(f"Managed path must not be a symlink: {path}")
        return path

    def config(self):
        if os.path.lexists(self.root / ".romforge-inert-copy"):
            raise ForgeError("This root is a migration copy, not an active workspace")
        path = self.path("config.toml")
        if not path.is_file():
            raise ForgeError(f"Missing {path}; run init first")
        with path.open("rb") as stream:
            config = tomllib.load(stream)
        if type(config.get("schema_version")) is not int or config["schema_version"] != 1:
            raise ForgeError(f"Unsupported schema_version in {path}")
        return config

    def database(self, mode="ro"):
        path = self.path("state/romforge.sqlite3")
        if mode != "rwc" and not path.is_file():
            raise ForgeError(f"Missing {path}; run init first")
        return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)

    def init(self):
        self.root.mkdir(parents=True, exist_ok=True)
        config = self.path("config.toml")
        if not config.exists():
            with NamedTemporaryFile(dir=self.root, prefix=".config-", delete=False) as stream:
                pending = Path(stream.name)
                try:
                    stream.write(b"schema_version = 1\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                    try:
                        # Publish whole config without replacing an existing file.
                        os.link(pending, config)
                    except FileExistsError:
                        pass
                finally:
                    pending.unlink()
        self.config()
        for name in ("profiles", "storage", "storage/repositories", "storage/downloads",
                     "storage/ccache", "workspaces", "output", "releases", "manifests",
                     "snapshots", "logs", "state"):
            self.path(name).mkdir(exist_ok=True)
        with closing(self.database("rwc")) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS profiles (id TEXT PRIMARY KEY NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS active (slot INTEGER PRIMARY KEY CHECK(slot=1), id TEXT NOT NULL)")
        return {"root": str(self.root), "initialized": True}

    def profile_data(self, name):
        path = self.path(f"profiles/{profile_id(name)}.toml")
        if not path.is_file():
            raise ForgeError(f"Missing profile: {path}")
        with path.open("rb") as stream:
            try:
                data = tomllib.load(stream)
            except ValueError as exc:
                raise ForgeError(f"{path}: {exc}") from exc
        return path, data

    def profile(self, name, source=None):
        path, data = source if source is not None else self.profile_data(name)

        def required(section, key):
            table = data.get(section)
            value = table.get(key) if isinstance(table, dict) else None
            multiline = section == "build" and key.endswith("_command")
            if (not isinstance(value, str) or not value.strip()
                    or not (value.replace("\n", "").replace("\t", "") if multiline else value).isprintable()
                    or value.strip().startswith("REPLACE_WITH_")):
                raise ForgeError(f"{path}: set [{section}].{key} to a non-placeholder string")
            return value

        if required("rom", "id") != name:
            raise ForgeError(f"{path}: [rom].id must match the filename")
        manifest_url = required("manifest", "url")
        branch = required("manifest", "branch")
        if any(value.startswith("-") or value != value.strip() for value in (manifest_url, branch)):
            raise ForgeError(f"{path}: invalid manifest URL or branch")
        manifest_file = relative_path(data["manifest"].get("file", "default.xml"))
        sync = data.get("sync", {})
        if not isinstance(sync, dict) or type(sync.get("jobs", 1)) is not int or sync.get("jobs", 1) < 1:
            raise ForgeError(f"{path}: [sync].jobs must be a positive integer")
        sync_defaults = {"current_branch_only": True, "git_lfs": True, "force_sync": True, "tags": False,
                         "optimized_fetch": True}
        for key, default in sync_defaults.items():
            if type(sync.get(key, default)) is not bool:
                raise ForgeError(f"{path}: [sync].{key} must be boolean")
        build_configured = "build" in data
        if build_configured:
            for key in ("setup_command", "build_command", "variant", "product"):
                required("build", key)
            for key in ("environment", "release"):
                if key in data["build"]:
                    required("build", key)
        rom = data["rom"]
        return {"id": name, "name": required("rom", "name"),
                "android_version": required("rom", "android_version")
                if build_configured or "android_version" in rom else None,
                "manifest_url": manifest_url, "manifest_file": manifest_file,
                "branch": branch, "device": required("device", "codename"),
                # Default matches `repo sync -j$(nproc --all)`.
                "sync_jobs": sync.get("jobs", os.cpu_count() or 4),
                **{key: sync.get(key, default) for key, default in sync_defaults.items()},
                "variant": data["build"]["variant"] if build_configured else None,
                "build_configured": build_configured, "profile": str(path)}

    def build_settings(self, profile, data):
        if not profile["build_configured"]:
            raise ForgeError(f"No verified build recipe configured in {profile['profile']}")
        path = Path(profile["profile"])
        build = data.get("build")
        if not isinstance(build, dict):
            raise ForgeError(f"Missing [build] in {path}")
        for key in ("setup_command", "build_command", "product", "variant"):
            if (not isinstance(build.get(key), str) or not build[key].strip() or "\0" in build[key]
                    or build[key].strip().startswith("REPLACE_WITH_")):
                raise ForgeError(f"[build].{key} must be set in {path}")
        for key in ("product", "variant", "release", "keys"):
            if key in build:
                profile_id(build[key])
        for key in ("pre_build", "post_build"):
            if key in build and not isinstance(build[key], str):
                raise ForgeError(f"[build].{key} must be a shell string")
        if "environment" in build:
            relative_path(build["environment"])
        jobs = build.get("jobs", min(os.cpu_count() or 1, self.resource_jobs()))
        if type(jobs) is not int or jobs < 1:
            raise ForgeError("[build].jobs must be a positive integer")
        env = build.get("env", {})
        if not isinstance(env, dict) or not all(
            re.fullmatch(r"[A-Z_][A-Z_0-9]*", key) and isinstance(value, str) and "\0" not in value
            for key, value in env.items()
        ):
            raise ForgeError("[build.env] must map uppercase variable names to strings")
        reserved = {"HOME", "TMPDIR", "PATH", "BASH_ENV", "ENV", "OUT_DIR", "OUT_DIR_COMMON_BASE",
                    "USE_CCACHE", "CCACHE_DIR", "CCACHE_COMPILERCHECK", "CCACHE_SLOPPINESS"}
        if any(key in reserved or key.startswith(("TARGET_", "ANDROID_", "LD_", "GIT_", "ROMFORGE_", "CCACHE_"))
               for key in env):
            raise ForgeError("[build.env] attempts to override isolation or cache settings")
        cache = data.get("cache", {})
        if not isinstance(cache, dict) or any(type(cache.get(key, False)) is not bool for key in ("ccache", "downloads")):
            raise ForgeError("[cache].ccache and downloads must be booleans")
        if "artifacts" in build:
            if not isinstance(build["artifacts"], list) or not build["artifacts"]:
                raise ForgeError("[build].artifacts must list output-relative artifact paths")
            for item in build["artifacts"]:
                relative_path(item)
        self.build_flags(build)
        return build, env, cache, jobs

    def build_flags(self, build):
        """Extra make variables for the product makefile: config.toml [build.flags] for every ROM, overridden by
        the profile's [build.flags]. Values are written as NAME := value at the top of the product makefile."""
        config = self.config().get("build", {})
        merged = {}
        for origin, table in (("config.toml [build.flags]", config.get("flags", {}) if isinstance(config, dict) else {}),
                              ("profile [build.flags]", build.get("flags", {}))):
            if not isinstance(table, dict):
                raise ForgeError(f"{origin} must be a table of NAME = value")
            for key, value in table.items():
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                    raise ForgeError(f"{origin}: invalid make variable name {key!r}")
                if key in BUILD_FLAG_RESERVED:
                    raise ForgeError(f"{origin}: {key} is set by the build recipe, not a flag")
                if isinstance(value, bool):
                    value = "true" if value else "false"
                elif isinstance(value, (int, float)):
                    value = str(value)
                if not isinstance(value, str) or any(c in value for c in "\0\n\r"):
                    raise ForgeError(f"{origin}: {key} must be a single-line value")
                merged[key] = value
        return merged

    @staticmethod
    def resource_jobs():
        cpus = len(os.sched_getaffinity(0))
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return max(1, min(cpus, int(line.split()[1]) // (2 * 1024 * 1024)))
        return 1

    def list(self):
        self.config()
        with closing(self.database()) as db:
            names = [row[0] for row in db.execute("SELECT id FROM profiles ORDER BY id")]
        result = []
        for name in names:
            try:
                result.append(self.profile(name))
            except (ForgeError, OSError) as exc:
                result.append({"id": name, "error": str(exc)})
        return result

    def info(self, name):
        self.config()
        profile_id(name)
        with closing(self.database()) as db:
            self.require_registered(db, name)
        return self.profile(name)

    @staticmethod
    def require_registered(db, name):
        if not db.execute("SELECT 1 FROM profiles WHERE id = ?", (name,)).fetchone():
            raise ForgeError(f"Not registered: {name}")

    def add(self, name):
        self.config()
        profile = self.profile(name)
        with closing(self.database("rw")) as db, db:
            cursor = db.execute("INSERT INTO profiles VALUES (?) ON CONFLICT(id) DO NOTHING", (name,))
            if not cursor.rowcount:
                raise ForgeError(f"Already registered: {name}")
        return profile

    def remove(self, name, *, dry_run=False, yes=False):
        self.config()
        profile_id(name)
        if not dry_run and not yes:
            raise ForgeError("Pass --yes to unregister, or --dry-run to preview. No files are deleted.")
        if dry_run:
            with closing(self.database()) as db:
                self.require_registered(db, name)
                if self.active(db) == name:
                    raise ForgeError(f"Switch away from active profile {name} before removing it")
        else:
            with self.lock(), closing(self.database("rw")) as db, db:
                if self.active(db) == name:
                    raise ForgeError(f"Switch away from active profile {name} before removing it")
                if not db.execute("DELETE FROM profiles WHERE id = ?", (name,)).rowcount:
                    raise ForgeError(f"Not registered: {name}")
        return {"id": name, "unregistered": not dry_run, "dry_run": dry_run, "files_deleted": False}

    def status(self):
        profiles = self.list()
        with closing(self.database()) as db:
            active = self.active(db)
        return {"root": str(self.root), "registered": len(profiles),
                "invalid_profiles": [p["id"] for p in profiles if "error" in p], "active_profile": active,
                "workspace_mode": self.config().get("workspace_mode", "independent"),
                "workspace_transition_pending": self.transition().exists()}

    @staticmethod
    def active(db):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='active'").fetchone():
            return None
        row = db.execute("SELECT id FROM active WHERE slot=1").fetchone()
        return row[0] if row else None

    @contextmanager
    def lock(self):
        # ponytail: one lock for managed source mutations; split by workspace when parallel builds are supported.
        with self.path("state/.operation.lock").open("ab") as handle:
            yielding = False
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # A direct command (CLI/TUI, not a task) waits for background dedup/scan/compare instead of failing.
                yielding = os.environ.get("ROMFORGE_TASK_GUARD") is None and self.pause_background(handle)
                if not yielding:
                    raise ForgeError("Another ROMForge process holds the operation lock") from None
            try:
                yield handle.fileno()
            finally:
                if yielding:
                    self.end_yield()

    def yield_request_active(self):
        """True while a direct command asked background dedup/scan/compare to stay paused."""
        marker = self.path("state/.yield")
        try:
            pid = int(marker.read_text().strip())
            os.kill(pid, 0)
            return True
        except (OSError, ValueError):
            marker.unlink(missing_ok=True)
            return False

    def end_yield(self):
        marker = self.path("state/.yield")
        try:
            if int(marker.read_text().strip()) == os.getpid():
                marker.unlink()
        except (OSError, ValueError):
            pass

    def pause_background(self, handle, timeout=300):
        """Pause running dedup/scan/compare (they requeue and resume later) and take the operation lock."""
        supervisor = TaskSupervisor(self)
        with closing(supervisor.connection()) as db, db:
            paused = db.execute(f"""UPDATE tasks SET cancel=2, detail='Paused for a direct command; resumes afterwards'
                                WHERE state='running' AND cancel IN (0,2)
                                AND kind IN ({",".join("?" * len(PREEMPTIBLE_TASKS))})""", PREEMPTIBLE_TASKS).rowcount
        if not paused:
            return False  # a sync, build or other command holds it: those are not interrupted
        self.atomic_text(self.path("state/.yield"), str(os.getpid()))
        print("romforge: pausing background deduplication; it resumes afterwards", file=sys.stderr, flush=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                time.sleep(0.5)
        self.end_yield()
        return False

    @contextmanager
    def named_lock(self, name):
        with self.path(f"state/.{name}.lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ForgeError(f"Another ROMForge process holds the {name} lock") from exc
            yield lock.fileno()

    def run(self, argv, cwd, lock, log=None, input_file=None, usage_sample=None, env=None):
        guard = os.environ.get("ROMFORGE_TASK_GUARD")
        inherited = (lock, int(guard)) if guard is not None else (lock,)
        try:
            with subprocess.Popen(argv, cwd=cwd, env=command_env() | (env or {}), stdin=input_file or subprocess.DEVNULL,
                                  stdout=log if log is not None else subprocess.PIPE,
                                  stderr=log if log is not None else subprocess.PIPE,
                                  pass_fds=inherited, start_new_session=True) as process:
                try:
                    while True:
                        try:
                            output, errors = process.communicate(timeout=2 if usage_sample else None)
                            break
                        except subprocess.TimeoutExpired:
                            usage_sample()
                except (KeyboardInterrupt, SystemExit, OSError, ForgeError):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    raise
        except FileNotFoundError as exc:
            raise ForgeError(f"Could not run {argv[0]}: {exc}") from exc
        if process.returncode:
            subcommand = next((str(arg) for arg in argv[1:] if not str(arg).startswith("-") and "=" not in str(arg)), "")
            label = ("isolated build" if argv[0] == "bwrap" else f"{argv[0]} {subcommand}".strip()
                     if argv[0] in {"repo", "git"} else shlex.join(argv))
            if log is None:
                raise ForgeError(f"{label} exited {process.returncode}\n{os.fsdecode(output + errors).rstrip()}")
            raise ForgeError(failure_summary(label, process.returncode, log.name))
        return os.fsdecode(output) if output is not None else ""

    def git_objects(self, gitdir, workspace):
        if (gitdir / "commondir").exists():
            raise ForgeError(f"Unexpected linked Git worktree metadata: {gitdir}")
        location = gitdir / "objects"
        permitted = (workspace / ".repo", self.path("storage/repositories/objects"))
        pending = [Path(location)]
        seen = set()
        while pending:
            path = pending.pop().resolve()
            if path in seen:
                continue
            seen.add(path)
            if not any(path.is_relative_to(parent) for parent in permitted) or not path.is_dir():
                raise ForgeError(f"Missing or unmanaged Git object directory: {path}")
            alternates = path / "info/alternates"
            if alternates.is_symlink():
                raise ForgeError(f"Linked Git alternates file: {alternates}")
            if alternates.is_file():
                for line in alternates.read_text().splitlines():
                    if line:
                        pending.append(path / line)

    @staticmethod
    def git_checkout_location(checkout):
        dotgit = checkout / ".git"
        if dotgit.is_file() and not dotgit.is_symlink():
            pointer = dotgit.read_text().strip().removeprefix("gitdir: ")
            if not pointer or "\n" in pointer:
                raise ForgeError(f"Malformed Git directory pointer: {dotgit}")
            return (checkout / pointer).resolve()
        return dotgit.resolve()

    def workspace(self, name):
        profile_id(name)
        mode = self.config().get("workspace_mode", "independent")
        if mode == "single":
            return self.path("workspaces/active")
        if mode != "independent":
            raise ForgeError("workspace_mode must be 'independent' or 'single'")
        if name == "active":
            raise ForgeError("Profile ID 'active' is reserved for single-workspace mode")
        return self.path(f"workspaces/{name}")

    def single(self):
        return self.config().get("workspace_mode") == "single"

    def owner(self, workspace):
        path = workspace / ".repo/romforge-owner"
        if (workspace / ".repo").is_symlink() or path.is_symlink():
            raise ForgeError(f"Linked workspace ownership metadata: {path}")
        return profile_id(path.read_text().strip()) if path.is_file() else None

    def metadata(self, name):
        return self.path(f"manifests/{profile_id(name)}")

    def sync_plan(self, profile, jobs):
        init = ["repo", "init", "-u", profile["manifest_url"], "-b", profile["branch"],
                "-m", profile["manifest_file"], "--no-use-superproject", "--no-clone-bundle"]
        if profile["git_lfs"]:
            init.append("--git-lfs")
        settings = self.config().get("repo", {})
        if not isinstance(settings, dict):
            raise ForgeError("[repo] must be a TOML table")
        shared = settings.get("shared_objects", False)
        if type(shared) is not bool:
            raise ForgeError("[repo].shared_objects must be boolean")
        if shared:
            init.append(f"--reference={self.reference_root(profile['id'])}")
        for key in ("url", "revision"):
            if key in settings:
                value = settings[key]
                if not isinstance(value, str) or not value.isprintable() or not value.strip():
                    raise ForgeError(f"[repo].{key} must be a nonempty string")
                flag = "--repo-rev" if key == "revision" else "--repo-url"
                init.append(f"{flag}={value}")
        partial = settings.get("partial_clone", False)
        if type(partial) is not bool:
            raise ForgeError("[repo].partial_clone must be boolean")
        if partial:
            if shared or self.single():
                raise ForgeError("Partial clones cannot share managed alternates or use single-workspace mode")
            init += ["--partial-clone", "--clone-filter=blob:none"]
        # Mirrors `repo sync -c -jN --force-sync --no-clone-bundle --no-tags --optimized-fetch`, plus the flags
        # ROMForge needs for a reproducible checkout. ROMForge refuses dirty projects before this runs, so
        # --force-sync only replaces mismatched Git metadata (for example after a shared object-store change).
        sync = ["repo", "sync", "--fail-fast", "--detach", "--no-use-superproject", "--no-clone-bundle", "--no-manifest-update",
                f"--jobs={jobs or profile['sync_jobs']}"]
        if profile["current_branch_only"]:
            sync.append("--current-branch")
        if profile["force_sync"]:
            sync.append("--force-sync")
        if not profile["tags"]:
            sync.append("--no-tags")
        if profile["optimized_fetch"]:
            sync.append("--optimized-fetch")
        return init, sync

    def reference_root(self, name):
        return self.path(f"storage/repositories/references/{profile_id(name)}")

    def object_store(self, url):
        return self.path(f"storage/repositories/objects/{self.digest(canonical_url(url))}.git")

    def reference_plan(self, profile, manifest):
        root = ET.fromstring(manifest)
        remotes = {node.get("name"): node.get("fetch") for node in root.findall("remote")}
        default = root.find("default")
        plan = {}
        by_name = {}
        for project in root.findall("project"):
            name = relative_path(project.get("name"))
            path = project.get("path", name)
            remote = project.get("remote") or (default.get("remote") if default is not None else None)
            fetch = remotes.get(remote)
            if fetch is None:
                raise ForgeError(f"No fetch URL for {path}")
            base = urljoin(profile["manifest_url"], fetch)
            url = canonical_url(base.rstrip("/") + "/" + name)
            if name in by_name and by_name[name] != url:
                raise ForgeError(f"Conflicting Repo object identity for project name {name}")
            by_name[name] = url
            # ponytail: skip unfamiliar URL schemes and shallow projects; add sharing after verifying their Repo semantics.
            if urlsplit(base).scheme in {"https", "http", "file", "ssh"} and project.get("clone-depth") is None:
                plan[path] = (name, url)
        return plan

    def fork_siblings(self, name):
        """path -> fetch URLs that other synced ROMs use at the same checkout path (from verified sync records)."""
        siblings = {}
        for other in self.list():
            if other.get("id") == name or "error" in other:
                continue
            state_path = self.path(f"manifests/{other['id']}/sync.json")
            try:
                state = json.loads(state_path.read_text()) if state_path.is_file() else {}
            except ValueError:
                continue
            for path, (url, _) in state.get("projects", {}).items():
                siblings.setdefault(path, set()).add(canonical_url(url))
        return siblings

    @staticmethod
    def store_alternates(store):
        path = store / "objects/info/alternates"
        if path.is_symlink():
            raise ForgeError(f"Linked alternates file in shared store: {path}")
        return [(store / "objects" / line.strip()).resolve() for line in path.read_text().splitlines()
                if line.strip()] if path.is_file() else []

    def link_fork_store(self, url, others):
        """Let a fork's store borrow objects from the stores of other repositories at the same path.

        Objects are content-addressed, so borrowing can never mix data; stores are never pruned (gc.auto=0 is pinned
        in their own config too), and lines are only ever added. Cycles and chains deeper than two stores are refused.
        """
        store = self.object_store(url)
        if not store.exists():
            store.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "--quiet", "--bare", "--template=", str(store)], check=True,
                           capture_output=True, env=command_env())
        for key, value in (("gc.auto", "0"), ("gc.pruneExpire", "never"), ("maintenance.auto", "false")):
            subprocess.run(["git", "config", key, value], cwd=store, check=True, capture_output=True, env=command_env())
        current = self.store_alternates(store)
        own = (store / "objects").resolve()
        added = []
        for other in others:
            target = (other / "objects").resolve()
            if target == own or target in current or not target.is_dir():
                continue
            second = self.store_alternates(other)
            if own in second or any(own in self.store_alternates(p.parent) for p in second):
                continue  # would create a cycle
            if any(self.store_alternates(p.parent) for p in second):
                continue  # keep borrowing chains shallow (Git stops following alternates after a few levels)
            current.append(target)
            added.append(str(target))
        if added:
            (store / "objects/info").mkdir(parents=True, exist_ok=True)
            self.atomic_text(store / "objects/info/alternates", "".join(f"{path}\n" for path in current))
        return added

    def prepare_references(self, profile, plan):
        root = self.reference_root(profile["id"])
        root.mkdir(parents=True, exist_ok=True)
        # Forks: the same checkout path is served by a different repository in another ROM. Let this ROM's store
        # borrow from those stores so Repo's fetch only downloads the objects the fork really changed.
        siblings = self.fork_siblings(profile["id"])
        for path, (_, url) in plan.items():
            others = [self.object_store(u) for u in siblings.get(path, ()) if u != url]
            others = [store for store in others if (store / "objects").is_dir()]
            if others:
                self.link_fork_store(url, others)
        for name, url in set(plan.values()):
            alias = root / f"{name}.git"
            store = self.object_store(url)
            if alias.parent.resolve() != alias.parent:
                raise ForgeError(f"Linked reference directory: {alias.parent}")
            if alias.is_symlink():
                if alias.resolve() != store or not store.is_dir():
                    raise ForgeError(f"Incompatible or missing shared reference: {alias}")
                continue
            if alias.exists():
                raise ForgeError(f"Unmanaged reference: {alias}")
            if store.is_dir():
                alias.parent.mkdir(parents=True, exist_ok=True)
                alias.symlink_to(store, target_is_directory=True)

        # An old name must never reference another remote after an upstream change.
        expected = {n: self.object_store(url) for n, url in plan.values()}
        # With no checked-out projects yet (new profile, or a ROM moved to another branch and re-synced from
        # scratch), nothing borrows through these links, so links left by the previous manifest are dropped.
        fresh = not (self.workspace(profile["id"]) / ".repo/projects").exists()
        for alias in sorted(root.rglob("*.git"), reverse=True):
            name = str(alias.relative_to(root))[:-4]
            if name not in expected or alias.resolve() != expected[name]:
                if fresh and alias.is_symlink():
                    alias.unlink()
                    continue
                if name not in expected and alias.is_symlink():
                    # The manifest dropped this name (e.g. the project moved to a fork under a new name; its checkout
                    # was retired). The link still names its own store and Repo's old project-objects borrow through
                    # it, so it stays; it can never serve another remote because no current project uses the name.
                    continue
                raise ForgeError(f"Upstream changed the identity of shared reference {alias}; use a new profile")

    def seed_references(self, workspace, plan, projects, lock, log):
        from concurrent.futures import ThreadPoolExecutor
        groups = {}
        for path, (_, url) in sorted(plan.items()):
            actual, commit = projects[path]
            if not actual or canonical_url(actual) != url:
                raise ForgeError(f"Repo resolved a different fetch URL for {path}: {actual!r} != {url!r}")
            groups.setdefault(url, []).append((workspace / path, commit))

        def seed(url, entries):
            # Projects sharing a remote share one store; seed those serially to avoid ref-lock races.
            store = self.object_store(url)
            for checkout, commit in entries:
                if self.run(["git", "rev-parse", "--is-shallow-repository"], checkout, lock).strip() != "false":
                    continue
                if not store.exists():
                    store.parent.mkdir(exist_ok=True)
                    try:
                        self.run(["git", "init", "--bare", "--template=", str(store)], workspace, lock, log)
                    except ForgeError:
                        if not (store / "objects").is_dir():
                            raise
                if self.link_packs(checkout, workspace, store):
                    # Every object the checkout can reach is now linked into the store; record the ref directly
                    # instead of re-walking millions of objects.
                    self.run(["git", "update-ref", f"refs/romforge/{commit}", commit], store, lock, log)
                    continue
                # Fallback (other filesystem or borrowed objects elsewhere): a real fetch.
                # No --prune, no automatic maintenance and no ref rewrites: existing alternates retain their objects.
                self.run(["git", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "--no-tags",
                          "--no-write-fetch-head", str(checkout), f"{commit}:refs/romforge/{commit}"], store, lock, log,
                         usage_sample=lambda: self.require_space("sync", store))

        with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
            for future in [pool.submit(seed, url, entries) for url, entries in groups.items()]:
                future.result()

    def link_packs(self, checkout, workspace, store):
        """Hard-link a project's immutable pack files into its shared store (same filesystem: no copy, no space)."""
        gitdir = self.git_checkout_location(checkout)
        self.git_objects(gitdir, workspace)
        objects = (gitdir / "objects").resolve()
        # Only the project's own objects; anything reached through alternates already lives in a store.
        if not objects.is_relative_to(workspace / ".repo"):
            return False
        alternates = objects / "info/alternates"
        borrowed = [(objects / line).resolve() for line in alternates.read_text().splitlines() if line.strip()] \
            if alternates.is_file() else []
        # Complete only if every borrowed object also lives in this store.
        complete = all(path == (store / "objects").resolve() for path in borrowed)
        def link(part, destination):
            if not part.is_file() or part.is_symlink() or os.path.lexists(destination):
                return True
            try:
                os.link(part, destination)
            except FileExistsError:
                pass
            except OSError as exc:
                if exc.errno in {errno.EXDEV, errno.EPERM, errno.EMLINK}:
                    return False  # different filesystem or links refused; the fetch copies instead
                raise
            return True

        # Loose objects too: if any reachable object is missing, Git cannot skip the transfer and, with no refs
        # to negotiate against, repacks the whole history.
        for fanout in objects.iterdir():
            if len(fanout.name) == 2 and fanout.is_dir() and not fanout.is_symlink():
                (store / "objects" / fanout.name).mkdir(exist_ok=True)
                for loose in fanout.iterdir():
                    if not link(loose, store / "objects" / fanout.name / loose.name):
                        return False
        target = store / "objects/pack"
        target.mkdir(parents=True, exist_ok=True)
        for pack in sorted((objects / "pack").glob("pack-*.pack")):
            index = pack.with_suffix(".idx")
            if pack.is_symlink() or not index.is_file() or index.is_symlink():
                continue
            # Link the pack (and reverse index) before its index so Git never sees an index without data.
            for part in (pack, pack.with_suffix(".rev"), index):
                if not link(part, target / part.name):
                    return False
        return complete

    # Running tasks that never read ROM profiles, so editing a profile cannot change what they are doing.
    PROFILE_SAFE_TASKS = {"dedup", "scan", "compare", "overlap", "consolidate", "fsck"}

    @contextmanager
    def profile_lock(self, purpose="editing a ROM profile"):
        """Guard a profile edit: normally the operation lock, but storage maintenance holding it does not block."""
        with self.named_lock("profiles"):
            held = self.lock()
            try:
                held.__enter__()
            except ForgeError:
                held = None
                with closing(sqlite3.connect(self.path("state/romforge.sqlite3"))) as db:
                    running = [row[0] for row in db.execute("SELECT kind FROM tasks WHERE state='running'")]
                blocking = [kind for kind in running if kind not in self.PROFILE_SAFE_TASKS]
                if blocking or not running:
                    raise ForgeError(f"Wait for the running {blocking[0] if blocking else 'operation'} to finish "
                                     f"before {purpose}")
            try:
                yield
            finally:
                if held is not None:
                    held.__exit__(None, None, None)

    def reflink_capable(self, path):
        path.mkdir(parents=True, exist_ok=True)
        return DeduplicationManager(self).detect_capabilities(path)["filesystem"] in {"btrfs", "xfs"}

    def consolidate_packs(self, *, dry_run=False, progress=False):
        """Store every identical Git pack once: replace duplicate copies across ROMs and the shared store with hard links.

        Pack files are immutable and named after their contents; a copy is only replaced after its size, trailing
        checksum and complete index match byte for byte. Git never writes into an existing pack, and a later repack in
        one ROM only removes that ROM's link, so the other ROMs keep their data.
        """
        store_root = self.path("storage/repositories/objects")
        roots = [store_root] + [self.workspace(p["id"]) / ".repo/project-objects" for p in self.list() if "error" not in p]
        groups = {}
        for root in roots:
            if not root.is_dir():
                continue
            for pack in root.rglob("pack-*.pack"):
                if pack.parent.name != "pack" or pack.is_symlink() or not pack.with_suffix(".idx").is_file():
                    continue
                stat = pack.stat()
                groups.setdefault((pack.name, stat.st_size, stat.st_dev), []).append((pack, stat))

        def trailer(path):
            with path.open("rb") as stream:
                stream.seek(-32, os.SEEK_END)
                return stream.read()

        def replace(source, target):
            pending = target.with_name(f".romforge-link-{target.name}")
            pending.unlink(missing_ok=True)
            os.link(source, pending)
            os.replace(pending, target)

        result = {"packs": 0, "links": 0, "freed_bytes": 0, "skipped_mismatch": 0, "dry_run": dry_run}
        duplicated = [(key, copies) for key, copies in groups.items() if len({c[1].st_ino for c in copies}) > 1]
        for number, ((name, size, _), copies) in enumerate(sorted(duplicated, key=lambda g: -g[0][1]), 1):
            if progress:
                print(f"romforge: progress {number}/{len(duplicated)} {name} ({size / 2**30:.1f} GiB)",
                      file=sys.stderr, flush=True)
            # Keep the inode that already has the most links, preferring the shared store's copy.
            copies.sort(key=lambda c: (-c[1].st_nlink, not c[0].is_relative_to(store_root)))
            keep, kept = copies[0]
            index = keep.with_suffix(".idx").read_bytes()
            reverse = keep.with_suffix(".rev")
            signature = trailer(keep)
            replaced = {}
            for pack, stat in copies[1:]:
                if stat.st_ino == kept.st_ino:
                    continue
                if trailer(pack) != signature or pack.with_suffix(".idx").read_bytes() != index:
                    result["skipped_mismatch"] += 1
                    continue
                if not dry_run:
                    # Pack before index (and reverse index), mirroring the order Git itself relies on.
                    replace(keep, pack)
                    if reverse.is_file() and pack.with_suffix(".rev").is_file() \
                            and pack.with_suffix(".rev").read_bytes() == reverse.read_bytes():
                        replace(reverse, pack.with_suffix(".rev"))
                    replace(keep.with_suffix(".idx"), pack.with_suffix(".idx"))
                result["links"] += 1
                replaced.setdefault(stat.st_ino, [stat.st_nlink, 0])[1] += 1
            freed = sum(size for links, count in replaced.values() if count >= links)
            if replaced:
                result["packs"] += 1
                result["freed_bytes"] += freed
        return result

    @staticmethod
    def atomic_text(path, text):
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            pending = Path(stream.name)
            try:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
                pending.replace(path)
                directory = os.open(path.parent, os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                pending.unlink(missing_ok=True)

    def sync(self, name, *, jobs=None, dry_run=False):
        self.require_android_paths()
        profile = self.info(name)
        init, sync = self.sync_plan(profile, jobs)
        workspace = self.workspace(name)
        if dry_run:
            return {"id": name, "workspace": str(workspace), "init": init, "sync": sync, "dry_run": True}
        with self.lock() as lock:
            if self.single():
                return self.switch_single(name, lock, jobs=jobs, refresh=True)
            return self.sync_tree(name, workspace, jobs, lock)

    def require_space(self, purpose, path=None):
        threshold = self.config().get(f"min_{purpose}_free_bytes", 0)
        if type(threshold) is not int or threshold < 0:
            raise ForgeError(f"min_{purpose}_free_bytes must be a nonnegative integer")
        free = shutil.disk_usage(path or self.root).free
        if free < threshold:
            raise ForgeError(f"Insufficient storage for {purpose}: {free} bytes free, {threshold} bytes required")

    def sync_tree(self, name, workspace, jobs, lock, *, publish=True, pinned_state=None):
        self.require_android_paths()
        self.require_space("sync")
        profile = self.info(name)
        init, sync = self.sync_plan(profile, jobs)
        metadata = self.metadata(name)
        state_path = self.path(f"manifests/{name}/sync.json")
        old = {}
        if workspace.exists() and self.has_mount(workspace):
            raise ForgeError(f"Workspace contains mounted directories: {workspace}")
        if publish and state_path.exists() and not workspace.is_dir():
            raise ForgeError(f"Managed workspace missing: {workspace}")
        if state_path.exists() and workspace.exists() and any(workspace.iterdir()):
            old = json.loads(state_path.read_text())
            if old.get("status") == "syncing" and (workspace / ".repo").is_dir() and not (workspace / ".repo").is_symlink():
                # Repair interrupted Repo metadata first: Repo's own forall (used by the checks below) fails on it.
                self.repair_object_dirs(workspace)
            if old.get("init") != init:
                raise ForgeError(f"Manifest configuration changed for {name}; use a new profile to preserve this tree")
            if old.get("status") == "synced" and self.owner(workspace) != name:
                raise ForgeError(f"Workspace ownership marker does not match {name}: {workspace}")
            if (workspace / ".repo/manifest.xml").exists():
                manifest_tree = workspace / ".repo/manifests"
                if manifest_tree.resolve() != manifest_tree:
                    raise ForgeError(f"Linked manifest checkout: {manifest_tree}")
                if self.run(["git", "status", "--porcelain", "--untracked-files=all"], manifest_tree, lock).strip():
                    raise ForgeError(f"Dirty upstream manifest checkout: {manifest_tree}")
                found = self.check_projects(workspace, lock, expected=False, recovering=old.get("status") == "syncing")
                if old.get("status") == "synced":
                    prior_manifest = self.path(f"manifests/{name}/resolved.xml").read_text()
                    if self.digest(prior_manifest) != old.get("manifest_sha256"):
                        raise ForgeError(f"Pinned manifest changed since sync: {name}")
                    self.check_workspace_paths(workspace, prior_manifest, self.manifest_projects(prior_manifest))
                current_paths = None
                for path, (url, commit) in old.get("projects", {}).items():
                    checkout = workspace / relative_path(path)
                    if path not in found and checkout.exists():
                        if current_paths is None:
                            current_paths = self.manifest_projects(self.effective_manifest(workspace, lock))
                        if path in current_paths:
                            continue  # still in the manifest under another project/remote: retired after init
                        raise ForgeError(f"Local manifest removes {path}; preserve and move the checkout before resync")
                    if path in found and found[path][0] != url:
                        continue  # remote moved; the checkout is checked and retired after init
                    if path in found and found[path][1] != commit and found[path][2] != found[path][1]:
                        raise ForgeError(f"Local revision differs from prior sync: {checkout}")
        elif workspace.exists() and any(workspace.iterdir()):
            raise ForgeError(f"Refusing to adopt nonempty workspace: {workspace}")
        metadata.mkdir(exist_ok=True)
        workspace.mkdir(exist_ok=True)
        log_path = self.path(f"logs/{name}-sync-{uuid4().hex}.log")
        state = old | {"init": init, "status": "syncing", "log": str(log_path)}
        if publish:
            self.atomic_text(state_path, json.dumps(state))
        shared = any(arg.startswith("--reference=") for arg in init)
        with log_path.open("xb", buffering=0) as log:
            self.run(init, workspace, lock, log)
            upstream = self.effective_manifest(workspace, lock, local=False)
            local_inputs = self.install_local_manifests(name, workspace)
            effective = self.effective_manifest(workspace, lock)
            self.manifest_projects(effective)
            plan = self.reference_plan(profile, effective)
            if old:
                retired = []
                for path, (old_url, old_commit) in old.get("projects", {}).items():
                    if (workspace / path / ".git").exists() and path in plan and canonical_url(old_url) != plan[path][1]:
                        # The ROM moved this project to another remote (e.g. AOSP -> the ROM's fork). Its objects borrow
                        # from the old URL's shared store, so it cannot be reused: retire the clean checkout and let
                        # repo check the project out fresh from the new remote.
                        retired.append(self.retire_checkout(name, workspace, path, old_commit, lock))
                        log.write(f"romforge: {path} moved from {old_url} to {plan[path][1]}; old checkout kept at "
                                  f"{retired[-1]}\n".encode())
                if retired:
                    state["retired_checkouts"] = old.get("retired_checkouts", []) + retired
            if shared:
                self.prepare_references(profile, plan)
            # The selected manifest was already updated by init; do not load a different version mid-operation.
            self.run(sync, workspace, lock, log, usage_sample=lambda: self.require_space("sync", workspace))
        manifest = self.effective_manifest(workspace, lock)
        projects = self.check_projects(workspace, lock, manifest=manifest)
        if shared:
            with log_path.open("ab", buffering=0) as log:
                self.seed_references(workspace, plan, projects, lock, log)
        pinned = self.run(["repo", "manifest", "-r"], workspace, lock)
        if self.manifest_projects(pinned) != projects.keys():
            raise ForgeError("Pinned manifest projects differ from verified checkouts")
        owner_path = workspace / ".repo/romforge-owner"
        if owner_path.is_symlink():
            raise ForgeError(f"Linked workspace ownership marker: {owner_path}")
        self.atomic_text(owner_path, name + "\n")
        final = state | {"status": "synced", "projects": projects, "manifest_sha256": self.digest(pinned),
                         "local_manifests": local_inputs}
        if pinned_state is not None and (projects != pinned_state["projects"] or
                                         final["manifest_sha256"] != pinned_state["manifest_sha256"]):
            raise ForgeError(f"Upstream changed for {name}; use sync {name} to explicitly refresh it")
        result = {"id": name, "projects": len(projects), "log": str(log_path), "synced": True}
        if publish:
            self.publish_sync(name, final, pinned, upstream)
            return result
        return result, final, pinned, upstream

    def publish_sync(self, name, state, pinned, upstream):
        self.atomic_text(self.path(f"manifests/{name}/upstream.xml"), upstream)
        self.atomic_text(self.path(f"manifests/{name}/resolved.xml"), pinned)
        self.atomic_text(self.path(f"manifests/{name}/sync.json"), json.dumps(state))

    @staticmethod
    def digest(text):
        return hashlib.sha256(text.encode()).hexdigest()

    @staticmethod
    def manifest_projects(manifest):
        try:
            root = ET.fromstring(manifest)
        except ET.ParseError as exc:
            raise ForgeError(f"Invalid effective Repo manifest: {exc}") from exc
        if root.tag != "manifest" or any(root.iter("submanifest")) or root.findall("project/project"):
            raise ForgeError("Unsupported manifest layout: expected a single Repo client without nested project declarations")
        paths = set()
        for project in root.findall("project"):
            path = relative_path(project.get("path", project.get("name")))
            if path in paths:
                raise ForgeError(f"Duplicate project path: {path}")
            paths.add(path)
        if not paths:
            raise ForgeError("Repo manifest has no projects")
        return paths

    def effective_manifest(self, workspace, lock, *, local=True):
        repo = workspace / ".repo"
        if not repo.is_dir() or repo.is_symlink():
            raise ForgeError(f"Missing or linked Repo metadata: {repo}")
        return self.run(["repo", "manifest", *([] if local else ["--no-local-manifests"])], workspace, lock)

    def retire_checkout(self, name, workspace, path, commit, lock):
        """Move a clean checkout whose remote changed (and repo's per-path git dir) out of the workspace; never delete."""
        checkout = workspace / relative_path(path)
        gitdir = workspace / ".repo/projects" / f"{relative_path(path)}.git"
        if self.run(["git", "status", "--porcelain", "--untracked-files=all"], checkout, lock).strip():
            raise ForgeError(f"Remote changed at {path} and the checkout has local changes; commit or move them first")
        head = self.run(["git", "rev-parse", "HEAD"], checkout, lock).strip()
        if head != commit:
            raise ForgeError(f"Remote changed at {path} and the checkout is at {head[:12]}, not the synced "
                             f"{commit[:12]}; move it out of the workspace first")
        destination = self.path(f"storage/retired/{profile_id(name)}/{time.strftime('%Y%m%d-%H%M%S')}/{path}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise ForgeError(f"Retired checkout destination exists: {destination}")
        checkout.rename(destination)
        if gitdir.is_dir() and not gitdir.is_symlink():
            gitdir.rename(destination.with_name(destination.name + ".repo-gitdir"))
        return str(destination)

    def check_projects(self, workspace, lock, manifest=None, expected=True, recovering=False):
        manifest = manifest if manifest is not None else self.effective_manifest(workspace, lock)
        paths = self.manifest_projects(manifest)
        if (workspace / ".repo").is_symlink():
            raise ForgeError(f"Linked Repo metadata: {workspace}")
        for path in sorted(paths):
            checkout = workspace / path
            if checkout.resolve() != checkout:
                raise ForgeError(f"Symlink in checkout path: {checkout}")
            if (checkout / ".git").exists():
                gitdir = self.git_checkout_location(checkout)
                if not gitdir.is_dir() or not gitdir.is_relative_to(workspace / ".repo"):
                    raise ForgeError(f"Git metadata escapes workspace: {checkout}")
                if expected:
                    self.git_objects(gitdir, workspace)
                elif recovering:
                    self.recover_initial_index(checkout, gitdir, lock)
            elif expected:
                raise ForgeError(f"Missing Git checkout: {checkout}")
        # Repo supplies the resolved URL/revision so local includes and overrides are not reimplemented.
        probe = 'set -eu; '
        if not expected:
            probe += '[ -e .git ] || exit 0; '
        probe += ('head=$(git rev-parse --verify HEAD); '
                  'flags=$(git ls-files -v | LC_ALL=C sed -n "/^[a-zS] /p"); '
                  'test -z "$flags" || '
                  '{ echo "Unsupported Git index flags (assume-unchanged or skip-worktree): $REPO_PATH" >&2; exit 1; }; '
                  'status=$(git -c core.filemode=true -c core.fsmonitor=false -c core.ignoreStat=false -c core.trustctime=true -c core.checkStat=default '
                  'status --porcelain --untracked-files=all --ignored=matching --ignore-submodules=none); '
                  'test -z "$status" || '
                  '{ echo "Dirty checkout: $REPO_PATH" >&2; exit 1; }; ')
        if expected:
            probe += PROJECT_REVISION_CHECK
        probe += ('url=$(git config --get "remote.$REPO_REMOTE.url"); '
                  'test "$url" = "$REPO_PROJECT_FETCH_URL" || '
                  '{ echo "Remote mismatch: $REPO_PATH" >&2; exit 1; }; '
                  'branch=$(git symbolic-ref -q HEAD || :); '
                  'test -z "$branch" || { echo "Local branch checked out: $REPO_PATH ($branch)" >&2; exit 1; }; '
                  'printf "%s\\t%s\\t%s" "$REPO_PATH" "$REPO_PROJECT_FETCH_URL" "$head"; ')
        if not expected:
            if recovering:
                probe += ('want=$(git rev-parse --verify "$REPO_LREV^{commit}" 2>/dev/null || :); '
                          'printf "\\t%s" "$want"; ')
            else:
                probe += 'printf "\\t"; '
        probe += 'printf "\\n"'
        flags = [] if expected else ["--ignore-missing"]
        output = self.run(["repo", "forall", "-v", "-e", "-j1", *flags, "-c", probe], workspace, lock)
        projects = {}
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) == (3 if expected else 4) and parts[0] in paths and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", parts[2]):
                projects[parts[0]] = parts[1:]
            else:
                raise ForgeError(f"Unexpected Repo verification output: {line}")
        if expected and set(projects) != paths:
            raise ForgeError(f"Missing project checkouts: {', '.join(sorted(paths - projects.keys()))}")
        if expected:
            self.check_workspace_paths(workspace, manifest, paths)
        return projects

    @staticmethod
    def repair_object_dirs(workspace, log=None):
        """Repair Repo metadata left half-created by an interrupted run, without discarding any Git data.

        Valid repositories only get missing empty objects/info and objects/pack directories. A repository with no
        HEAD (Git does not recognise it, and Repo will not re-initialise an existing directory) is moved to
        .repo/romforge-quarantine only if it holds no objects, no refs and no checkout; otherwise sync stops.
        """
        note = ((lambda text: log.write(f"romforge: {text}\n".encode())) if log is not None else
                (lambda text: print(f"romforge: {text}", file=sys.stderr, flush=True)))
        quarantine = workspace / ".repo/romforge-quarantine" / time.strftime("%Y%m%d-%H%M%S")
        metadata = {"config", ".repo_config.json", "description", "FETCH_HEAD", "ORIG_HEAD"}

        def holds_data(gitdir):
            for directory, dirs, files in os.walk(gitdir):  # does not follow the objects/hooks symlinks
                relative = Path(directory).relative_to(gitdir)
                if relative.parts[:1] == ("hooks",):
                    continue
                for name in files:
                    item = relative / name
                    if str(item) in metadata or item == Path("objects/info/alternates"):
                        continue
                    return item
            return None

        for kind in ("projects", "project-objects"):
            base = workspace / ".repo" / kind
            if not base.is_dir() or base.is_symlink():
                continue
            for directory, dirs, _ in os.walk(base):
                if not directory.endswith(".git"):
                    continue
                dirs.clear()  # never descend into Git internals
                gitdir = Path(directory)
                if kind == "projects" and os.path.lexists(gitdir / "HEAD"):
                    checkout = workspace / str(gitdir.relative_to(base))[:-4]
                    packed = gitdir / "packed-refs"
                    local = any((gitdir / "refs/heads").rglob("*")) if (gitdir / "refs/heads").is_dir() else False
                    local = local or packed.is_file() and " refs/heads/" in packed.read_text(errors="replace")
                    local = local or os.path.lexists(gitdir / "logs/refs/stash") or os.path.lexists(gitdir / "refs/stash")
                    # Created but never checked out (sync died first): Repo's forall then fails on its unfetched
                    # branch. Only fetchable refs live here (objects are in project-objects), so start it over.
                    if not os.path.lexists(checkout) and not local:
                        destination = quarantine / kind / gitdir.relative_to(base)
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        gitdir.rename(destination)
                        note(f"quarantined never-checked-out Git directory {gitdir} -> {destination}")
                        continue
                if not os.path.lexists(gitdir / "HEAD"):
                    found = holds_data(gitdir)
                    checkout = workspace / str(gitdir.relative_to(base))[:-4] if kind == "projects" else None
                    if found is not None:
                        raise ForgeError(f"Damaged Git metadata still holds data; left untouched: {gitdir / found}")
                    if checkout is not None and checkout.exists() and (not checkout.is_dir() or any(checkout.iterdir())):
                        raise ForgeError(f"Damaged Git metadata has a checkout; left untouched: {gitdir}")
                    destination = quarantine / kind / gitdir.relative_to(base)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    gitdir.rename(destination)
                    note(f"quarantined empty, uninitialised Git directory {gitdir} -> {destination}")
                    continue
                objects = gitdir / "objects"
                if not objects.is_dir() or objects.is_symlink():
                    continue
                for name in ("info", "pack"):
                    if not os.path.lexists(objects / name):
                        (objects / name).mkdir()
                        note(f"recreated missing {objects / name}")

    def recover_initial_index(self, checkout, gitdir, lock):
        index, stale = gitdir / "index", gitdir / "index.lock"
        # Interrupted initial checkout: no index, and either no lock or an empty one left by the killed process.
        locked = os.path.lexists(stale)
        if os.path.lexists(index) or locked and (not stale.is_file() or stale.is_symlink() or stale.stat().st_size):
            return
        if not (gitdir / "HEAD").is_file() or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", (gitdir / "HEAD").read_text().strip()):
            return
        git = ["git", "-c", "core.filemode=true", "-c", "core.fsmonitor=false", "-c", "core.sparseCheckout=false"]
        with TemporaryDirectory(dir=self.path("state"), prefix="recover-index-") as temp:
            env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
            self.run([*git, "read-tree", "HEAD"], checkout, lock, env=env)
            changes = self.run([*git, "diff", "--no-ext-diff", "--name-status", "--no-renames", "-z"], checkout, lock, env=env)
            entries = changes.split("\0")[:-1]
            truncated = []
            for status, name in zip(entries[::2], entries[1::2], strict=True):
                if status == "D":
                    continue
                path = checkout / relative_path(name)
                if (status != "M" or path.resolve() != path or not path.is_file() or path.stat().st_size
                        or path.stat().st_nlink != 1):
                    raise ForgeError(f"Interrupted checkout contains local changes; left untouched: {path}")
                truncated.append((name, path))
            if self.run([*git, "ls-files", "--others", "-z"], checkout, lock, env=env):
                raise ForgeError(f"Interrupted checkout contains local changes; left untouched: {checkout}")
        if os.path.lexists(index) or os.path.lexists(stale) != locked or locked and (stale.is_symlink() or stale.stat().st_size):
            raise ForgeError(f"Git index changed during recovery: {checkout}")
        # Keep the interrupted lock as evidence; Repo normally uses this same read-tree on initial checkout.
        backup = gitdir / f"romforge-interrupted-{uuid4().hex}"
        backup.mkdir(mode=0o700)
        for name, path in truncated:
            dest = backup / "files" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest, follow_symlinks=False)
        if locked:
            stale.rename(backup / "index.lock")
        try:
            self.run([*git, "read-tree", "--reset", "-u", "HEAD"], checkout, lock)
        except BaseException:
            if locked and not os.path.lexists(index) and not os.path.lexists(stale):
                stale.touch(exist_ok=False)
            raise

    @staticmethod
    def check_workspace_paths(workspace, manifest, paths):
        generated = set()
        for project in ET.fromstring(manifest).findall("project"):
            path = project.get("path", project.get("name"))
            for directive in project:
                if directive.tag not in {"copyfile", "linkfile"}:
                    continue
                source = directive.get("src")
                if source == "." and directive.tag == "linkfile":
                    source = workspace / path
                else:
                    source = workspace / path / relative_path(source)
                dest_name = relative_path(directive.get("dest"))
                dest = workspace / dest_name
                if directive.tag == "linkfile" and any(character in str(source.relative_to(workspace / path)) for character in "*?["):
                    if not dest.is_dir() or dest.is_symlink() or dest.resolve() != dest:
                        raise ForgeError(f"Invalid wildcard link destination: {dest}")
                    sources = sorted(Path(match) for match in glob.glob(str(source)))
                    if not sources or {p.name for p in sources} != {p.name for p in dest.iterdir()} or len({p.name for p in sources}) != len(sources):
                        raise ForgeError(f"Wildcard manifest links differ from inputs: {dest}")
                    for match in sources:
                        link = dest / match.name
                        if not match.resolve().is_relative_to(workspace) or not link.is_symlink() or link.resolve() != match.resolve():
                            raise ForgeError(f"Incorrect wildcard manifest link: {link}")
                    if dest_name in generated:
                        raise ForgeError(f"Conflicting manifest destination: {dest}")
                    generated.add(dest_name)
                    continue
                if dest_name in generated or dest.parent.resolve() != dest.parent:
                    raise ForgeError(f"Conflicting manifest destination: {dest}")
                if not source.resolve().is_relative_to(workspace) or not source.exists():
                    raise ForgeError(f"Missing or external manifest source: {source}")
                if directive.tag == "linkfile":
                    if not dest.is_symlink() or dest.resolve() != source.resolve():
                        raise ForgeError(f"Incorrect manifest link: {dest}")
                elif (dest.is_symlink() or not source.is_file() or not dest.is_file()
                      or not filecmp.cmp(source, dest, shallow=False)):
                    raise ForgeError(f"Incorrect manifest copy: {dest}")
                generated.add(dest_name)

        allowed = {workspace / path for path in paths | generated}
        containers = {parent for path in allowed for parent in path.parents if parent.is_relative_to(workspace)}
        pending = [workspace]
        while pending:
            directory = pending.pop()
            for entry in directory.iterdir():
                if entry in allowed or entry == workspace / ".repo":
                    continue
                if entry in containers and entry.is_dir() and not entry.is_symlink():
                    pending.append(entry)
                else:
                    raise ForgeError(f"Unexpected workspace entry: {entry}")


        def walk_error(exc):
            raise exc

        # Scan each real tree, not Repo metadata.
        escaping = []
        for directory, dirs, files in os.walk(workspace, onerror=walk_error):
            if Path(directory) == workspace:
                dirs.remove(".repo")
            if ".git" in dirs:
                dirs.remove(".git")
            for name in dirs + files:
                if name == ".git":
                    continue
                entry = Path(directory) / name
                if entry.is_symlink() and not entry.resolve().is_relative_to(workspace):
                    escaping.append(entry)
        # Upstream trees contain absolute links meant for the device image (for example systemd units under
        # /etc). ROMForge never follows source links (dedup opens with O_NOFOLLOW, builds run sandboxed), so
        # committed links are allowed. Untracked ones, and anything reaching another ROM or ROMForge state, are not.
        forge_root = workspace.parent.parent
        projects = sorted((workspace / path for path in paths), key=lambda p: len(p.parts), reverse=True)
        by_project = {}
        for entry in escaping:
            if entry.resolve().is_relative_to(forge_root):
                raise ForgeError(f"Source link reaches another ROM or ROMForge data: {entry} -> {os.readlink(entry)}")
            owner = next((project for project in projects if entry.is_relative_to(project)), None)
            if owner is None:
                raise ForgeError(f"Source link escapes workspace: {entry}")
            by_project.setdefault(owner, []).append(entry)
        for owner, entries in by_project.items():
            relative = [str(entry.relative_to(owner)) for entry in entries]
            listed = subprocess.run(["git", "-C", str(owner), "ls-files", "-s", "-z", "--", *relative],
                                    capture_output=True, env=command_env())
            tracked = {record.split("\t", 1)[1]: record.split(" ", 1)[0]
                       for record in os.fsdecode(listed.stdout).split("\0") if "\t" in record}
            for entry, rel in zip(entries, relative):
                if listed.returncode or tracked.get(rel) != "120000":
                    raise ForgeError(f"Untracked source link escapes workspace: {entry} -> {os.readlink(entry)}")

    def sync_state(self, name, *, check_local_inputs=True):
        profile = self.info(name)
        init, _ = self.sync_plan(profile, None)
        state_path = self.path(f"manifests/{name}/sync.json")
        if not state_path.is_file():
            raise ForgeError(f"No completed sync for {name}; run sync first")
        state = json.loads(state_path.read_text())
        if state.get("status") != "synced" or state.get("init") != init:
            raise ForgeError(f"Incomplete or changed sync state for {name}; log: {state.get('log')}")
        if check_local_inputs and state.get("local_manifests", {}) != {
            key: self.digest(value) for key, value in self.local_manifest_inputs(name).items()
        }:
            raise ForgeError(f"Managed local manifests changed for {name}; run sync first")
        pinned = self.path(f"manifests/{name}/resolved.xml").read_text()
        if self.digest(pinned) != state["manifest_sha256"]:
            raise ForgeError(f"Pinned manifest changed since sync: {name}")
        return state

    def verify_locked(self, name, lock):
        if self.single() and self.transition().exists():
            raise ForgeError("A workspace transition needs recovery; run repair --dry-run")
        state = self.sync_state(name)
        workspace = self.workspace(name)
        if self.single() and self.owner(workspace) != name:
            raise ForgeError(f"Profile {name} is not materialized in the single workspace")
        return self.verify_tree(name, workspace, state, lock)

    def verify_tree(self, name, workspace, state, lock):
        if self.has_mount(workspace):
            raise ForgeError(f"Workspace contains mounted directories: {workspace}")
        if self.owner(workspace) != name:
            raise ForgeError(f"Workspace ownership marker does not match {name}: {workspace}")
        projects = self.check_projects(workspace, lock)
        if projects != state["projects"] or self.digest(self.run(["repo", "manifest", "-r"], workspace, lock)) != state["manifest_sha256"]:
            raise ForgeError(f"Workspace manifest or revisions changed since sync: {name}")
        return {"id": name, "workspace": str(workspace), "verified_projects": len(projects)}

    def verify(self, name):
        with self.lock() as lock:
            return self.verify_locked(name, lock)

    def sync_all(self, *, jobs=None, dry_run=False):
        return [self.sync(profile["id"], jobs=jobs, dry_run=dry_run) for profile in self.list()]

    def verify_all(self):
        with self.lock() as lock:
            profiles = self.list()
            if self.single():
                with closing(self.database()) as db:
                    active = self.active(db)
                return [self.verify_locked(p["id"], lock) if p["id"] == active else
                        {"id": p["id"], "verified": False, "reason": "not materialized"} for p in profiles]
            return [self.verify_locked(profile["id"], lock) for profile in profiles]

    def diff(self, left, right):
        with self.lock() as lock:
            if not self.single():
                self.verify_locked(left, lock)
                self.verify_locked(right, lock)
            a, b = (self.sync_state(name)["projects"] for name in (left, right))
        by_url = {}
        left_urls = {canonical_url(item[0]) for item in a.values()}
        for path, (url, commit) in b.items():
            by_url.setdefault(canonical_url(url), []).append((path, commit))
        return {"left": left, "right": right,
                "same_commit": [[path, other, commit] for path, (url, commit) in sorted(a.items())
                                for other, rev in sorted(by_url.get(canonical_url(url), [])) if rev == commit],
                "different_revision": [[path, other, commit, rev] for path, (url, commit) in sorted(a.items())
                                       for other, rev in sorted(by_url.get(canonical_url(url), [])) if rev != commit],
                "different_remote_at_same_path": [path for path in sorted(a.keys() & b.keys())
                                                   if a[path][0] != b[path][0]],
                "left_only_remote": sorted(path for path, (url, _) in a.items() if canonical_url(url) not in by_url),
                "right_only_remote": sorted(path for path, (url, _) in b.items()
                                            if canonical_url(url) not in left_urls)}

    def device_diff(self, left, right):
        def is_device(path):
            return path.split("/", 1)[0] in {"device", "kernel", "vendor", "hardware"}
        result = self.diff(left, right)
        for key in ("same_commit", "different_revision"):
            result[key] = [item for item in result[key] if is_device(item[0]) or is_device(item[1])]
        for key in ("different_remote_at_same_path", "left_only_remote", "right_only_remote"):
            result[key] = [path for path in result[key] if is_device(path)]
        return result

    def cherry_pick(self, source, target, project, commit, *, dry_run=False, yes=False):
        relative_path(project)
        if source == target or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            raise ForgeError("Supply distinct profiles and a full commit ID")
        if self.single():
            raise ForgeError("Device transfers require two independent materialized workspaces")
        if not dry_run and not yes:
            raise ForgeError("Pass --yes to create a review patch, or --dry-run to preview")
        if dry_run:
            self.info(source)
            self.info(target)
            return {"source": source, "target": target, "project": project, "commit": commit, "dry_run": True}
        with self.lock() as lock:
            for name in (source, target):
                self.verify_locked(name, lock)
                if project not in self.sync_state(name)["projects"]:
                    raise ForgeError(f"Project {project} is not in {name}")
            origin = self.workspace(source) / project
            destination = self.workspace(target) / project
            parents = self.run(["git", "rev-list", "--parents", "-n1", commit], origin, lock).split()
            if len(parents) != 2 or parents[0] != commit:
                raise ForgeError("Transfer requires a non-merge commit with one parent")
            self.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], origin, lock)
            patch_path = self.path(f"state/{source}-to-{target}-{commit}.patch")
            patch = self.run(["git", "format-patch", "-1", "--stdout", "--binary", commit], origin, lock)
            self.atomic_text(patch_path, patch)
            try:
                self.run(["git", "apply", "--check", str(patch_path)], destination, lock)
            except ForgeError as exc:
                raise ForgeError(f"Patch does not apply cleanly; workspace untouched; review {patch_path}\n{exc}") from exc
            # Do not commit a transfer into a manifest-pinned checkout; review and incorporate via a local manifest branch.
            return {"patch": str(patch_path), "applies_cleanly": True, "workspace_modified": False}

    def switch(self, name):
        profile_id(name)
        with self.lock() as lock, closing(self.database("rw")) as db, db:
            if self.single():
                return self.switch_single(name, lock)
            current = self.active(db)
            if current and current != name:
                self.verify_locked(current, lock)
            result = self.verify_locked(name, lock)
            self.set_active(db, name)
        return result | {"previous": current, "active_profile": name}

    @staticmethod
    def set_active(db, name):
        db.execute("CREATE TABLE IF NOT EXISTS active (slot INTEGER PRIMARY KEY CHECK(slot=1), id TEXT NOT NULL)")
        db.execute("INSERT INTO active VALUES (1, ?) ON CONFLICT(slot) DO UPDATE SET id=excluded.id", (name,))

    @staticmethod
    def exchange(left, right):
        # Linux renameat2 exchanges two directories atomically, including nonempty ones.
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        if rename(-100, os.fsencode(left), -100, os.fsencode(right), 2):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), f"{left} <-> {right}")

    def transition(self):
        return self.path("state/workspace-transition.json")

    def finish_transition(self, journal, lock):
        active = self.workspace(journal["target"])
        staging = self.path("workspaces/.staging")
        if journal["status"] == "prepared":
            # A UUID marker distinguishes a completed rename even when refreshing the same profile.
            marker = active / ".repo/romforge-transition"
            if marker.is_symlink():
                raise ForgeError(f"Linked transition marker: {marker}")
            already_swapped = marker.is_file() and marker.read_text() == journal["token"]
            candidate = active if already_swapped else staging
            if self.owner(candidate) != journal["target"]:
                raise ForgeError("Transition candidate ownership does not match the journal")
            self.verify_tree(journal["target"], candidate, journal["state"], lock)
            if not already_swapped:
                if not staging.is_dir() or (staging / ".repo/romforge-transition").read_text() != journal["token"]:
                    raise ForgeError("Cannot prove which staging tree belongs to the transition")
                if active.exists():
                    self.exchange(staging, active)
                else:
                    staging.rename(active)
            self.publish_sync(journal["target"], journal["state"], journal["pinned"], journal["upstream"])
            with closing(self.database("rw")) as db, db:
                self.set_active(db, journal["target"])
            journal = journal | {"status": "committed"}
            self.atomic_text(self.transition(), json.dumps(journal))
        if staging.exists():
            # Verified clean before the exchange; no user edits are accepted in a staging directory.
            if journal.get("previous") and self.owner(staging) == journal["previous"]:
                try:
                    old_workspace = self.sync_state(journal["previous"], check_local_inputs=False)
                    if journal["target"] != journal["previous"]:
                        self.verify_tree(journal["previous"], staging, old_workspace, lock)
                    else:
                        self.check_projects(staging, lock)
                except EXPECTED_ERRORS:
                    staging.rename(self.path(f"workspaces/.retained-{uuid4().hex}"))
                else:
                    if self.has_mount(staging):
                        raise ForgeError(f"Cannot retire staging with mounted children: {staging}")
                    shutil.rmtree(staging)
            else:
                staging.rename(self.path(f"workspaces/.retained-{uuid4().hex}"))
        self.transition().unlink()

    def switch_single(self, name, lock, *, jobs=None, refresh=False):
        self.info(name)
        if not self.config().get("repo", {}).get("shared_objects"):
            raise ForgeError("Single-workspace mode requires [repo].shared_objects = true")
        if self.transition().exists():
            raise ForgeError("A workspace transition needs recovery; run repair --dry-run")
        active = self.workspace(name)
        previous = self.owner(active)
        with closing(self.database()) as db:
            recorded = self.active(db)
        if recorded != previous or (active.exists() and previous is None):
            raise ForgeError("Single workspace ownership differs from active state; use a separate root for single mode")
        if previous:
            if name == previous and not refresh:
                return self.verify_locked(previous, lock) | {"previous": previous, "active_profile": name}
            self.verify_tree(previous, active, self.sync_state(previous, check_local_inputs=False), lock)
        staging = self.path("workspaces/.staging")
        if staging.exists():
            raise ForgeError("Interrupted staging needs recovery; run repair --dry-run")
        self.require_space("sync")
        baseline = None
        if not refresh and self.path(f"manifests/{name}/sync.json").exists():
            baseline = self.sync_state(name)
        journal = {"previous": previous, "target": name, "status": "staging", "token": uuid4().hex}
        self.atomic_text(self.transition(), json.dumps(journal))
        result, state, pinned, upstream = self.sync_tree(name, staging, jobs, lock, publish=False, pinned_state=baseline)
        self.atomic_text(staging / ".repo/romforge-transition", journal["token"])
        journal |= {"status": "prepared", "state": state, "pinned": pinned, "upstream": upstream}
        self.atomic_text(self.transition(), json.dumps(journal))
        self.finish_transition(journal, lock)
        return result | {"previous": previous, "active_profile": name}

    def repair(self, *, dry_run=False, yes=False):
        self.config()
        path = self.transition()
        if not path.exists():
            return {"action": None, "message": "No interrupted single-workspace transition"}
        journal = json.loads(path.read_text())
        action = "retain incomplete staging" if journal["status"] == "staging" else "finish validated transition"
        if dry_run:
            return {"action": action, "target": journal["target"], "dry_run": True}
        if not yes:
            raise ForgeError("Pass --yes to recover the workspace transition, or --dry-run to preview")
        with self.lock() as lock:
            journal = json.loads(path.read_text())
            staging = self.path("workspaces/.staging")
            if journal["status"] == "staging":
                # Keep interrupted trees for inspection rather than deleting unknown data.
                if staging.exists():
                    staging.rename(self.path(f"workspaces/.retained-{uuid4().hex}"))
                path.unlink()
            else:
                self.finish_transition(journal, lock)
        return {"action": action, "target": journal["target"], "recovered": True}

    def output(self, profile, build, env, cache):
        device = profile_id(profile["device"])
        branch = re.sub(r"[^a-zA-Z0-9_.-]", "-", profile["branch"])[:40].strip(".") or "branch"
        # Flags (e.g. WITH_GMS) build incrementally in the same out/; a new folder would mean a full rebuild.
        build = {key: value for key, value in build.items() if key not in {"clean_peak_additional_bytes", "flags"}}
        scope = self.digest(json.dumps([profile["manifest_url"], profile["branch"], profile["manifest_file"],
                                        profile["android_version"], build, env, cache], sort_keys=True))[:24]
        return self.path(f"output/{profile['id']}/{branch}-{scope}/{device}/{build['variant']}")

    @staticmethod
    def bwrap_overlay():
        """bubblewrap >= 0.10 with unprivileged overlayfs (Linux >= 5.11)."""
        global _BWRAP_OVERLAY
        if _BWRAP_OVERLAY is None:
            try:
                probe = subprocess.run(["bwrap", "--help"], capture_output=True, text=True, timeout=10)
                _BWRAP_OVERLAY = "--tmp-overlay" in probe.stdout + probe.stderr
            except (OSError, subprocess.SubprocessError):
                _BWRAP_OVERLAY = False
        return _BWRAP_OVERLAY

    def build_out(self, workspace, out):
        """Where the build sees its output directory: in-tree out/ when the overlay is available."""
        return workspace / "out" if self.bwrap_overlay() else out

    def signing_keys(self, profile, build):
        """ROMForge-managed signing keys: every ROM signs with keys/shared unless [build].keys names another set."""
        name = build.get("keys")
        path = self.path(f"keys/{name or 'shared'}")
        if path.is_symlink():
            raise ForgeError(f"Linked signing key directory: {path}")
        if name and not path.is_dir():
            raise ForgeError(f"[build].keys = {name!r} but {path} does not exist")
        return path if path.is_dir() else None

    def sync_avb_public_keys(self, keys, names=None):
        """Write <apex>.avbpubkey next to every private <apex>.pem in a ROMForge key folder when missing or stale."""
        written = []
        for pem in sorted(keys.glob("*.pem")):
            if pem.name.endswith(".x509.pem") or pem.is_symlink() or (names is not None and pem.name not in names):
                continue
            public = pem.with_suffix(".avbpubkey")
            try:
                blob = avb_public_key(pem)
            except ForgeError:
                continue  # not an RSA private key; Soong never pairs it with an avbpubkey
            if public.is_symlink():
                raise ForgeError(f"Linked public key in signing key folder: {public}")
            if not public.is_file() or public.read_bytes() != blob:
                public.write_bytes(blob)
                written.append(public.name)
        return written

    def repair_avb_mismatch(self, log_path, keys, out):
        """After apexer's "(pubkey) doesn't match with (key)", fix the public key Soong should use; True to retry."""
        with log_path.open("rb") as stream:
            stream.seek(max(0, log_path.stat().st_size - 1048576))
            tail = stream.read().decode(errors="replace")
        pems = {Path(key).name for _, key in re.findall(r"(\S+\.avbpubkey)\(pubkey\) doesn't match with (\S+\.pem)\(key\)", tail)
                if key.startswith("vendor/lineage-priv/keys/")}
        if not pems or keys is None:
            return False
        if not self.sync_avb_public_keys(keys, pems):
            # The keys were already right, so Soong analysed before they existed and kept the module-local AOSP
            # public key. Drop its cached analysis so it looks again.
            for ninja in (out / "soong").glob("build.*.ninja"):
                ninja.unlink()
        return True

    def sandbox(self, workspace, out, cache, keys=None, references=None):
        # Read system tools only. Do not mount the host root, home or sibling checkouts into the build.
        argv = ["bwrap", "--die-with-parent", "--unshare-user", "--unshare-pid", "--unshare-ipc",
                "--unshare-net", "--new-session", "--proc", "/proc", "--dev", "/dev",
                "--tmpfs", "/tmp", "--clearenv"]
        for path in ("/usr", "/bin", "/lib", "/lib64", "/etc"):
            if Path(path).exists():
                argv += ["--ro-bind", path, path]
        if self.bwrap_overlay():
            # Source setup scripts often generate files in the tree (vendorsetup.sh joining split APKs, etc.).
            # Writes land in a private tmpfs layer that disappears with the build: the checkout itself never changes,
            # stays clean for the next sync, and nothing leaks into another ROM or a later build.
            argv += ["--overlay-src", str(workspace), "--tmp-overlay", str(workspace)]
            # The ROM's own output directory appears as the standard in-tree out/. Siso (Android 16+) cannot load
            # its generated config from an OUT_DIR outside the source root, and in-tree out/ is what ROMs expect.
            argv += ["--bind", str(out), str(self.build_out(workspace, out))]
            if keys is not None:
                # Keys live outside the checkout (never synced over, never in another ROM's sandbox) and appear where
                # device trees include them: -include vendor/lineage-priv/keys/keys.mk
                if (workspace / "vendor/lineage-priv/keys").exists():
                    raise ForgeError("The checkout already provides vendor/lineage-priv/keys; remove keys/"
                                     f"{keys.name} or the synced key project")
                argv += ["--bind", str(keys), str(workspace / "vendor/lineage-priv/keys")]
        elif keys is not None:
            raise ForgeError("Mounting signing keys needs bubblewrap >= 0.10 (overlay support)")
        else:
            argv += ["--ro-bind", str(workspace), str(workspace), "--bind", str(out), str(out)]
        argv += ["--chdir", str(workspace)]
        for name in ("ccache", "downloads"):
            if cache.get(name, False):
                path = str(self.path(f"storage/{name}"))
                argv += ["--bind", path, path]
        if self.path("storage/repositories/objects").is_dir():
            path = str(self.path("storage/repositories/objects"))
            argv += ["--ro-bind", path, path]
        if references is not None and references.is_dir():
            # The checkout's objects/info/alternates name this ROM's reference symlinks (which point into the object
            # store above). Git inside the build (e.g. `repo manifest -r` for build-manifest.xml) needs them to resolve.
            # Only this ROM's references are visible, never another profile's.
            argv += ["--ro-bind", str(references), str(references)]
        return argv

    def live_log(self, name, logfile):
        self.info(name)
        if logfile not in [Path(path).name for path in self.logs(name)]:
            raise ForgeError("Log does not belong to this profile")
        path = self.path(f"logs/{logfile}")
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 65536))
            if stream.tell():
                stream.readline(65536)
            return {"path": str(path), "tail": os.fsdecode(stream.read(65536))}

    def require_android_paths(self):
        if any(character.isspace() for character in str(self.root)):
            raise ForgeError(f"Android build paths cannot contain whitespace: {self.root}; select a separate --root without spaces")

    def build(self, name, *, jobs=None, target=None, device=None, sync=False, clean=False, dedup_after=False):
        self.require_android_paths()
        self.info(name)
        source = self.profile_data(name)
        profile = self.profile(name, source)
        build, env, cache, default_jobs = self.build_settings(profile, source[1])
        if device is not None and device != profile["device"]:
            raise ForgeError("The requested device must match the configured and verified profile target")
        if sync:
            self.sync(name)
        with self.lock() as lock:
            if self.profile_data(name) != source:
                raise ForgeError("Profile changed between build planning and execution; retry")
            if target is not None:
                if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", target) or "{target}" not in build["build_command"]:
                    raise ForgeError("Target overrides require a safe target and {target} in [build].build_command")
            self.verify_locked(name, lock)
            out = self.output(profile, build, env, cache)
            config = self.config()
            storage_config = config.get("storage", {})
            dedup_config = storage_config.get("deduplication", {}) if isinstance(storage_config, dict) else None
            if not isinstance(dedup_config, dict):
                raise ForgeError("[storage.deduplication] must be a TOML table")
            floor = dedup_config.get("minimum_free_space_gb", 0)
            low_space = dedup_config.get("auto_on_low_space", False)
            if type(low_space) is not bool:
                raise ForgeError("auto_on_low_space must be boolean")
            peak = build.get("peak_additional_bytes", 0)
            fresh = clean or not out.is_dir() or not any(out.iterdir())
            clean_peak = build.get("clean_peak_additional_bytes", 0)
            absolute_floor = config.get("min_build_free_bytes", 0)
            if any(type(value) is not int or value < 0 for value in (floor, peak, clean_peak, absolute_floor)):
                raise ForgeError("Build space requirements must be nonnegative integers")
            historical = max((entry.get("observed_build_volume_growth_bytes", 0) for entry in self.history(name)
                              if entry.get("output") == str(out) and entry.get("result") == "success"
                              and entry.get("fresh_output") is fresh), default=0)
            if clean and out.exists() and not (clean_peak or historical):
                raise ForgeError("Set [build].clean_peak_additional_bytes before archiving an existing output for a clean build")
            peak = max(peak, historical, clean_peak if fresh else 0)
            volume = next(parent for parent in (out, *out.parents) if parent.is_dir())
            required = max(absolute_floor, floor * 10**9, peak)
            recovery = {}
            if shutil.disk_usage(volume).free < required and low_space:
                try:
                    recovery = DeduplicationManager(self).execute("apply", lock_fd=lock, volume=volume)
                except EXPECTED_ERRORS as exc:
                    recovery = {"error": str(exc)}
            free = shutil.disk_usage(volume).free
            if free < required:
                detail = f" Low-space dedup: {recovery.get('error') or recovery.get('reason') or 'completed; still insufficient'}." if recovery else ""
                raise ForgeError(f"Insufficient storage for build: {free} bytes free, {required} bytes required.{detail} "
                                 "Preview dedup apply --dry-run or storage gc --dry-run, then retry")
            if clean and out.exists():
                self.archive_output(name, out)
            result = self.build_locked(profile, build, env, cache, out, jobs or default_jobs, target, lock, fresh=fresh)
            if recovery:
                result["low_space_deduplication"] = recovery
        return result | self.post_dedup("auto_after_build", dedup_after) | self.post_upload(result.get("upload_staged"))

    def auto_dedup(self, enabled=None):
        """Report or switch the automatic dedup after builds. Rewrites one config.toml line; comments stay."""
        section = lambda config: config.get("storage", {}).get("deduplication", {})
        keys = ["auto_after_build"]
        DeduplicationManager(self)  # refuse to edit a section that is already invalid
        config = self.config()
        if enabled is not None:
            if not enabled and section(config).get("auto_after_queue"):
                keys.append("auto_after_queue")  # off means no automatic run after the foreground queue either
            path = self.path("config.toml")
            lines = path.read_text().splitlines()
            for key in keys:
                if section(config).get(key, False) is enabled:
                    continue
                value = str(enabled).lower()
                header = next((i for i, line in enumerate(lines)
                               if re.fullmatch(r"\s*\[\s*storage\s*\.\s*deduplication\s*\]\s*(#.*)?", line)), None)
                if header is None:
                    lines += ["", "[storage.deduplication]"]
                    header = len(lines) - 1
                end = next((i for i in range(header + 1, len(lines)) if re.match(r"\s*\[", lines[i])), len(lines))
                for i in range(header + 1, end):
                    if match := re.fullmatch(rf"(\s*{key}\s*=\s*)(?:true|false)(\s*(?:#.*)?)", lines[i]):
                        lines[i] = match[1] + value + match[2]
                        break
                else:
                    lines.insert(header + 1, f"{key} = {value}")
                config.setdefault("storage", {}).setdefault("deduplication", {})[key] = enabled
            text = "\n".join(lines) + "\n"
            try:
                valid = tomllib.loads(text) == config
            except tomllib.TOMLDecodeError:
                valid = False
            if not valid:
                raise ForgeError(f"Could not update {path} safely; set {' and '.join(keys)} under "
                                 "[storage.deduplication] by hand")
            if config != self.config():
                self.atomic_text(path, text)
        settings = section(config)
        return {"auto_after_build": settings.get("auto_after_build", False), "scope": settings.get("auto_scope", "outputs")}

    def post_dedup(self, setting, requested):
        try:
            manager = DeduplicationManager(self)
            if requested or manager.config.get(setting, False):
                scope = manager.config.get("auto_scope", "outputs")
                if scope not in {"all", "sources", "outputs"}:
                    raise ForgeError("[storage.deduplication].auto_scope must be all, sources or outputs")
                if os.environ.get("ROMFORGE_TASK_GUARD") is not None:
                    # Under the supervisor, deduplicate as its own task: it runs once this build has released the
                    # lock, and a later sync or build pauses it instead of waiting behind it.
                    return {"deduplication": TaskSupervisor(self).enqueue("dedup", None if scope == "all" else scope,
                                                                          start=False)}
                status = manager.execute("apply", scope=scope)
                return {"deduplication": status}
        except (*EXPECTED_ERRORS, KeyboardInterrupt) as exc:
            return {"deduplication_error": str(exc) or "Interrupted"}
        return {}

    def build_locked(self, profile, build, env, cache, out, jobs, target, lock, *, fresh):
        name = profile["id"]
        workspace = self.workspace(name)
        run_id = f"{name}-build-{uuid4().hex}"
        # Keep build-private home separate from the source and from every other output configuration.
        home = out / ".romforge-home"
        for path in (out, home):
            if path.is_symlink():
                raise ForgeError(f"Linked build directory: {path}")
            path.mkdir(parents=True, exist_ok=True)
        keys = self.signing_keys(profile, build)
        argv = self.sandbox(workspace, out, cache, keys, self.reference_root(name))
        seen = self.build_out(workspace, out)  # the output directory's path inside the sandbox
        env = env | {"PATH": command_env()["PATH"], "HOME": str(seen / home.relative_to(out)), "TMPDIR": "/tmp",
                     **({"OUT_DIR": str(out)} if seen == out else {}),
                     "ROMFORGE_JOBS": str(jobs), "ROMFORGE_DEVICE": profile["device"], "ROMFORGE_TARGET": target or "",
                     "ROMFORGE_VARIANT": build["variant"], "LANG": "C.UTF-8"}
        if cache.get("ccache"):
            env |= {"USE_CCACHE": "1", "CCACHE_DIR": str(self.path("storage/ccache")),
                    "CCACHE_COMPILERCHECK": "content", "CCACHE_SLOPPINESS": ""}
            if self.reflink_capable(self.path("storage/ccache")):
                # Cache hits become reflinks into out/ (shared extents, no copy). ccache can only clone uncompressed
                # entries; Btrfs compresses them transparently instead.
                env |= {"CCACHE_FILECLONE": "true", "CCACHE_NOCOMPRESS": "true"}
        if cache.get("downloads"):
            env["ROMFORGE_DOWNLOAD_CACHE"] = str(self.path("storage/downloads"))
        for key, value in env.items():
            argv += ["--setenv", key, value]
        # Vendor shell code (envsetup, lunch wrappers, ROM build functions) routinely uses `producer | head`, whose
        # producer dies of SIGPIPE (141). Under pipefail that aborts the build, so pipefail guards only ROMForge's checks.
        setup = ["set -e"]
        flags = self.build_flags(build)
        if flags and not self.bwrap_overlay():
            raise ForgeError("[build.flags] needs bubblewrap >= 0.10 (overlay) so the checkout itself is never edited")
        setup.append(flag_script(build["product"], flags))
        if build.get("environment"):
            script = workspace / build["environment"]
            if not script.is_file() or not script.resolve().is_relative_to(workspace):
                raise ForgeError(f"Missing or external environment script: {script}")
            setup.append(f"source {shlex.quote(str(script))}")
        setup.append(build["setup_command"])
        setup.append(build.get("pre_build", ""))
        setup.append("set -o pipefail")
        expected = {"OUT_DIR": str(out) if seen == out else "", "TARGET_PRODUCT": build["product"],
                    "TARGET_BUILD_VARIANT": build["variant"]}
        if "release" in build:
            expected["TARGET_RELEASE"] = build["release"]
        for key, value in expected.items():
            setup.append(f'[[ "${{{key}:-}}" == {shlex.quote(value)} ]] || {{ echo "Unexpected {key}" >&2; exit 65; }}')
        # Modern Android usually exposes TARGET_DEVICE through the build variable helper, not an exported variable.
        # Android 16+ ships get_build_var as a script in build/soong/bin (on PATH after lunch), not a shell function.
        setup.append('device=${TARGET_DEVICE:-}; if command -v get_build_var >/dev/null; then device=$(get_build_var TARGET_DEVICE); fi')
        setup.append(f'[[ "$device" == {shlex.quote(profile["device"])} ]] || {{ echo "Unexpected TARGET_DEVICE" >&2; exit 65; }}')
        setup.append('[[ -z "${OUT_DIR_COMMON_BASE:-}" ]] || { echo "Unexpected OUT_DIR_COMMON_BASE" >&2; exit 65; }')
        setup.append(f'[[ "$(pwd -P)" == {shlex.quote(str(workspace))} ]] || {{ echo "Unexpected build working directory" >&2; exit 65; }}')
        # Soong pairs each APEX key vendor/lineage-priv/keys/<apex>.pem with <apex>.avbpubkey and falls back to the
        # AOSP public key when it is missing ("avbpubkey doesn't match"). Derive missing or stale public keys first.
        setup.append(AVBPUBKEY_SYNC)
        build_command = build["build_command"].replace("{target}", shlex.quote(target or "")).replace("{jobs}", str(jobs))
        setup.append("set +o pipefail")
        command = "\n".join([*setup, build_command, build.get("post_build", "")])
        argv += ["--", "/bin/bash", "--noprofile", "--norc", "-c", command]
        log_path = self.path(f"logs/{run_id}.log")
        record_path = self.path(f"logs/{run_id}.json")
        pinned_path = self.path(f"logs/{run_id}.xml")
        self.atomic_text(pinned_path, self.path(f"manifests/{name}/resolved.xml").read_text())
        record = {"id": run_id, "profile": name, "device": profile["device"], "android_version": profile["android_version"],
                  "manifest": str(pinned_path), "manifest_sha256": self.digest(pinned_path.read_text()),
                   "output": str(out), "log": str(log_path), "started": time.time(), "result": "running",
                   "fresh_output": fresh, **({"build_flags": flags} if flags else {})}
        self.atomic_text(record_path, json.dumps(record))
        if keys is not None:
            # Soong takes <apex>.avbpubkey from the key folder only if it exists there; otherwise it pairs the AOSP
            # public key with our private key and apexer fails. Derive them before Soong analyses anything.
            record["avbpubkeys_written"] = self.sync_avb_public_keys(keys)
        initial_used = shutil.disk_usage(out).used
        peak_used = initial_used

        def sample_usage():
            nonlocal peak_used
            peak_used = max(peak_used, shutil.disk_usage(out).used)

        try:
            with log_path.open("xb", buffering=0) as log:
                try:
                    self.run(argv, workspace, lock, log, usage_sample=sample_usage)
                except ForgeError:
                    if not self.repair_avb_mismatch(log_path, keys, out):
                        raise
                    log.write(b"\nromforge: fixed APEX public keys in the signing key folder; retrying once\n")
                    record["avbpubkey_retry"] = True
                    self.run(argv, workspace, lock, log, usage_sample=sample_usage)
            sample_usage()
            record["observed_build_volume_growth_bytes"] = peak_used - initial_used
            record["volume_usage_sample_interval_seconds"] = 2
            self.verify_locked(name, lock)
            if keys is not None:
                record["signing_check"] = check_seinfo_signers(out, keys)
            if cache.get("ccache") and shutil.which("ccache", path=env["PATH"]):
                stats = subprocess.run(["ccache", "--show-stats"], cwd=out, capture_output=True, text=True,
                                       env=command_env() | {"CCACHE_DIR": env["CCACHE_DIR"]})
                if stats.returncode == 0:
                    record["ccache_statistics"] = stats.stdout
            if "artifacts" in build:
                record["release"] = self.release(profile, build, out, record, pinned_path)
            try:
                if self.upload_config()["remote"]:
                    record["upload_staged"] = self.stage_upload(profile, out, record)
            except (ForgeError, OSError) as exc:  # an upload problem never fails a finished build
                record["upload_error"] = str(exc)
        except (ForgeError, OSError, KeyboardInterrupt, SystemExit) as exc:
            self.atomic_text(record_path, json.dumps(record | {"result": "failed", "error": str(exc), "finished": time.time()}))
            raise
        finished = time.time()
        record |= {"result": "success", "finished": finished, "duration_seconds": finished - record["started"]}
        self.atomic_text(record_path, json.dumps(record))
        return record

    def release(self, profile, build, out, record, pinned):
        declared = build["artifacts"]
        if not isinstance(declared, list) or not declared or len(set(map(str, declared))) != len(declared):
            raise ForgeError("[build].artifacts must list distinct output-relative artifact paths")
        paths = [out / relative_path(path) for path in declared]
        reserved = {"manifest.xml", "build-info.json", "SHA256SUMS", "ota.json"}
        if len({p.name for p in paths}) != len(paths) or any(p.name in reserved for p in paths):
            raise ForgeError("Release artifact basenames must be distinct and cannot use release metadata names")
        for path in paths:
            if path.resolve() != path or not path.is_file() or path.stat().st_size == 0:
                raise ForgeError(f"Missing, empty or linked artifact: {path}")
            if path.stat().st_mtime < record["started"]:
                raise ForgeError(f"Artifact predates this build: {path}")
            if path.suffix.lower() == ".zip":
                self.check_ota_device(path, profile["device"])
                try:
                    with zipfile.ZipFile(path) as archive:
                        bad_entry = archive.testzip()
                        if bad_entry or not archive.infolist():
                            raise ForgeError(f"ZIP failed artifact validation: {path}: {bad_entry or 'empty archive'}")
                except (zipfile.BadZipFile, RuntimeError) as exc:
                    raise ForgeError(f"Invalid release ZIP {path}: {exc}") from exc
        parent = self.path(f"releases/{profile['id']}/{profile_id(profile['device'])}")
        parent.mkdir(parents=True, exist_ok=True)
        dest = parent / record["id"]
        stage = parent / f".{record['id']}"
        stage.mkdir()
        sums = {}
        for path in paths:
            copy = stage / path.name
            # GNU cp uses isolated CoW extents where supported and a regular copy elsewhere.
            self.run_host(["cp", "--reflink=auto", "--", str(path), str(copy)])
            with copy.open("rb") as stream:
                sums[copy.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        self.atomic_text(stage / "SHA256SUMS", "".join(f"{value}  {name}\n" for name, value in sums.items()))
        self.atomic_text(stage / "manifest.xml", pinned.read_text())
        finished = time.time()
        metadata = record | {"result": "success", "finished": finished, "checksums": sums,
                             "duration_seconds": finished - record["started"],
                             "rom_name": profile["name"], "signing_config": build.get("signing_id"),
                             "device": profile["device"]}
        kernels = {path: commit for path, (_, commit) in self.sync_state(profile["id"])["projects"].items()
                   if path.startswith("kernel/")}
        metadata["kernel_revisions"] = kernels
        self.atomic_text(stage / "build-info.json", json.dumps(metadata, indent=2))
        stage.rename(dest)
        record["release_checksums"] = sums
        return str(dest)

    def publish(self, name, build_id, *, yes=False, dry_run=False):
        profile = self.info(name)
        if not re.fullmatch(fr"{re.escape(name)}-build-[0-9a-f]{{32}}", build_id):
            raise ForgeError("Release ID does not match the selected profile")
        directory = self.path(f"releases/{name}/{profile_id(profile['device'])}/{build_id}")
        publish = self.config().get("sourceforge", {})
        if not isinstance(publish, dict):
            raise ForgeError("[sourceforge] must be a TOML table")
        project, user = publish.get("project", ""), publish.get("user", "")
        for value in (project, user):
            if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", value):
                raise ForgeError("Set [sourceforge].project and user before publishing")
        endpoint = f"{user}@frs.sourceforge.net:/home/frs/project/{project}/{name}/{profile['device']}/{build_id}/"
        args = ["rsync", "-rt", "--delay-updates", "--", str(directory) + "/", endpoint]
        if not directory.is_dir():
            raise ForgeError(f"Release directory missing: {directory}")
        if not dry_run and not yes:
            raise ForgeError("Publishing requires --yes or --dry-run")
        if dry_run:
            self.check_release(profile, build_id, directory)
            return {"command": args, "dry_run": True}
        with self.lock() as lock:
            self.check_release(profile, build_id, directory)
            return {"uploaded": str(directory), "destination": endpoint, "output": self.run(args, directory, lock)}

    def check_release(self, profile, build_id, directory):
        record = json.loads(self.path(f"logs/{build_id}.json").read_text())
        if record.get("result") != "success" or record.get("release") != str(directory):
            raise ForgeError("Only completed, recorded releases are eligible")
        paths = {path.name: path for path in directory.iterdir()}
        for path in paths.values():
            if not path.is_file() or path.is_symlink():
                raise ForgeError(f"Invalid release file: {path}")
        metadata = json.loads((directory / "build-info.json").read_text())
        pinned = (directory / "manifest.xml").read_text()
        if (record.get("manifest_sha256") != self.digest(pinned) or metadata.get("device") != profile["device"]
                or metadata.get("id") != build_id):
            raise ForgeError("Release identity or manifest integrity check failed")
        checksums = metadata["checksums"]
        if checksums != record.get("release_checksums"):
            raise ForgeError("Release checksums differ from the successful build record; rebuild before publishing")
        expected = set(checksums) | {"build-info.json", "manifest.xml", "SHA256SUMS"}
        if paths.keys() != expected:
            raise ForgeError("Unexpected or missing release files")
        if (directory / "SHA256SUMS").read_text() != "".join(f"{value}  {name}\n" for name, value in checksums.items()):
            raise ForgeError("Release checksum listings disagree")
        for name, checksum in checksums.items():
            with paths[name].open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                    raise ForgeError(f"Release checksum mismatch: {paths[name]}")
            if paths[name].suffix.lower() == ".zip":
                self.check_ota_device(paths[name], profile["device"])
        return record, metadata

    # ---- Cloud upload (rclone): every finished ROM zip goes to one folder, e.g. Google Drive ----
    def upload_config(self):
        section = self.config().get("upload", {})
        if not isinstance(section, dict):
            raise ForgeError("[upload] must be a TOML table")
        remote = section.get("remote", "")
        auto = section.get("auto_after_build", True)
        if (not isinstance(remote, str) or type(auto) is not bool
                or remote and not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_. -]*:[^\n\r]*", remote)):
            raise ForgeError('[upload] needs remote = "gdrive:ROMForge" (rclone remote:folder) or a Windows folder such as '
                             "'G:\\My Drive\\ROMs' (WSL), and auto_after_build = true|false")
        # A Windows folder (e.g. synced by Google Drive for desktop) is filled with robocopy through WSL interop.
        windows = bool(re.fullmatch(r"[A-Za-z]:\\[^\n\r]*", remote))
        return {"remote": remote, "auto_after_build": auto, "windows": windows}

    @staticmethod
    def rclone_binary():
        local = Path.home() / ".local/bin/rclone"
        return shutil.which("rclone", path=command_env()["PATH"]) or (str(local) if local.is_file() else None)

    def stage_upload(self, profile, out, record):
        """Reflink-copy this build's flashable zip(s) into uploads/pending/<build id>/ (no extra space on btrfs/XFS).

        The copy is independent of the output directory, so the next build can overwrite its zip while this one uploads.
        """
        product = out / "target" / "product" / profile["device"]
        staged = []
        for path in sorted(product.glob("*.zip")) if product.is_dir() else []:
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime < record["started"]:
                continue
            try:  # only flashable packages carry OTA metadata; target-files and image zips are skipped
                self.check_ota_device(path, profile["device"])
            except ForgeError:
                continue
            staged.append(self.add_upload(path, record["id"]))
        return staged

    def add_upload(self, path, batch=None):
        path = Path(path).expanduser()
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise ForgeError(f"Not a regular, non-empty file: {path}")
        if not re.fullmatch(r"[A-Za-z0-9_+.-][A-Za-z0-9_+. -]*", path.name):
            raise ForgeError(f"Unsupported file name for upload: {path.name}")
        folder = self.path(f"uploads/pending/{batch or 'manual-' + uuid4().hex[:12]}")
        folder.mkdir(parents=True, exist_ok=True)
        partial = folder / f".{path.name}.partial"
        self.run_host(["cp", "--reflink=auto", "--", str(path), str(partial)])
        partial.rename(folder / path.name)
        return path.name

    def pending_uploads(self):
        root = self.path("uploads/pending")
        return [file for folder in (sorted(root.iterdir()) if root.is_dir() else []) if folder.is_dir()
                for file in sorted(folder.iterdir()) if file.is_file() and not file.is_symlink() and not file.name.startswith(".")]

    def upload_status(self):
        config = self.upload_config()
        status_path = self.path("uploads/status.json")
        history = json.loads(status_path.read_text()) if status_path.is_file() else []
        return {"remote": config["remote"] or None, "auto_after_build": config["auto_after_build"], "windows": config["windows"],
                "rclone": self.rclone_binary(), "uploading": self.upload_running(),
                "pending": [{"file": f.name, "bytes": f.stat().st_size} for f in self.pending_uploads()],
                "recent": history[-10:]}

    def upload_running(self):
        path = self.path("state/.upload.lock")
        if not path.exists():
            return False
        with path.open("ab") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(guard, fcntl.LOCK_UN)
        return False

    def start_upload(self):
        """Upload in a detached process: it never holds the build lock, so syncs and builds keep running meanwhile."""
        if not self.pending_uploads():
            return {"started": False, "reason": "Nothing to upload"}
        log = self.path("logs/upload.log")
        script = Path(__file__).resolve()
        command = [sys.executable, str(script), "--root", str(self.root), "upload", "run"]
        # A build starts this from the worker's systemd service. A new session does not leave that service's cgroup, so
        # the upload was killed mid-copy as soon as the worker ran out of tasks. Give it a service of its own.
        runner = shutil.which("systemd-run", path=command_env()["PATH"])
        if runner:
            started = subprocess.run([runner, "--user", "--quiet", "--collect", f"--unit=romforge-upload-{uuid4().hex[:12]}",
                                      f"--working-directory={script.parent}", "-p", f"StandardOutput=append:{log}",
                                      "-p", f"StandardError=append:{log}", "--", *command],
                                     stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            if started.returncode == 0:
                return {"started": True, "pending": len(self.pending_uploads())}
        with log.open("ab") as stream:
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, start_new_session=True,
                             env={k: v for k, v in os.environ.items() if k != "ROMFORGE_TASK_GUARD"})
        return {"started": True, "pending": len(self.pending_uploads())}

    def post_upload(self, staged):
        try:
            if staged and self.upload_config()["auto_after_build"]:
                return {"upload": self.start_upload()}
        except (*EXPECTED_ERRORS, OSError) as exc:
            return {"upload_error": str(exc)}
        return {}

    @staticmethod
    def copy_to_windows(robocopy, file, folder):
        """Copy into a Windows folder with robocopy (restartable), then compare SHA-256 read back through Windows."""
        source = subprocess.run(["wslpath", "-w", str(file.parent)], capture_output=True, text=True, check=True).stdout.strip()
        windows = dict(stdin=subprocess.DEVNULL, cwd="/mnt/c")  # Windows tools need a Windows working directory
        # /IS /IT: an interrupted copy can already have the full size and date; without them robocopy may skip it.
        copied = subprocess.run([robocopy, source, folder.rstrip("\\"), file.name, "/Z", "/IS", "/IT", "/R:5", "/W:15", "/NP", "/NJH"], **windows)
        if copied.returncode >= 8:  # robocopy: 0-7 success (1 = copied), 8+ failure
            return copied
        with file.open("rb") as stream:
            expected = hashlib.file_digest(stream, "sha256").hexdigest()
        target = (folder + file.name).replace("'", "''")
        # Services (the systemd worker) do not inherit the Windows PATH entries WSL adds to login shells.
        powershell = (shutil.which("powershell.exe", path=os.environ.get("PATH", ""))
                      or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
        actual = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command",
                                 f"(Get-FileHash -Algorithm SHA256 -LiteralPath '{target}').Hash"],
                                capture_output=True, text=True, **windows).stdout.strip().lower()
        print(f"upload: sha256 {'matches' if actual == expected else f'MISMATCH ({actual or 'unreadable'})'}", flush=True)
        return subprocess.CompletedProcess(copied.args, 0 if actual == expected else 9)

    def upload_pending(self):
        config = self.upload_config()
        if not config["remote"]:
            raise ForgeError('Set [upload] remote = "gdrive:ROMForge" in config.toml first (README: Uploads)')
        windows = config["windows"]
        tool = (shutil.which("robocopy.exe", path=os.environ.get("PATH", "")) or "/mnt/c/Windows/System32/robocopy.exe"
                if windows else self.rclone_binary())
        if tool is None or windows and not Path(tool).is_file():
            raise ForgeError("robocopy.exe is not reachable (WSL interop)" if windows
                             else "rclone is not installed (README: Uploads)")
        remote = config["remote"].rstrip("\\") + "\\" if windows else (
            config["remote"] if config["remote"].endswith((":", "/")) else config["remote"] + "/")
        status_path = self.path("uploads/status.json")
        results = []
        try:
            with self.named_lock("upload"):
                failed = set()
                while todo := [f for f in self.pending_uploads() if f not in failed]:  # rescan: builds may add more
                    file = todo[0]
                    size = file.stat().st_size
                    print(f"upload: {file.name} ({size / 1024**3:.2f} GiB) -> {remote}", flush=True)
                    started = time.time()
                    if windows:
                        done = self.copy_to_windows(tool, file, remote)
                    else:
                        done = subprocess.run([tool, "copyto", "--retries", "5", "--low-level-retries", "20",
                                               "--stats", "60s", "--stats-one-line", "-v", "--", str(file), remote + file.name],
                                              stdin=subprocess.DEVNULL, env=command_env())
                    entry = {"file": file.name, "bytes": size, "destination": remote + file.name,
                             "finished": time.time(), "seconds": round(time.time() - started)}
                    if done.returncode:
                        failed.add(file)
                        entry |= {"result": "failed", "error": f"{'copy' if windows else 'rclone'} exit {done.returncode} (see logs/upload.log)"}
                    else:  # rclone verifies Drive's checksum; the Windows copy is hashed back before it counts
                        entry["result"] = "uploaded"
                        file.unlink()
                        if not any(file.parent.iterdir()):
                            file.parent.rmdir()
                    results.append(entry)
                    history = json.loads(status_path.read_text()) if status_path.is_file() else []
                    self.atomic_text(status_path, json.dumps((history + [entry])[-100:]))
                    print(f"upload: {entry['result']}: {file.name}", flush=True)
        except ForgeError as exc:
            if "upload lock" in str(exc):
                return {"uploaded": [], "note": "Another upload is already running; it picks up new files too"}
            raise
        if any(r["result"] == "failed" for r in results):
            raise ForgeError("Some uploads failed; they stay pending: "
                             + ", ".join(r["file"] for r in results if r["result"] == "failed"))
        return {"uploaded": [r["file"] for r in results]}

    @staticmethod
    def check_ota_device(path, device):
        try:
            with zipfile.ZipFile(path) as archive:
                entries = [item for item in archive.infolist() if item.filename == "META-INF/com/android/metadata"]
                if len(entries) != 1 or entries[0].file_size > 65536:
                    raise ForgeError(f"Missing or ambiguous Android OTA metadata: {path}")
                metadata = archive.read(entries[0]).decode("utf-8").splitlines()
        except (zipfile.BadZipFile, UnicodeError, RuntimeError) as exc:
            raise ForgeError(f"Invalid Android OTA metadata: {path}: {exc}") from exc
        targets = [line.removeprefix("pre-device=") for line in metadata if line.startswith("pre-device=")]
        if len(targets) != 1 or device not in targets[0].split("|"):
            raise ForgeError(f"OTA declares a different or ambiguous device (expected {device}): {path}")

    def ota(self, name, build_id, base_url):
        profile = self.info(name)
        if not re.fullmatch(fr"{re.escape(name)}-build-[0-9a-f]{{32}}", build_id):
            raise ForgeError("Release ID does not match the selected profile")
        url = urlsplit(base_url)
        if url.scheme != "https" or not url.hostname or url.query or url.fragment or url.username:
            raise ForgeError("OTA base URL must be an HTTPS directory URL")
        folder = self.path(f"releases/{name}/{profile_id(profile['device'])}/{build_id}")
        record, info = self.check_release(profile, build_id, folder)
        zips = [filename for filename in info["checksums"] if filename.endswith(".zip")]
        if len(zips) != 1:
            raise ForgeError("OTA metadata requires exactly one release ZIP")
        path = folder / zips[0]
        checksum = info["checksums"][path.name]
        return {"response": [{"datetime": int(record["finished"]), "filename": path.name, "id": checksum,
                              "size": path.stat().st_size, "url": base_url.rstrip("/") + "/" + quote(path.name),
                              "version": profile["android_version"], "romtype": "unofficial"}]}

    def archive_output(self, name, out):
        archive = self.path(f"output/.retained-{name}-{uuid4().hex}")
        out.rename(archive)
        return str(archive)

    def clean(self, name, *, yes=False, dry_run=False):
        self.info(name)
        source = self.profile_data(name)
        profile = self.profile(name, source)
        build, env, cache, _ = self.build_settings(profile, source[1])
        out = self.output(profile, build, env, cache)
        if dry_run:
            return {"output": str(out), "exists": out.exists(), "action": "archive", "dry_run": True}
        if not yes:
            raise ForgeError("Pass --yes to archive the current output, or --dry-run to preview")
        with self.lock():
            self.info(name)
            if self.profile_data(name) != source:
                raise ForgeError("Profile changed while planning cleanup; retry")
            return {"output": str(out), "archived": self.archive_output(name, out) if out.exists() else None}

    def logs(self, name):
        self.info(name)
        logs = self.path("logs")
        # IDs can contain '-'; match complete log basenames instead of profile prefixes.
        pattern = re.compile(fr"{re.escape(name)}-(sync|build)-[0-9a-f]{{32}}\.log")
        return [str(path) for path in sorted(logs.iterdir(), reverse=True) if pattern.fullmatch(path.name)]

    def queue_database(self):
        connection = self.database("rw")
        with connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS queue (
                id INTEGER PRIMARY KEY, profile TEXT NOT NULL, state TEXT NOT NULL, error TEXT)""")
            connection.execute("CREATE TABLE IF NOT EXISTS queue_control (stop INTEGER NOT NULL)")
            connection.execute("INSERT INTO queue_control SELECT 0 WHERE NOT EXISTS (SELECT 1 FROM queue_control)")
        return connection

    def queue(self, action, name=None, *, keep_going=False, retry=False, dedup_after_queue=False):
        self.config()
        with closing(self.queue_database()) as db:
            if action == "add":
                self.info(name)
                with db:
                    cursor = db.execute("INSERT INTO queue(profile,state) VALUES (?, 'pending')", (name,))
                return {"id": cursor.lastrowid, "profile": name, "state": "pending"}
            if action == "status":
                return [{"id": i, "profile": p, "state": s, "error": e}
                        for i, p, s, e in db.execute("SELECT * FROM queue ORDER BY id")]
            if action == "stop":
                with db:
                    db.execute("UPDATE queue_control SET stop=1")
                return {"stop_requested": True, "current_build_continues": True}
            with self.named_lock("queue"):
                with db:
                    db.execute("UPDATE queue SET state='interrupted' WHERE state='running'")
                    if retry:
                        db.execute("UPDATE queue SET state='pending', error=NULL WHERE state IN ('failed','interrupted')")
                    db.execute("UPDATE queue_control SET stop=0")
                results = []
                failures = []
                while not db.execute("SELECT stop FROM queue_control").fetchone()[0]:
                    item = db.execute("SELECT id, profile FROM queue WHERE state='pending' ORDER BY id LIMIT 1").fetchone()
                    if item is None:
                        break
                    job, profile = item
                    with db:
                        db.execute("UPDATE queue SET state='running' WHERE id=?", (job,))
                    try:
                        results.append(self.build(profile, sync=True))
                    except EXPECTED_ERRORS as exc:
                        with db:
                            db.execute("UPDATE queue SET state='failed', error=? WHERE id=?", (str(exc), job))
                        if not keep_going:
                            raise
                        failures.append(f"{profile}: {exc}")
                    else:
                        with db:
                            db.execute("UPDATE queue SET state='success' WHERE id=?", (job,))
                if failures:
                    raise ForgeError("Queue failures:\n" + "\n".join(failures))
                dedup = self.post_dedup("auto_after_queue", dedup_after_queue) if results else {}
                return {"builds": results, **dedup} if dedup else results

    def filesystem(self):
        return self.run_host(["findmnt", "-n", "-o", "FSTYPE", "-T", str(self.root)]).strip()

    def storage(self):
        paths = [self.path(path) for path in ("storage", "workspaces", "output", "snapshots", "releases")]
        # du counts allocated blocks, but not exclusive CoW extents. Do not present it as physical savings.
        allocated = self.run_host(["du", "--block-size=1", "--summarize", "--", *map(str, paths)])
        stats = shutil.disk_usage(self.root)
        return {"filesystem": self.filesystem(), "volume_used_bytes": stats.used, "volume_free_bytes": stats.free,
                "allocated_bytes_by_directory": {path: int(count) for count, path in
                                                 (line.split("\t", 1) for line in allocated.splitlines())},
                "extent_sharing_accounted_for": False}

    def reference_index(self):
        indices = {}
        for directory in self.path("manifests").iterdir():
            if directory.is_symlink() or not directory.is_dir():
                continue
            state = self.path(f"manifests/{directory.name}/sync.json")
            if not state.is_file():
                continue
            projects = json.loads(state.read_text()).get("projects", {})
            for url, commit in projects.values():
                store = self.object_store(url)
                if store.is_dir():
                    indices.setdefault(str(store), {}).setdefault(f"profile:{directory.name}", set()).add(commit)
        for path in self.path("snapshots").glob("*.xml"):
            if path.is_symlink() or not path.is_file():
                continue
            xml = ET.fromstring(path.read_text())
            remotes = {node.get("name"): node.get("fetch") for node in xml.findall("remote")}
            default = xml.find("default")
            for project in xml.findall("project"):
                remote = project.get("remote") or (default.get("remote") if default is not None else None)
                fetch = remotes.get(remote)
                commit = project.get("revision", "")
                if fetch and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
                    store = self.object_store(fetch.rstrip("/") + "/" + project.attrib["name"])
                    if store.is_dir():
                        indices.setdefault(str(store), {}).setdefault(f"snapshot:{path.stem}", set()).add(commit)
        return {store: {name: sorted(commits) for name, commits in profiles.items()}
                for store, profiles in indices.items()}

    def history(self, name):
        self.info(name)
        pattern = re.compile(fr"{re.escape(name)}-build-[0-9a-f]{{32}}\.json")
        entries = []
        for path in self.path("logs").iterdir():
            if pattern.fullmatch(path.name) and path.is_file() and not path.is_symlink():
                entries.append(json.loads(path.read_text()))
        return sorted(entries, key=lambda item: item["started"], reverse=True)

    def output_retention(self, name=None):
        storage = self.config().get("storage", {})
        policy = storage.get("output_retention", {}) if isinstance(storage, dict) else None
        if not isinstance(policy, dict):
            raise ForgeError("[storage.output_retention] must be a TOML table")
        keep = policy.get("keep_archives_per_profile", 0)
        days = policy.get("minimum_archive_age_days", 0)
        if any(type(value) is not int or value < 0 for value in (keep, days)):
            raise ForgeError("Output retention counts and days must be nonnegative integers")
        groups = {}
        if name is not None:
            self.info(name)
        for path in self.path("output").glob(".retained-*"):
            match = re.fullmatch(r"\.retained-([a-z0-9_-]+)-[0-9a-f]{32}", path.name)
            if match and (name is None or name == match[1]) and not path.is_symlink() and path.is_dir():
                groups.setdefault(match[1], []).append((path.stat().st_ctime, path))
        cutoff = time.time() - days * 86400
        return sorted(str(path) for group in groups.values() for age, path in sorted(group, reverse=True)[keep:] if age <= cutoff)

    def storage_action(self, action, *, dry_run=False, yes=False, name=None):
        self.config()
        if action == "analyse":
            data = self.storage()
            data["retained_outputs"] = [str(p) for p in self.path("output").glob(".retained-*")]
            data["retained_workspaces"] = [str(p) for p in self.path("workspaces").glob(".retained-*")]
            data["shared_repositories"] = sorted(p.name for p in self.path("storage/repositories/objects").glob("*.git"))
            data["recorded_references"] = self.reference_index()
            return data
        if not dry_run and not yes:
            raise ForgeError("Specify --dry-run to preview or --yes to apply")
        if action == "gc":
            # Never prune the object store. A ref outside this root could still need its objects.
            with (nullcontext() if dry_run else self.lock()):
                plan = self.output_retention(name)
                target = {"action": "delete expired archived outputs", "paths": plan, "git_objects_pruned": False}
                if dry_run:
                    return target | {"dry_run": True}
                for path in plan:
                    managed = self.path(f"output/{Path(path).name}")
                    if not managed.is_dir() or self.has_mount(managed):
                        raise ForgeError(f"Archived output is not a normal directory: {path}")
                for path in plan:
                    shutil.rmtree(path)
                return target
        return DeduplicationManager(self).execute("apply", dry_run=dry_run)

    @staticmethod
    def has_mount(directory, *, include_root=True):
        for entry in Path("/proc/self/mountinfo").read_text().splitlines():
            encoded = entry.split()[4]
            path = Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), encoded))
            if path.is_relative_to(directory) and (include_root or path != directory):
                return True
        return False

    def local_manifest(self, action, name, filename=None, source=None, *, yes=False, dry_run=False, exclude=None):
        profile = self.info(name)
        directory = self.path(f"manifests/{name}/local_manifests")
        if action == "list":
            return sorted(path.name for path in directory.glob("*.xml") if path.is_file() and not path.is_symlink())
        if action == "inspect":
            # Bootstrap Repo and resolve includes without fetching any project checkouts.
            with self.lock() as lock, TemporaryDirectory(dir=self.path("state"), prefix="manifest-") as temp:
                workspace = Path(temp)
                init, _ = self.sync_plan(profile, None)
                init = [arg for arg in init if not arg.startswith("--reference=")]
                self.run(init, workspace, lock)
                self.install_local_manifests(name, workspace)
                manifest = self.effective_manifest(workspace, lock)
                paths = self.manifest_projects(manifest)
                plan = self.reference_plan(profile, manifest)
                return {"id": name, "projects": len(paths), "share_eligible_projects": len(plan),
                        "manifest_sha256": self.digest(manifest)}
        if action == "source-info":
            record = self.path(f"manifests/{name}/local-source.json")
            return json.loads(record.read_text()) if record.is_file() else None
        if action in {"source", "update"}:
            return self.local_manifest_from_git(name, source, filename, yes=yes, dry_run=dry_run, update=action == "update",
                                                exclude=exclude)
        if action in {"resolved", "upstream"}:
            with self.lock():
                self.sync_state(name)
                xml = self.path(f"manifests/{name}/{action}.xml").read_text()
                return {"id": name, "kind": action, "xml": xml}
        if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.xml", filename or ""):
            raise ForgeError("Expected a local manifest XML basename")
        target = self.path(f"manifests/{name}/local_manifests/{filename}")
        text = None
        if action == "put":
            if source is None:
                raise ForgeError("A source XML file is required")
            text = self.read_manifest_source(str(source))
            self.validate_local_manifest(text, filename)
        plan = {"action": action, "path": str(target), "requires_resync": True}
        if dry_run:
            return plan | {"dry_run": True}
        if not yes:
            raise ForgeError("Pass --yes to edit managed local manifests or --dry-run to preview")
        with self.lock():
            if action == "put":
                directory.mkdir(parents=True, exist_ok=True)
                self.atomic_text(target, text)
            else:
                target.unlink()
        return plan

    @staticmethod
    def validate_local_manifest(text, label):
        try:
            parsed = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ForgeError(f"Invalid local manifest {label}: {exc}") from exc
        if parsed.tag != "manifest" or parsed.find("include") is not None:
            raise ForgeError(f"{label}: expected a manifest root without local includes")

    @staticmethod
    def read_manifest_source(source):
        """A local path, or an https:// link to one XML file (GitHub blob links are rewritten to raw)."""
        if not re.match(r"https?://", source):
            return Path(source).expanduser().read_text()
        if not source.startswith("https://"):
            raise ForgeError("Only https:// manifest links are accepted")
        from urllib.request import Request, urlopen
        match = re.fullmatch(r"https://github\.com/([^/]+)/([^/]+)/blob/(.+)", source)
        if match:
            source = f"https://raw.githubusercontent.com/{match[1]}/{match[2]}/{match[3]}"
        try:
            with urlopen(Request(source, headers={"User-Agent": "romforge"}), timeout=30) as response:
                data = response.read(2 * 1024 * 1024 + 1)
        except OSError as exc:
            raise ForgeError(f"Could not download {source}: {exc}") from exc
        if len(data) > 2 * 1024 * 1024:
            raise ForgeError("Manifest download exceeds 2 MiB")
        return data.decode("utf-8")

    def signing_keys_git(self, action, url=None, branch=None, *, name="shared"):
        """Keep keys/<name> as a shallow checkout of a (private) Git repository: source, update or info.

        Git runs as the user (ssh agent / credential helper) without prompting. Generated <apex>.avbpubkey files are
        untracked additions and survive updates; a tracked file changed locally makes the update stop instead.
        """
        profile_id(name)
        target = self.path(f"keys/{name}")
        if target.is_symlink():
            raise ForgeError(f"Linked signing key directory: {target}")
        git = lambda *args, **kw: subprocess.run(["git", "-C", str(target), *args], capture_output=True, text=True,
                                                 env=command_env() | {"GIT_SSH_COMMAND": "ssh -o BatchMode=yes"},
                                                 timeout=300, **kw)
        def masked(value):
            return re.sub(r"//[^/@]+@", "//***@", value or "")
        def info():
            if not (target / ".git").is_dir():
                files = sorted(p.name for p in target.iterdir()) if target.is_dir() else []
                return {"name": name, "path": str(target), "source": None, "files": len(files),
                        "private_keys": sum(f.endswith((".pem", ".pk8")) and not f.endswith(".x509.pem") for f in files)}
            remote = git("remote", "get-url", "origin").stdout.strip()
            files = git("ls-files").stdout.split()
            return {"name": name, "path": str(target), "source": masked(remote),
                    "branch": git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
                    "commit": git("rev-parse", "HEAD").stdout.strip()[:12], "files": len(files),
                    "private_keys": sum(f.endswith((".pem", ".pk8")) and not f.endswith(".x509.pem") for f in files),
                    "keys_mk": (target / "keys.mk").is_file()}
        if action == "info":
            return info()
        with self.profile_lock("changing signing keys"):  # never change keys under a running build
            if action == "update":
                if not (target / ".git").is_dir():
                    raise ForgeError(f"keys/{name} was not imported from Git")
                branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
                fetched = git("fetch", "--quiet", "--depth", "1", "origin", branch)
                if fetched.returncode:
                    raise ForgeError(f"Could not fetch signing keys: {(fetched.stderr.strip().splitlines() or ['?'])[-1]}")
                moved = git("reset", "--keep", "FETCH_HEAD")
                if moved.returncode:
                    raise ForgeError("A key file tracked in the repository was changed locally; "
                                     f"resolve it in {target}: {moved.stderr.strip()}")
                return info()
            if action != "source":
                raise ForgeError(f"Unknown signing key action: {action}")
            url, branch = (url or "").strip(), (branch or "").strip()
            if not url or url.startswith("-") or not branch or branch.startswith("-") or any(c.isspace() for c in url + branch):
                raise ForgeError("A Git repository URL and branch are required")
            if not re.match(r"(https|ssh|git)://|git@[^:]+:|file://|/", url):
                raise ForgeError("Use an https://, ssh://, git@host: or local repository URL")
            if target.exists() and any(target.iterdir()):
                raise ForgeError(f"{target} already holds keys; empty it first (it is never overwritten)")
            target.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=target.parent, prefix=f".{name}-") as temp:
                checkout = Path(temp) / "keys"
                try:
                    subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--single-branch", "--branch", branch,
                                    "--", url, str(checkout)], check=True, capture_output=True, text=True, timeout=300,
                                   env=command_env() | {"GIT_SSH_COMMAND": "ssh -o BatchMode=yes"})
                except subprocess.CalledProcessError as exc:
                    detail = (exc.stderr or "").strip().splitlines()
                    raise ForgeError(f"Could not fetch {masked(url)} ({branch}): {detail[-1] if detail else exc}") from exc
                except subprocess.TimeoutExpired as exc:
                    raise ForgeError(f"Timed out fetching {masked(url)}") from exc
                if not any(p.suffix in {".pem", ".pk8"} for p in checkout.iterdir()):
                    raise ForgeError("No .pem or .pk8 key files at the top of that repository branch")
                checkout.chmod(0o700)
                if target.exists():
                    target.rmdir()
                checkout.rename(target)
            return info()

    def local_manifest_from_git(self, name, url, branch, *, yes=False, dry_run=False, update=False, subdir="", exclude=None):
        """Install every top-level *.xml from a Git repository branch as this ROM's managed local manifests.

        Files previously installed from the source are replaced or removed; separately imported files are kept,
        and a name collision with one of them is refused rather than overwritten.
        """
        self.info(name)
        record_path = self.path(f"manifests/{name}/local-source.json")
        previous = json.loads(record_path.read_text()) if record_path.is_file() else None
        if update:
            if previous is None:
                raise ForgeError("No Git source recorded for these local manifests")
            url, branch, subdir = previous["url"], previous["branch"], previous.get("subdir", "")
        if exclude is None:
            # Exclusions are part of the recorded source, so a later update (TUI resync) keeps them.
            exclude = previous.get("exclude", []) if previous else []
        exclude = sorted({item.strip() for item in exclude if item.strip()})
        url, branch = (url or "").strip(), (branch or "").strip()
        if not url or url.startswith("-") or not branch or branch.startswith("-") or any(c.isspace() for c in url + branch):
            raise ForgeError("A Git repository URL and branch are required")
        if not re.match(r"(https|ssh|git)://|git@[^:]+:|file://|/", url):
            raise ForgeError("Use an https://, ssh://, git@host: or local repository URL")
        url = re.sub(r"^(https://github\.com/[^/]+/[^/]+?)(\.git)?/tree/(.+)$", r"\1", url)
        directory = self.path(f"manifests/{name}/local_manifests")
        with TemporaryDirectory(dir=self.path("state"), prefix="manifest-source-") as temp:
            checkout = Path(temp) / "source"
            try:
                subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--single-branch", "--branch", branch,
                                "--", url, str(checkout)], check=True, capture_output=True, text=True,
                               env=command_env(), timeout=300)
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or "").strip().splitlines()
                raise ForgeError(f"Could not fetch {url} ({branch}): {detail[-1] if detail else exc}") from exc
            except subprocess.TimeoutExpired as exc:
                raise ForgeError(f"Timed out fetching {url}") from exc
            commit = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True,
                                    text=True, env=command_env()).stdout.strip()
            folder = checkout / relative_path(subdir) if subdir else checkout
            files = {}
            for path in sorted(folder.glob("*.xml")):
                if path.name in exclude:
                    continue
                if path.is_symlink() or not path.is_file() or not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.xml", path.name):
                    raise ForgeError(f"Unsupported file in manifest repository: {path.name}")
                text = path.read_text()
                self.validate_local_manifest(text, path.name)
                files[path.name] = text
        if not files:
            raise ForgeError(f"No .xml files at the top of {url} ({branch})")
        owned = set(previous.get("files", [])) if previous else set()
        existing = {path.name for path in directory.glob("*.xml")} if directory.is_dir() else set()
        # A separately imported file with the same name is adopted only if its content is identical.
        clashes = sorted(n for n in (files.keys() & existing) - owned if (directory / n).read_text() != files[n])
        if clashes:
            raise ForgeError(f"Imported separately with different content: {', '.join(clashes)}; remove them first")
        current = {n: (directory / n).read_text() for n in files.keys() & existing}
        plan = {"action": "update" if update else "source", "url": url, "branch": branch, "commit": commit,
                "added": sorted(files.keys() - existing), "changed": sorted(n for n in current if current[n] != files[n]),
                "removed": sorted(owned - files.keys()), "kept": sorted(existing - owned - files.keys())}
        plan["excluded"] = exclude
        plan["requires_resync"] = bool(plan["added"] or plan["changed"] or plan["removed"])
        if dry_run:
            return plan | {"dry_run": True}
        if not yes:
            raise ForgeError("Pass --yes to replace managed local manifests or --dry-run to preview")
        with self.lock():
            directory.mkdir(parents=True, exist_ok=True)
            for filename, text in files.items():
                self.atomic_text(directory / filename, text)
            for filename in plan["removed"]:
                (directory / relative_path(filename)).unlink(missing_ok=True)
            self.atomic_text(record_path, json.dumps({"url": url, "branch": branch, "subdir": subdir, "commit": commit,
                                                      "files": sorted(files), "exclude": exclude,
                                                      "fetched": time.time()}))
        return plan

    def local_manifest_inputs(self, name):
        directory = self.path(f"manifests/{name}/local_manifests")
        inputs = {}
        for path in sorted(directory.glob("*.xml")):
            if path.is_symlink() or not path.is_file():
                raise ForgeError(f"Invalid managed local manifest: {path}")
            inputs[path.name] = path.read_text()
        return inputs

    def install_local_manifests(self, name, workspace):
        directory = workspace / ".repo/local_manifests"
        if directory.is_symlink():
            raise ForgeError(f"Linked local manifest directory: {directory}")
        marker = workspace / ".repo/romforge-local.json"
        pending = workspace / ".repo/romforge-local-pending.json"
        if marker.is_symlink() or pending.is_symlink():
            raise ForgeError("Linked local manifest transaction metadata")
        before = json.loads(marker.read_text()) if marker.is_file() else {}
        transaction = json.loads(pending.read_text()) if pending.is_file() else {"before": before, "after": before}
        known = transaction["before"].keys() | transaction["after"].keys()
        installed = {}
        for path in directory.glob("*.xml"):
            if path.is_symlink() or not path.is_file():
                raise ForgeError(f"Unmanaged local manifest: {path}; import with manifest put")
            digest = self.digest(path.read_text())
            if digest not in (transaction["before"].get(path.name), transaction["after"].get(path.name)):
                raise ForgeError(f"Unmanaged local manifest: {path}; import with manifest put")
            installed[path.name] = digest
        inputs = self.local_manifest_inputs(name)
        after = {filename: self.digest(text) for filename, text in inputs.items()}
        if installed != after or pending.exists() or before != after:
            directory.mkdir(exist_ok=True)
            self.atomic_text(pending, json.dumps({"before": installed, "after": after}))
            for filename, text in inputs.items():
                if installed.get(filename) != after[filename]:
                    self.atomic_text(directory / filename, text)
            for filename in known - inputs.keys():
                (directory / relative_path(filename)).unlink(missing_ok=True)
            self.atomic_text(marker, json.dumps(after))
            pending.unlink()
        return after

    def snapshot(self, action, name=None, identifier=None, *, dry_run=False, yes=False):
        self.config()
        if action == "list":
            return sorted(path.name for path in self.path("snapshots").glob("*.xml") if path.is_file() and not path.is_symlink())
        profile = self.info(name)
        if action == "create":
            with self.lock() as lock:
                self.verify_locked(name, lock)
                snap = f"{name}-{uuid4().hex}"
                dest = self.path(f"snapshots/{snap}.xml")
                root = ET.fromstring(self.path(f"manifests/{name}/resolved.xml").read_text())
                for remote in root.findall("remote"):
                    remote.set("fetch", urljoin(profile["manifest_url"], remote.attrib["fetch"]))
                self.atomic_text(dest, ET.tostring(root, encoding="unicode"))
                return {"id": snap, "manifest": str(dest), "manifest_sha256": self.digest(dest.read_text())}
        if not re.fullmatch(fr"{re.escape(name)}-[a-f0-9]{{32}}", identifier or ""):
            raise ForgeError("Snapshot ID must belong to the selected profile")
        pinned = self.path(f"snapshots/{identifier}.xml").read_text()
        self.manifest_projects(pinned)
        # Ponytail: restore into a new, independent profile; never reset the existing checkout.
        new_name = profile_id(f"restore-{identifier[-32:]}")
        result = {"id": new_name, "source": name, "snapshot": identifier, "dry_run": dry_run}
        if dry_run:
            return result
        if not yes:
            raise ForgeError("Pass --yes to restore into a new profile, or --dry-run to preview")
        with self.lock() as lock:
            origin = self.path(f"snapshots/{identifier}.manifest-repo")
            destination = self.path(f"profiles/{new_name}.toml")
            if origin.exists() or destination.exists():
                raise ForgeError(f"Restore destination already exists: {new_name}")
            # Pinned Repo XML may contain relative remote bases. Resolve them against the original URL.
            root = ET.fromstring(pinned)
            for remote in root.findall("remote"):
                remote.set("fetch", urljoin(profile["manifest_url"], remote.attrib["fetch"]))
            origin.mkdir()
            self.atomic_text(origin / "default.xml", ET.tostring(root, encoding="unicode"))
            self.run(["git", "init", "-b", "main", "--template="], origin, lock)
            self.run(["git", "add", "--", "default.xml"], origin, lock)
            self.run(["git", "-c", "user.name=ROMForge", "-c", "user.email=romforge@localhost", "commit", "-m", identifier], origin, lock)
            text = (f'[rom]\nid = {json.dumps(new_name)}\nname = {json.dumps(profile["name"] + " (snapshot)")}\n'
                    f'[manifest]\nurl = {json.dumps(origin.as_uri())}\nbranch = "main"\n'
                    f'[device]\ncodename = {json.dumps(profile["device"])}\n'
                    f'[sync]\ngit_lfs = {str(profile["git_lfs"]).lower()}\ncurrent_branch_only = false\n')
            self.atomic_text(destination, text)
            self.add(new_name)
        return result | self.sync(new_name)

    def doctor(self):
        self.config()
        tools = {tool: shutil.which(tool, path=command_env()["PATH"])
                 for tool in ("git", "repo", "git-lfs", "bwrap", "ccache", "duperemove", "rsync", "java")}
        result = {"tools": tools, "filesystem": self.filesystem(), "wsl": "microsoft" in os.uname().release.lower(),
                  "free_bytes": shutil.disk_usage(self.root).free, "build_jobs": self.resource_jobs(),
                  "workspace_transition_pending": self.transition().exists(), "sandbox_available": False}
        # A successful probe does not imply workspace/build validation.
        if result["wsl"] and re.match(r"^/mnt/[a-z](?:/|$)", str(self.root)):
            result["warning"] = "Prefer the WSL Linux filesystem to a Windows-mounted drive"
        if tools["bwrap"]:
            try:
                self.run_host(["bwrap", "--unshare-user", "--unshare-net", "--ro-bind", "/", "/", "--", "/bin/true"])
                result["sandbox_available"] = True
            except ForgeError as exc:
                result["sandbox_error"] = str(exc)
        result["deduplication"] = DeduplicationManager(self).execute("doctor")
        return result

    def fsck(self):
        self.config()
        with self.lock() as lock:
            stores = self.path("storage/repositories/objects")
            repos = sorted(stores.glob("*.git"))
            for path in repos:
                if path.is_symlink() or not path.is_dir():
                    raise ForgeError(f"Unexpected entry in shared store: {path}")
                self.run(["git", "fsck", "--full", "--no-dangling"], path, lock)
            return {"verified_shared_repositories": len(repos)}

    @staticmethod
    def run_host(argv):
        result = subprocess.run(argv, capture_output=True, text=True, env=command_env())
        if result.returncode:
            raise ForgeError(f"{shlex.join(argv)} exited {result.returncode}\n{result.stderr.rstrip()}")
        return result.stdout


def read_pack_index(path, *, sizes=False):
    """Object names (and optionally packed sizes) from a Git pack .idx (v2), without running Git."""
    from array import array
    data = Path(path).read_bytes()
    if data[:8] != b"\377tOc\0\0\0\2":
        raise ForgeError(f"Unsupported pack index: {path}")
    count = struct.unpack_from(">I", data, 8 + 255 * 4)[0]
    names_at = 8 + 256 * 4
    width = 20 if (len(data) - names_at - 40) // max(count, 1) < 36 else 32  # SHA-1 or SHA-256 repositories
    names = [data[names_at + i * width:names_at + (i + 1) * width] for i in range(count)]
    if not sizes:
        return names, None
    offsets_at = names_at + count * (width + 4)
    offsets = array("I", data[offsets_at:offsets_at + count * 4])
    if sys.byteorder == "little":
        offsets.byteswap()
    large_at = offsets_at + count * 4
    resolved = [struct.unpack_from(">Q", data, large_at + (o & 0x7FFFFFFF) * 8)[0] if o & 0x80000000 else o
                for o in offsets]
    pack_size = Path(path).with_suffix(".pack").stat().st_size
    order = sorted(range(count), key=resolved.__getitem__)
    packed = [0] * count
    for position, index in enumerate(order):
        end = resolved[order[position + 1]] if position + 1 < count else pack_size - width
        packed[index] = end - resolved[index]
    return names, packed


class RepositoryIndex:
    """Cross-ROM index of resolved manifest projects (Part A). Read-only: it never changes a workspace.

    Identity is the resolved fetch URL; matches are graded on URL + checkout path + effective revision/commit.
    Names alone never group projects. Repo resolves includes, extend/remove-project, groups and local manifests.
    """

    def __init__(self, forge):
        self.forge = forge

    def resolve(self, profile):
        name = profile["id"]
        state_path = self.forge.path(f"manifests/{name}/sync.json")
        state = json.loads(state_path.read_text()) if state_path.is_file() else {}
        workspace = self.forge.workspace(name)
        details = {}
        if state.get("status") == "synced" and self.forge.path(f"manifests/{name}/resolved.xml").is_file():
            source, xml = "verified sync", self.forge.path(f"manifests/{name}/resolved.xml").read_text()
        elif (workspace / ".repo/manifest.xml").exists():
            source = "workspace manifest (sync incomplete)"
            xml = subprocess.run(["repo", "manifest"], cwd=workspace, capture_output=True, text=True,
                                 env=command_env(), timeout=300).stdout
        else:
            return {"source": "not initialised", "projects": {}}
        root = ET.fromstring(xml)
        remotes = {node.get("name"): node for node in root.findall("remote")}
        default = root.find("default")
        default = default.attrib if default is not None else {}
        for project in root.findall("project"):
            project_name = project.get("name")
            path = project.get("path", project_name)
            remote_name = project.get("remote") or default.get("remote")
            remote = remotes.get(remote_name)
            # Revision precedence: project, then the selected remote, then <default>.
            revision = (project.get("revision") or (remote.get("revision") if remote is not None else None)
                        or default.get("revision"))
            url = None
            if remote is not None and remote.get("fetch") is not None:
                url = canonical_url(urljoin(profile["manifest_url"], remote.get("fetch")).rstrip("/") + "/" + project_name)
            commit = revision if revision and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) else None
            details[path] = {"name": project_name, "remote": remote_name, "url": url, "path": path,
                             "revision": project.get("upstream") or revision, "commit": commit,
                             "groups": project.get("groups", ""), "clone_depth": project.get("clone-depth")}
        # The verified sync recorded Repo's own fetch URL and checked-out commit; prefer it over XML arithmetic.
        if state.get("status") == "synced":
            for path, (url, commit) in state.get("projects", {}).items():
                if path in details:
                    details[path]["url"], details[path]["commit"] = canonical_url(url), commit
        return {"source": source, "projects": details}

    def objdir(self, rom, project_name):
        objects = self.forge.workspace(rom) / ".repo/project-objects" / f"{project_name}.git" / "objects"
        return objects if objects.is_dir() else None

    def pack_indexes(self, objects, seen=None):
        seen = set() if seen is None else seen
        objects = objects.resolve()
        if objects in seen:
            return []
        seen.add(objects)
        found = sorted((objects / "pack").glob("pack-*.idx"))
        alternates = objects / "info/alternates"
        if alternates.is_file():
            for line in alternates.read_text().splitlines():
                if line.strip() and (objects / line.strip()).is_dir():
                    found += self.pack_indexes(objects / line.strip(), seen)
        return found

    def fork_overlap(self, entries):
        """Bytes of a fork's packed objects that another ROM's repository at the same path already holds."""
        sets = {}
        for rom, entry in entries:
            objects = self.objdir(rom, entry["name"])
            if objects is None:
                continue
            names = set()
            for index in self.pack_indexes(objects):
                names.update(read_pack_index(index)[0])
            sets[rom] = (objects, names)
        if len(sets) < 2:
            return None
        result = {}
        for rom, (objects, names) in sets.items():
            others = set().union(*(other for r, (_, other) in sets.items() if r != rom))
            shared_bytes = total_bytes = 0
            for index in sorted((objects.resolve() / "pack").glob("pack-*.idx")):
                index_names, packed = read_pack_index(index, sizes=True)
                total_bytes += sum(packed)
                shared_bytes += sum(size for name, size in zip(index_names, packed) if name in others)
            result[rom] = {"own_packed_bytes": total_bytes, "already_held_elsewhere_bytes": shared_bytes}
        return result

    def store_bytes(self, url):
        store = self.forge.object_store(url) / "objects/pack"
        return sum(p.stat().st_size for p in store.glob("pack-*.pack")) if store.is_dir() else 0

    def analyse(self, names=None, *, objects=False, progress=False):
        profiles = [p for p in self.forge.list() if "error" not in p and (not names or p["id"] in names)]
        resolved = {p["id"]: self.resolve(p) for p in profiles}
        roms = [p["id"] for p in profiles]
        by_url, by_path, unresolved = {}, {}, []
        for rom in roms:
            for path, entry in resolved[rom]["projects"].items():
                if not entry["url"]:
                    unresolved.append({"rom": rom, "path": path, "reason": "no fetch URL"})
                    continue
                if not entry["commit"] and not entry["revision"]:
                    unresolved.append({"rom": rom, "path": path, "reason": "no revision"})
                by_url.setdefault(entry["url"], []).append((rom, entry))
                by_path.setdefault(path, []).append((rom, entry))
        repositories = []
        counts = {"exact": 0, "different_revision": 0, "different_path": 0, "rom_specific": 0}
        for url, entries in sorted(by_url.items()):
            users = {rom for rom, _ in entries}
            status = {}
            for rom, entry in entries:
                others = [e for r, e in entries if r != rom]
                key = entry["commit"] or entry["revision"]
                if not others:
                    state = "rom_specific"
                elif any(o["path"] == entry["path"] and (o["commit"] or o["revision"]) == key for o in others):
                    state = "exact"
                elif any(o["path"] == entry["path"] for o in others):
                    state = "different_revision"
                else:
                    state = "different_path"
                counts[state] += 1
                # Several paths of one repository in a ROM: keep the strongest match for the summary cell.
                rank = ["exact", "different_revision", "different_path", "rom_specific"]
                if rom not in status or rank.index(state) < rank.index(status[rom]):
                    status[rom] = state
            repositories.append({"url": url, "roms": sorted(users), "status": status,
                                 "entries": [{"rom": r, **e} for r, e in entries],
                                 "shared_store_bytes": self.store_bytes(url) if len(users) > 1 else 0})
        forks = []
        for path, entries in sorted(by_path.items()):
            urls = {e["url"] for _, e in entries}
            if len(urls) > 1:
                fork = {"path": path, "variants": [{"rom": r, "url": e["url"], "commit": e["commit"]} for r, e in entries]}
                if objects:
                    if progress:
                        print(f"romforge: measuring object overlap at {path}", file=sys.stderr, flush=True)
                    fork["objects"] = self.fork_overlap(entries)
                forks.append(fork)
        reuse = sum(r["shared_store_bytes"] * (len(r["roms"]) - 1) for r in repositories)
        fork_reuse = sum(v["already_held_elsewhere_bytes"] for f in forks for v in (f.get("objects") or {}).values())
        report = {
            "generated": time.time(), "roms": {rom: {"source": resolved[rom]["source"],
                                                     "projects": len(resolved[rom]["projects"])} for rom in roms},
            "summary": {"registered_roms": len(roms), "project_entries": sum(len(r["projects"]) for r in resolved.values()),
                        "unique_repository_urls": len(by_url),
                        "shared_repository_urls": sum(len(r["roms"]) > 1 for r in repositories),
                        "exact_matches": counts["exact"], "same_repository_different_revision": counts["different_revision"],
                        "same_repository_different_path": counts["different_path"], "rom_specific": counts["rom_specific"],
                        "forked_paths": len(forks), "unresolved": len(unresolved),
                        "shared_url_reuse_bytes": reuse,
                        "fork_object_overlap_bytes": fork_reuse if objects else None},
            "repositories": repositories, "forks": forks, "unresolved": unresolved}
        directory = self.forge.path("reports/manifest-overlap")
        directory.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.forge.atomic_text(directory / f"{stamp}.json", json.dumps(report))
        self.forge.atomic_text(directory / "latest.json", json.dumps(report))
        return report

    def latest(self):
        path = self.forge.path("reports/manifest-overlap/latest.json")
        return json.loads(path.read_text()) if path.is_file() else None


class DeduplicationManager:
    EXCLUDED = {".repo", ".git", "ccache", ".ccache", ".romforge-home", ".ssh", ".gnupg",
                "tmp", "temp", "logs", "siso", ".siso", "bootstrap", ".module_paths", "signing", "keys", "credentials"}
    CONTROL = ("*.sqlite*", "*.db", "*.db-*", "*.lock", "*.tmp", "*.log", "*.ninja", "*.ninja_*",
               "*.pk8", "*.pem", "*.key", "*.p12", "*.jks", "*.keystore", "*credentials*", "*password*",
               "*token*", "id_rsa*", "id_ed25519*", ".netrc", ".git*", "*.fifo", "*.sock", "*.ninja*",
              "*.d", "*.rsp", "*.stamp", "build_fingerprint*", "*build_variables*", "*build_config*", "*.pb",
               "*.kati*", "*.soong.*", "soong.*.json", "soong.variables", "*.avbpubkey")

    def __init__(self, forge):
        self.forge = forge
        storage = forge.config().get("storage", {})
        self.config = storage.get("deduplication", {}) if isinstance(storage, dict) else None
        if not isinstance(self.config, dict):
            raise ForgeError("[storage.deduplication] must be a TOML table")
        self.backend = self.config.get("backend", "auto")
        if self.backend not in ("auto", "duperemove", "native", "analysis", "git", "reflink"):
            raise ForgeError("Invalid deduplication backend")
        self.directory = forge.path("state/deduplication")
        self.index = forge.path("state/deduplication/hashes.db")
        self.minimum = self.config.get("minimum_file_size", 4096)
        self.threads = self.config.get("scan_threads", 2)
        self.rate = self.config.get("scan_mib_per_second", 0)
        self.batch = self.config.get("batch_size", 4096)
        self.io_priority = self.config.get("io_priority", "idle")
        if self.io_priority not in {"idle", "normal"}:
            raise ForgeError("Deduplication io_priority must be idle or normal")
        for name, value, low, high in (("minimum_file_size", self.minimum, 1, 2**63-1),
                                       ("scan_threads", self.threads, 1, 64), ("batch_size", self.batch, 1, 1000000),
                                       ("scan_mib_per_second", self.rate, 0, 1000000)):
            if type(value) is not int or not low <= value <= high:
                raise ForgeError(f"Invalid deduplication {name}")
        exclusions = self.config.get("exclusions", {})
        self.patterns = exclusions.get("patterns", []) if isinstance(exclusions, dict) else None
        if not isinstance(self.patterns, list) or not all(isinstance(p, str) for p in self.patterns):
            raise ForgeError("Deduplication exclusions must be a list of glob strings")
        for key in ("enabled", "sources", "outputs", "prebuilts", "whole_file", "extent_level",
                    "incremental_scan", "persistent_index", "auto_after_build", "auto_after_queue", "auto_on_low_space", "managed_only",
                    "require_kernel_verification", "verify_after_dedup", "exclude_active_builds",
                    "allow_hardlinks", "allow_writable_symlinks"):
            if key in self.config and type(self.config[key]) is not bool:
                raise ForgeError(f"Deduplication {key} must be boolean")
        if (any(self.config.get(k, False) for k in ("allow_hardlinks", "allow_writable_symlinks")) or
            not all(self.config.get(k, True) for k in ("require_kernel_verification", "verify_after_dedup", "exclude_active_builds"))):
            raise ForgeError("Deduplication isolation and verification cannot be disabled")

    def roots(self, scope, names):
        available = {p["id"]: p for p in self.forge.list()}
        if set(names) - available.keys():
            raise ForgeError(f"Unknown profiles: {', '.join(sorted(set(names) - available.keys()))}")
        roots = []
        for name in sorted(set(names) or available.keys()):
            if "error" in available[name]:
                raise ForgeError(available[name]["error"])
            for kind in ("sources", "outputs"):
                if scope not in ("all", kind) or not self.config.get(kind, True):
                    continue
                if kind == "sources":
                    root = self.forge.workspace(name)
                    if not root.is_dir() or self.forge.owner(root) != name:
                        continue
                else:
                    root = self.forge.path(f"output/{name}")
                    if not root.is_dir():
                        continue
                roots.append((name, kind, root))
        return roots

    @staticmethod
    def dedupe_range(source, dest, offset, length):
        # linux/fs.h: one struct file_dedupe_range_info after the 24-byte header.
        request = bytearray(struct.pack("=QQHHIqQQiI", offset, length, 1, 0, 0, dest, offset, 0, 0, 0))
        fcntl.ioctl(source, 0xC0189436, request, True)
        _, _, done, status, _ = struct.unpack_from("=qQQiI", request, 24)
        if status < 0:
            raise OSError(-status, os.strerror(-status))
        return done if status == 0 else 0

    def detect_capabilities(self, path, *, probe=False):
        fs, mount = self.forge.run_host(["findmnt", "-n", "-o", "FSTYPE,ID", "-T", str(path)]).split()
        result = {"filesystem": fs, "mount_id": mount, "device": path.stat().st_dev,
                  "extent_deduplication": False if fs not in {"btrfs", "xfs"} else None,
                  "reflink": False if fs not in {"btrfs", "xfs"} else None,
                  "compression": fs == "btrfs", "subvolume_snapshots": fs == "btrfs"}
        if probe and fs in {"btrfs", "xfs"}:
            try:
                with TemporaryDirectory(prefix=".romforge-probe-", dir=path) as temp:
                    with (Path(temp) / "a").open("w+b") as a, (Path(temp) / "b").open("w+b") as b:
                        for stream in (a, b):
                            stream.write(b"ROMForge" * 8192)
                            stream.flush()
                            os.fsync(stream.fileno())
                        with (Path(temp) / "c").open("wb") as c:
                            try:
                                fcntl.ioctl(c.fileno(), 0x40049409, a.fileno())  # FICLONE
                                result["reflink"] = True
                            except OSError:
                                result["reflink"] = False
                        result["extent_deduplication"] = self.dedupe_range(a.fileno(), b.fileno(), 0, 65536) == 65536
            except OSError as exc:
                result |= {"extent_deduplication": False, "probe_error": str(exc)}
        return result

    def excluded(self, relative):
        return (any(part.lower() in self.EXCLUDED for part in relative.parts) or
                (not self.config.get("prebuilts", True) and "prebuilts" in relative.parts) or
                any(fnmatchcase(relative.name.lower(), p) for p in self.CONTROL) or
                any(fnmatchcase(relative.as_posix(), p) for p in self.patterns))

    @staticmethod
    def signature(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)

    def fingerprint(self, path, expected):
        start = time.monotonic()
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            entry = os.fstat(stream.fileno())
            if not stat.S_ISREG(entry.st_mode) or self.signature(entry) != expected:
                raise ForgeError(f"Deduplication file changed: {path}")
            digest = hashlib.sha256()
            processed = 0
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                processed += len(chunk)
                if self.rate:
                    time.sleep(max(0, processed / (self.rate * 1024**2) - (time.monotonic() - start)))
            if self.signature(os.fstat(stream.fileno())) != expected or self.signature(path.lstat()) != expected:
                raise ForgeError(f"Deduplication file changed while hashing: {path}")
        return digest.hexdigest()

    @contextmanager
    def database(self, persist):
        if persist:
            self.directory.mkdir(mode=0o700, exist_ok=True)
        with closing(sqlite3.connect(self.index if persist else "")) as db:
            db.execute("PRAGMA cache_size=-16384")
            db.execute('''CREATE TABLE IF NOT EXISTS files (
                path TEXT PRIMARY KEY, root TEXT NOT NULL, rom TEXT NOT NULL, kind TEXT NOT NULL,
                dev INTEGER, inode INTEGER, bytes INTEGER, mtime INTEGER, ctime INTEGER, links INTEGER,
                allocated INTEGER, mode INTEGER, uid INTEGER, gid INTEGER, hash TEXT, seen TEXT)''')
            db.execute("CREATE INDEX IF NOT EXISTS files_identity ON files(dev,inode,bytes,mtime,ctime,links)")
            db.execute("CREATE INDEX IF NOT EXISTS files_scan ON files(seen,hash,bytes)")
            yield db

    def scan(self, db, roots, *, reuse=True, audit=False, progress=False):
        begin = time.monotonic()
        cpu = time.process_time()
        token = uuid4().hex
        hashed = reused = processed = 0
        skipped = []
        with db:
            for rom, kind, root in roots:
                if root.resolve() != root or self.forge.has_mount(root, include_root=False):
                    skipped.append({"path": str(root), "reason": "linked or mounted subtree"})
                    continue
                dev = root.stat().st_dev
                def raise_error(exc):
                    raise exc
                for folder, dirs, files in os.walk(root, onerror=raise_error):
                    parent = Path(folder)
                    dirs[:] = sorted(d for d in dirs if not self.excluded((parent / d).relative_to(root))
                                    and not (parent / d).is_symlink())
                    for name in sorted(files):
                        path = parent / name
                        if self.excluded(path.relative_to(root)) or not str(path).isprintable():
                            continue
                        info = path.lstat()
                        if not stat.S_ISREG(info.st_mode) or info.st_dev != dev or info.st_size < self.minimum:
                            continue
                        sig = self.signature(info)
                        old = db.execute("SELECT hash FROM files WHERE dev=? AND inode=? AND bytes=? AND mtime=? AND ctime=? AND links=? LIMIT 1", sig).fetchone() if reuse or audit else None
                        if old and reuse:
                            digest = old[0]
                            reused += 1
                        else:
                            digest = self.fingerprint(path, sig)
                            if audit and old and digest != old[0]:
                                raise ForgeError(f"File data disagrees with the index despite unchanged metadata: {path}")
                            hashed += 1
                            processed += info.st_size
                            if progress and processed and hashed % 4096 == 0:
                                print(f"dedup: hashed {hashed:,} files / {processed:,} bytes", file=sys.stderr, flush=True)
                        db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   (str(path), str(root), rom, kind, *sig, info.st_blocks * 512, info.st_mode,
                                    info.st_uid, info.st_gid, digest, token))
                db.execute("DELETE FROM files WHERE root=? AND seen<>?", (str(root), token))
            self.prune_range_index(db)
        return token, {"hashed_files": hashed, "reused_hashes": reused, "bytes_hashed": processed,
                       "scan_seconds": time.monotonic() - begin, "scan_cpu_seconds": time.process_time() - cpu,
                       "process_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, "skipped": skipped}

    @staticmethod
    def find_duplicates(db, token):
        return db.execute('''SELECT dev,hash,bytes,MIN(path),COUNT(*) FROM
            (SELECT dev,inode,hash,bytes,MIN(path) AS path FROM files WHERE seen=? AND links=1
             GROUP BY dev,inode) GROUP BY dev,hash,bytes HAVING COUNT(*)>1''', (token,))

    def estimate_savings(self, db, token):
        logical, allocated, inodes = db.execute('''SELECT COALESCE(SUM(bytes),0),COALESCE(SUM(allocated),0),COUNT(*)
            FROM (SELECT bytes,allocated FROM files WHERE seen=? GROUP BY dev,inode)''', (token,)).fetchone()
        savings = sum(size * (count - 1) for _, _, size, _, count in self.find_duplicates(db, token))
        allocated_ceiling = db.execute('''SELECT COALESCE(SUM(total-largest),0) FROM
            (SELECT SUM(allocated) total, MAX(allocated) largest FROM files WHERE seen=? AND links=1
             GROUP BY dev, hash, bytes HAVING COUNT(*)>1)''', (token,)).fetchone()[0]
        by_kind = dict(db.execute('''SELECT kind,SUM(bytes) FROM (SELECT kind,bytes FROM files WHERE seen=?
                  GROUP BY kind,dev,inode) GROUP BY kind''', (token,)))
        return {"eligible_logical_bytes": logical, "eligible_allocated_bytes": allocated, "unique_inodes": inodes,
                "eligible_logical_bytes_by_kind": by_kind,
                "whole_file_potential_allocated_bytes_upper_estimate": allocated_ceiling,
                "whole_file_potential_logical_bytes": savings, "shared_bytes": None, "exclusive_bytes": None,
                "actual_bytes_reclaimed": None}

    @staticmethod
    def compare(db, token):
        rows = db.execute('''WITH content AS (SELECT rom,hash,bytes,COUNT(DISTINCT printf('%d:%d',dev,inode)) copies
            FROM files WHERE seen=? AND links=1 GROUP BY rom,hash,bytes)
            SELECT a.rom,b.rom,SUM(a.bytes*MIN(a.copies,b.copies)) FROM content a JOIN content b
            USING(hash,bytes) WHERE a.rom<b.rom GROUP BY a.rom,b.rom''', (token,))
        matches = {(a, b): n for a, b, n in rows}
        totals = dict(db.execute('''SELECT rom,SUM(bytes) FROM (SELECT rom,bytes FROM files WHERE seen=? AND links=1
            GROUP BY rom,dev,inode) GROUP BY rom''', (token,)))
        return [{"left": a, "right": b, "matching_bytes": matches.get((a, b), 0),
                 "overlap_percent": 100 * matches.get((a, b), 0) / min(totals[a], totals[b])}
                for a in sorted(totals) for b in sorted(totals) if a < b]

    def compare_extents(self, db, token, block_size, progress):
        # ponytail: aligned fixed-size ranges; use the native backend for filesystem-specific extent discovery.
        begin = time.monotonic()
        db.execute("PRAGMA temp_store=FILE")
        db.execute('''CREATE TABLE IF NOT EXISTS range_cache (
            dev INTEGER, inode INTEGER, bytes INTEGER, mtime INTEGER, ctime INTEGER, block_size INTEGER,
            PRIMARY KEY(dev,inode,bytes,mtime,ctime,block_size)) WITHOUT ROWID''')
        db.execute('''CREATE TABLE IF NOT EXISTS range_hashes (
            dev INTEGER, inode INTEGER, bytes INTEGER, mtime INTEGER, ctime INTEGER, block_size INTEGER,
            hash BLOB NOT NULL, copies INTEGER NOT NULL,
            PRIMARY KEY(dev,inode,bytes,mtime,ctime,block_size,hash)) WITHOUT ROWID''')
        db.execute('''CREATE TEMP TABLE range_counts (rom TEXT, hash BLOB, copies INTEGER NOT NULL,
                    PRIMARY KEY(rom, hash)) WITHOUT ROWID''')
        eligible = {}
        zero = bytes(block_size)
        processed = hashed = reused = 0
        with db:
            files = db.execute('''SELECT path,rom,dev,inode,bytes,mtime,ctime FROM files
                                  WHERE seen=? AND links=1 GROUP BY rom,dev,inode ORDER BY rom,path''', (token,))
            for path, rom, dev, inode, size, mtime, ctime in files:
                path = Path(path)
                expected = (dev, inode, size, mtime, ctime, 1)
                key = (*expected[:5], block_size)
                if path.resolve() != path or self.signature(path.lstat()) != expected:
                    raise ForgeError(f"Extent comparison file changed: {path}")
                eligible[rom] = eligible.get(rom, 0) + size
                if db.execute('SELECT 1 FROM range_cache WHERE (dev,inode,bytes,mtime,ctime,block_size)=(?,?,?,?,?,?)', key).fetchone():
                    reused += 1
                else:
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    with os.fdopen(os.open(path, flags), "rb") as stream:
                        if self.signature(os.fstat(stream.fileno())) != expected:
                            raise ForgeError(f"Extent comparison file changed: {path}")
                        # Write small batches so a single large image cannot grow memory without bound.
                        batch = []
                        for _ in range(size // block_size):
                            block = stream.read(block_size)
                            if len(block) != block_size:
                                raise ForgeError(f"Short read during extent comparison: {path}")
                            processed += block_size
                            if block != zero:
                                batch.append((*key, hashlib.sha256(block).digest()))
                            if len(batch) >= 1024:
                                self.store_ranges(db, batch)
                                batch.clear()
                            if self.rate:
                                time.sleep(max(0, processed / (self.rate * 1024**2) - (time.monotonic() - begin)))
                        self.store_ranges(db, batch)
                        if (self.signature(os.fstat(stream.fileno())) != expected or
                                self.signature(path.lstat()) != expected or path.resolve() != path):
                            raise ForgeError(f"Extent comparison file changed while hashing: {path}")
                    db.execute("INSERT INTO range_cache VALUES (?,?,?,?,?,?)", key)
                    hashed += 1
                    if progress and hashed % 4096 == 0:
                        print(f"dedup: compared {processed:,} bytes of aligned ranges", file=sys.stderr, flush=True)
                db.execute('''INSERT INTO range_counts SELECT ?,hash,copies FROM range_hashes
                    WHERE (dev,inode,bytes,mtime,ctime,block_size)=(?,?,?,?,?,?)
                    ON CONFLICT(rom,hash) DO UPDATE SET copies=copies+excluded.copies''', (rom, *key))
        pairs = dict(((a, b), count * block_size) for a, b, count in db.execute('''SELECT a.rom,b.rom,
                     SUM(MIN(a.copies,b.copies)) FROM range_counts a JOIN range_counts b USING(hash)
                     WHERE a.rom<b.rom GROUP BY a.rom,b.rom'''))
        matrix = [{"left": a, "right": b, "matching_candidate_bytes": pairs.get((a, b), 0),
                   "overlap_percent": 100 * pairs.get((a, b), 0) / min(eligible[a], eligible[b])}
                  for a in sorted(eligible) for b in sorted(eligible) if a < b]
        return {"matrix": matrix, "eligible_bytes_by_profile": eligible, "block_size_bytes": block_size,
                "bytes_hashed": processed, "files_hashed": hashed, "files_reused": reused,
                "seconds": time.monotonic() - begin, "physical_savings_bytes": None,
                "metric": "Matching nonzero aligned SHA-256 range candidates / smaller eligible dataset; not physical extents"}

    @staticmethod
    def prune_range_index(db):
        for table in ("range_hashes", "range_cache"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f'''DELETE FROM {table} WHERE NOT EXISTS (SELECT 1 FROM files
                    WHERE (files.dev,files.inode,files.bytes,files.mtime,files.ctime,files.links)=
                          ({table}.dev,{table}.inode,{table}.bytes,{table}.mtime,{table}.ctime,1))''')

    @staticmethod
    def store_ranges(db, rows):
        db.executemany('''INSERT INTO range_hashes VALUES (?,?,?,?,?,?,?,1)
                         ON CONFLICT DO UPDATE SET copies=copies+1''', rows)

    def create_plan(self, db, token, roots):
        capabilities = {str(path): self.detect_capabilities(path) for _, _, path in roots}
        return self.estimate_savings(db, token) | {"roots": capabilities, "backend": self.backend,
            "managed_only_confirmed": self.config.get("managed_only", False),
            "duperemove": shutil.which("duperemove", path=command_env()["PATH"]),
            "git_object_storage": self.forge.config().get("repo", {}).get("shared_objects", False)}

    def extent_profiles(self, roots):
        tool = shutil.which("btrfs", path=command_env()["PATH"])
        if not tool:
            return {}
        reports = {}
        for _, _, path in roots:
            if self.detect_capabilities(path)["filesystem"] != "btrfs":
                continue
            # Native tree accounting includes excluded files and is intentionally reported separately.
            reports[str(path)] = self.accounting([path]).get("btrfs_extent_usage")
        return reports

    def accounting(self, paths):
        path = paths[0]
        usage = shutil.disk_usage(path)
        result = {"volume_used_bytes": usage.used, "volume_free_bytes": usage.free}
        if self.detect_capabilities(path)["filesystem"] == "btrfs" and shutil.which("btrfs", path=command_env()["PATH"]):
            try:
                result["btrfs_extent_usage"] = self.forge.run_host(["btrfs", "filesystem", "du", "--raw", "-s", *map(str, paths)])
                result["btrfs_volume_usage"] = self.forge.run_host(["btrfs", "filesystem", "usage", "--raw", str(path)])
            except ForgeError as exc:
                result["accounting_warning"] = str(exc)
        return result

    def verify(self, db, token, roots):
        count = 0
        for path, dev, ino, size, mtime, mode, uid, gid, digest in db.execute('''SELECT
                path,dev,inode,bytes,mtime,mode,uid,gid,hash FROM files WHERE seen=? AND links=1''', (token,)):
            path = Path(path)
            if not any(path.is_relative_to(root) for root in roots):
                continue
            info = path.lstat()
            if ((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode, info.st_uid, info.st_gid, info.st_nlink)
                    != (dev, ino, size, mtime, mode, uid, gid, 1) or self.fingerprint(path, self.signature(info)) != digest):
                raise ForgeError(f"Deduplication integrity check failed: {path}")
            count += 1
        return count

    def native(self, db, token, roots):
        total = 0
        for device, digest, size, _, _ in self.find_duplicates(db, token):
            paths = ((Path(row[0]), row[1:]) for row in db.execute("SELECT path,inode,mtime,mode,uid,gid FROM files WHERE seen=? AND dev=? AND hash=? AND bytes=? AND links=1 ORDER BY path", (token, device, digest, size))
                     if any(Path(row[0]).is_relative_to(root) for root in roots))
            candidate = next(paths, None)
            if candidate is None:
                continue
            def validate(stream, path, expected):
                info = os.fstat(stream.fileno())
                if (info.st_dev, info.st_size, info.st_nlink) != (device, size, 1) or (
                        info.st_ino, info.st_mtime_ns, info.st_mode, info.st_uid, info.st_gid) != expected:
                    raise ForgeError(f"Deduplication candidate changed: {path}")
            first, original = candidate
            with os.fdopen(os.open(first, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
                validate(source, first, original)
                for path, expected in paths:
                    if not os.access(path, os.W_OK):
                        continue
                    with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), "r+b") as dest:
                        validate(dest, path, expected)
                        offset = 0
                        while offset < size:
                            try:
                                done = self.dedupe_range(source.fileno(), dest.fileno(), offset, min(size-offset, 16*1024**2))
                            except OSError as exc:
                                if exc.errno not in {errno.EINVAL, errno.EXDEV, errno.EOPNOTSUPP}:
                                    raise
                                break  # incompatible per-file filesystem attributes or alignment
                            if not done:
                                break
                            offset += done
                        total += offset
        return total

    def apply(self, db, token, roots, plan, lock, progress=False):
        if not self.config.get("enabled", True) or self.backend in {"analysis", "git", "reflink"}:
            return {"applied": False, "reason": "Selected backend does not deduplicate existing files"}
        if not any(value["extent_deduplication"] is not False for value in plan["roots"].values()):
            return {"applied": False, "reason": "No supported filesystem; use scan or shared Git/ccache on ext4"}
        if not self.config.get("managed_only", False):
            return {"applied": False, "reason": "Cannot establish external build exclusion; managed_only opt-in requires all writers to use ROMForge locking"}
        groups = {}
        blocked = []
        for _, _, path in roots:
            if self.detect_capabilities(path)["extent_deduplication"] is False:
                continue
            try:
                self.check_external_writers([path])
            except ForgeError as exc:
                blocked.append({"path": str(path), "reason": str(exc)})
                continue
            capabilities = self.detect_capabilities(path, probe=True)
            if capabilities["extent_deduplication"]:
                groups.setdefault(capabilities["mount_id"], []).append(path)
        if not groups:
            return {"applied": False, "reason": "No idle path passed the kernel capability probe", "blocked": blocked}
        begin = time.monotonic()
        results = []
        for paths in groups.values():
            path = paths[0]
            before = self.accounting(paths)
            tool = plan["duperemove"]
            if self.backend == "duperemove" and not tool:
                raise ForgeError("Install duperemove or select the native whole-file backend")
            if tool and self.backend != "native" and (self.config.get("extent_level", True) or self.backend == "duperemove"):
                candidates = []
                for filename, *sig in db.execute('''SELECT path,dev,inode,bytes,mtime,ctime,links FROM files
                    WHERE seen=? AND links=1''', (token,)):
                    candidate = Path(filename)
                    root = next((root for root in paths if candidate.is_relative_to(root)), None)
                    if root is None:
                        continue
                    entry = candidate.lstat()
                    if (candidate.resolve() != candidate or not stat.S_ISREG(entry.st_mode)
                            or self.signature(entry) != tuple(sig)):
                        raise ForgeError(f"Deduplication candidate changed: {filename}")
                    relative = candidate.relative_to(root).parts
                    if root.is_relative_to(self.forge.path("output")):
                        relative = relative[3:]  # <branch-scope>/<device>/<variant>/ differs per ROM
                    candidates.append((relative[:2], relative, filename))
                if not candidates:
                    continue
                # duperemove's memory grows with the files in one run (~30 KB each with partial extents): 2M files
                # needed ~65 GB and ended in swap. Run bounded chunks instead. Grouping by the path inside each ROM
                # keeps the same file from every ROM in the same chunk, so cross-ROM sharing is still found.
                limit = self.config.get("duperemove_max_files", 100000)
                if type(limit) is not int or limit < 1000:
                    raise ForgeError("[storage.deduplication].duperemove_max_files must be an integer >= 1000")
                candidates.sort()
                chunks, current, key = [], [], None
                for group, _, filename in candidates:
                    if current and len(current) >= limit and group != key or len(current) >= limit * 2:
                        chunks.append(current)
                        current = []
                    current.append(filename)
                    key = group
                chunks.append(current)
                mode = "partial,nosame" if self.config.get("extent_level", True) else "only_whole_files,nosame"
                logs, indexes = [], set()
                for number, chunk in enumerate(chunks, 1):
                    membership = hashlib.sha256(("\n".join(chunk) + "\n" + mode).encode())
                    index = self.forge.path(f"state/deduplication/extent-{membership.hexdigest()}.db")
                    log = self.forge.path(f"logs/dedup-{uuid4().hex}.log")
                    if progress:
                        print(f"dedup: duperemove chunk {number}/{len(chunks)} ({len(chunk):,} files)", flush=True)
                    argv = [tool, "-d", f"--cpu-threads={self.threads}", f"--io-threads={self.threads}",
                            f"--batchsize={self.batch}", f"--dedupe-options={mode}"]
                    with NamedTemporaryFile(mode="w+", encoding="utf-8") as inputs, \
                            TemporaryDirectory(dir=self.directory, prefix="extent-run-") as transient:
                        inputs.write("\n".join(chunk) + "\n")
                        inputs.seek(0)
                        if not self.config.get("persistent_index", True):
                            index = Path(transient) / "hashes.db"
                        argv += [f"--hashfile={index}", "-"]
                        ionice = shutil.which("ionice", path=command_env()["PATH"])
                        if self.io_priority == "idle" and ionice:
                            argv = [ionice, "-c", "3", *argv]
                        with log.open("xb") as stream:
                            self.forge.run(argv, self.forge.root, lock, log=stream, input_file=inputs)
                    logs.append(str(log))
                    indexes.add(index)
                if self.config.get("persistent_index", True):
                    self.prune_backend_indexes(indexes)
                result = {"backend": "duperemove", "log": logs[-1], "logs": logs, "chunks": len(chunks),
                          "sharing_confirmed": None}
            elif self.config.get("whole_file", True):
                count = self.native(db, token, paths)
                result = {"backend": "native", "kernel_bytes_reported": count, "sharing_confirmed": count > 0}
            else:
                continue
            measurement = self.accounting(paths)
            results.append(result | {"mount": str(path), "before": before, "after": measurement,
                                     "observed_volume_used_reduction_bytes": before["volume_used_bytes"] - measurement["volume_used_bytes"]})
        confirmed = True if any(item["sharing_confirmed"] is True for item in results) else (
            None if any(item["sharing_confirmed"] is None for item in results) else False)
        return {"applied": confirmed, "backend_completed": bool(results), "sharing_confirmed": confirmed,
                "volumes": results, "blocked": blocked,
                "measurement_note": "Volume deltas can include unrelated writes; they are not extent-attributed savings.",
                "verified_files": self.verify(db, token, [p for paths in groups.values() for p in paths]) if results else 0,
                "apply_seconds": time.monotonic() - begin}

    def prune_backend_indexes(self, current):
        # Keep this run's chunk indexes plus the three most recently updated others. Disposable, not source data.
        current = {current} if isinstance(current, Path) else set(current)
        caches = [p for p in self.directory.glob("extent-*.db") if p not in current and not p.is_symlink()
                  and p.is_file() and re.fullmatch(r"extent-[0-9a-f]{64}\.db", p.name)]
        for path in sorted(caches, key=lambda p: p.stat().st_mtime_ns, reverse=True)[3:]:
            path.unlink()

    @staticmethod
    def check_external_writers(roots):
        for pid in Path("/proc").iterdir():
            if not pid.name.isdecimal() or int(pid.name) == os.getpid():
                continue
            try:
                if pid.stat().st_uid != os.getuid():
                    continue
                cwd = (pid / "cwd").readlink()
                if any(cwd.is_relative_to(root) for root in roots):
                    raise ForgeError(f"Process {pid.name} is using a deduplication tree: {cwd}")
                for entry in (pid / "fd").iterdir():
                    try:
                        target = entry.readlink()
                    except FileNotFoundError:
                        continue
                    if any(target.is_relative_to(root) for root in roots):
                        raise ForgeError(f"Process {pid.name} holds a file in a deduplication tree: {target}")
            except (FileNotFoundError, ProcessLookupError):
                continue
            except PermissionError as exc:
                # The per-user service manager (systemd --user, child of PID 1) is non-dumpable, so its cwd cannot be
                # read even by its owner. It only supervises services and never writes into build trees.
                if DeduplicationManager.service_manager(pid):
                    continue
                raise ForgeError(f"Cannot inspect process {pid.name}; refusing deduplication") from exc

    @staticmethod
    def service_manager(pid):
        try:
            status = dict(line.split(":\t", 1) for line in (pid / "status").read_text().splitlines() if ":\t" in line)
        except OSError:
            return False
        parent = status.get("PPid", "").strip()
        if status.get("Name") == "systemd":
            return parent == "1"
        # systemd --user's PAM session helper.
        return status.get("Name") == "(sd-pam)" and parent.isdecimal() and parent != "1" \
            and DeduplicationManager.service_manager(Path("/proc") / parent)

    def generate_report(self, result):
        reports = self.forge.path("state/deduplication/reports")
        reports.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.forge.atomic_text(reports / f"{time.time_ns()}-{uuid4().hex}.json", json.dumps(result))

    def migrate(self, destination, *, copy=False):
        destination = destination.expanduser().resolve(strict=True)
        if not destination.is_dir() or destination.is_relative_to(self.forge.root) or self.forge.root.is_relative_to(destination):
            raise ForgeError("Select a separate existing Linux destination directory")
        capability = self.detect_capabilities(destination)
        if copy:
            if capability["filesystem"] not in {"ext4", "btrfs", "xfs"}:
                raise ForgeError("Migration copies require an ext4, Btrfs or XFS destination")
            return self.migration_copy(destination, capability)
        usage = shutil.disk_usage(destination)
        sizes = self.forge.storage()["allocated_bytes_by_directory"]
        return {"source": str(self.forge.root), "destination": str(destination), "capabilities": capability,
                "destination_empty": not any(destination.iterdir()), "destination_free_bytes": usage.free,
                "source_allocated_bytes_estimate": sum(sizes.values()), "copied": False,
                "warning": "Moving the root can invalidate absolute Git alternates and incremental outputs; no path changes were made"}

    def migration_copy(self, destination, capability):
        tool = shutil.which("rsync", path=command_env()["PATH"])
        if not tool:
            raise ForgeError("Install rsync to create and verify a migration copy")
        root = self.forge.root
        names = ("romforge.py", "config.toml", "profiles", "workspaces", "output", "storage", "manifests",
                 "snapshots", "releases", "logs", "state")
        with self.forge.named_lock("queue"), self.forge.lock() as lock, closing(self.forge.database("rw")) as db:
            db.execute("BEGIN IMMEDIATE")  # Freeze registry writes without changing the database.
            if any(destination.iterdir()):
                raise ForgeError("Migration destination must be empty; existing files will not be overwritten")
            sources = [path for name in names if (path := self.forge.path(name)).exists()]
            self.check_external_writers(sources)
            if any(self.forge.has_mount(path) for path in sources):
                raise ForgeError("Migration copy refuses mounted source subtrees")
            argv = [tool, "-aHAXS", "--numeric-ids", "--modify-window=-1", "--no-devices", "--no-specials",
                    "--exclude=/state/.operation.lock", "--exclude=/state/.yield", "--exclude=/state/.queue.lock"]
            # Logical size is a conservative estimate for sparse, compressed or reflinked inputs.
            out = self.forge.run_host(["du", "--apparent-size", "-B1", "-sc", "--", *map(str, sources)])
            required = int(out.splitlines()[-1].split("\t", 1)[0])
            if shutil.disk_usage(destination).free < required:
                raise ForgeError(f"Insufficient migration space: at least {required} logical bytes estimated")
            bundle = destination / f"romforge-copy-{uuid4().hex}"
            bundle.mkdir(mode=0o700)
            payload = bundle / "payload"
            payload.mkdir(mode=0o700)
            self.forge.atomic_text(payload / ".romforge-inert-copy", "Backup only; absolute paths were not relocated.\n")
            report = {"source": str(root), "destination": str(payload), "capabilities": capability,
                      "logical_bytes_estimate": required, "activation_performed": False, "verified": False}
            journal = bundle / "migration.json"
            self.forge.atomic_text(journal, json.dumps(report | {"status": "copying"}))
            log_path = bundle / "copy.log"
            try:
                paths = ["--", *map(str, sources), str(payload) + "/"]
                with log_path.open("xb") as log:
                    self.forge.run([*argv, "--fsync", *paths], root, lock, log=log)
                self.check_external_writers(sources)
                # --delete is paired with --dry-run exclusively: report extras without removing them.
                changes = self.forge.run([*argv, "--dry-run", "--checksum", "--checksum-choice=sha1",
                                          "--delete", "--itemize-changes", *paths], root, lock)
                if changes.strip():
                    self.forge.atomic_text(bundle / "verification.diff", changes)
                    raise ForgeError("Migration verification found differences")
                report |= {"status": "verified_copy", "verified": True,
                           "warning": "Backup only: absolute Git alternates, workspace paths and build outputs may still reference the original root"}
                self.forge.atomic_text(journal, json.dumps(report))
            except (*EXPECTED_ERRORS, KeyboardInterrupt, SystemExit) as exc:
                self.forge.atomic_text(journal, json.dumps(report | {"status": "incomplete", "error": str(exc)}))
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                raise ForgeError(f"Incomplete migration copy retained at {bundle}: {exc}") from exc
            return report

    def btrfs_action(self, action, name, *, algorithm=None, dry_run=False):
        self.forge.info(name)
        with (nullcontext(None) if dry_run else self.forge.lock()) as lock:
            path = self.forge.path(f"output/{profile_id(name)}")
            if not path.is_dir():
                raise ForgeError(f"No managed output directory: {path}")
            if self.detect_capabilities(path)["filesystem"] != "btrfs":
                raise ForgeError(f"Btrfs {action} requires a Btrfs output directory: {path}")
            if self.forge.has_mount(path, include_root=False):
                raise ForgeError(f"Output contains mounted children: {path}")
            tool = shutil.which("btrfs", path=command_env()["PATH"])
            if not tool:
                raise ForgeError("Install btrfs-progs")
            result = {"action": action, "source": str(path), "dry_run": dry_run}
            if action == "compression":
                command = [tool, "property", "set", "-t", "inode", str(path), "compression", algorithm]
                result |= {"algorithm": algorithm, "existing_files_rewritten": False}
            else:
                try:
                    nested = self.forge.run_host([tool, "subvolume", "list", "-o", str(path)]).strip()
                except ForgeError:  # the subvolume search ioctl needs root; subvolume roots are always inode 256
                    nested = btrfs_nested_subvolumes(path)
                if nested:
                    raise ForgeError("Nested subvolumes are not included in Btrfs snapshots; refusing an incomplete snapshot")
                if path.stat().st_ino != 256:
                    raise ForgeError(f"Not a Btrfs subvolume (create the output as one to snapshot it): {path}")
                destination = self.forge.path(f"output/.native-snapshots/{name}-{uuid4().hex}")
                parent = destination.parent if destination.parent.is_dir() else destination.parent.parent
                if self.detect_capabilities(parent)["mount_id"] != self.detect_capabilities(path)["mount_id"]:
                    raise ForgeError("Btrfs snapshot destination must be on the same mount as the output")
                command = [tool, "subvolume", "snapshot", "-r", str(path), str(destination)]
                result |= {"destination": str(destination), "read_only": True}
            if dry_run:
                return result
            if not self.config.get("managed_only", False):
                raise ForgeError("Btrfs changes require managed_only locking opt-in")
            self.check_external_writers([path])
            if action == "snapshot":
                destination.parent.mkdir(exist_ok=True)
            return result | {"output": self.forge.run(command, path.parent, lock)}

    def execute(self, action, *, scope="all", names=(), dry_run=False, changed_only=False, resume=False,
                probe=False, progress=False, lock_fd=None, volume=None, extent_kib=None):
        if extent_kib is not None and (extent_kib < 4 or extent_kib > 1024 or extent_kib & (extent_kib - 1)):
            raise ForgeError("Extent block size must be a power of two from 4 to 1024 KiB")
        if action == "discard-pending":
            with self.forge.lock():
                pending = self.forge.path("state/deduplication/pending.json")
                if not pending.is_file():
                    raise ForgeError("No interrupted apply journal to discard")
                archived = pending.with_name(f"abandoned-{uuid4().hex}.json")
                pending.rename(archived)
                return {"archived_journal": str(archived), "file_extents_changed": False}
        if action in {"history", "report"}:
            reports = sorted((p for p in self.forge.path("state/deduplication/reports").glob("*.json")
                              if p.is_file() and not p.is_symlink()), reverse=True)
            if action == "report":
                return json.loads(reports[0].read_text()) if reports else {"report": None}
            return [json.loads(path.read_text()) for path in reports]
        roots = self.roots(scope, names)
        if action in {"doctor", "status"}:
            paths = [p for _, _, p in roots] + [self.forge.path("storage"), self.forge.path("output"), self.forge.path("workspaces")]
            if probe:
                with self.forge.lock():
                    capabilities = {str(p): self.detect_capabilities(p, probe=True) for p in paths[-3:]}
            else:
                capabilities = {}
            capabilities.update((str(p), self.detect_capabilities(p)) for p in paths if str(p) not in capabilities)
            report = {"paths": capabilities, "backend": self.backend,
                    "persistent_index": str(self.index), "index_exists": self.index.is_file(),
                    "interrupted_apply": self.forge.path("state/deduplication/pending.json").is_file(),
                    "duperemove_available": shutil.which("duperemove", path=command_env()["PATH"]) is not None}
            if action == "status":
                report["last_report"] = self.execute("report")
            return report
        # Previews change neither source/output nor persistent index; they still take the operation lock.
        dry_run = dry_run or action == "plan"
        persist = self.config.get("persistent_index", True) and not dry_run
        with (self.forge.lock() if lock_fd is None else nullcontext(lock_fd)) as lock:
            pending = self.forge.path("state/deduplication/pending.json")
            if resume:
                if dry_run or not pending.is_file():
                    raise ForgeError("No interrupted apply to resume")
                saved = json.loads(pending.read_text())
                scope, names = saved["scope"], saved["profiles"]
                if saved.get("volume"):
                    volume = self.forge.path(Path(saved["volume"]).relative_to(self.forge.root))
            elif action == "apply" and not dry_run and pending.exists():
                raise ForgeError("An interrupted apply exists; use dedup apply --resume")
            roots = self.roots(scope, names)
            if volume is not None:
                capability = self.detect_capabilities(volume)
                if capability["extent_deduplication"] is False:
                    return {"applied": False, "reason": f"{capability['filesystem']} does not support extent deduplication",
                            **({"recovery": "Use dedup discard-pending --yes to archive this journal"} if resume else {})}
                if not self.config.get("managed_only", False) or not self.config.get("enabled", True):
                    return {"applied": False, "reason": "Automatic apply requires enabled managed-only deduplication"}
                roots = [item for item in roots if self.detect_capabilities(item[2])["mount_id"] == capability["mount_id"]]
            with self.database(persist) as db:
                return self.execute_locked(action, scope, names, dry_run, changed_only, resume, progress, lock, pending, roots, db, volume, extent_kib)

    def execute_locked(self, action, scope, names, dry_run, changed_only, resume, progress, lock, pending, roots, db, volume, extent_kib):
        blocked = []
        if action == "apply" and not dry_run and self.config.get("managed_only", False):
            eligible = []
            for item in roots:
                try:
                    if self.detect_capabilities(item[2])["extent_deduplication"] is not False:
                        self.check_external_writers([item[2]])
                except ForgeError as exc:
                    blocked.append({"path": str(item[2]), "reason": str(exc)})
                else:
                    eligible.append(item)
            roots = eligible
        if blocked and not roots:
            return {"applied": False, "action": action, "reason": "Every selected tree is in use; nothing was changed",
                    "blocked": blocked}
        token, stats = self.scan(db, roots, audit=action == "verify", progress=progress, reuse=action != "verify" and
                                 (changed_only or resume or self.config.get("incremental_scan", True)))
        result = self.create_plan(db, token, roots) | stats | {"action": action, "dry_run": dry_run,
                   "scope": scope, "profiles": list(names), "recorded_at": time.time()}
        if action in {"compare", "plan"}:
            result["matrix"] = self.compare(db, token)
            result["overlap_metric"] = "Whole-file matching logical bytes / smaller eligible dataset bytes"
        if extent_kib is not None:
            result["extent_candidates"] = self.compare_extents(db, token, extent_kib * 1024, progress)
        if action in {"scan", "plan"}:
            result["btrfs_tree_accounting"] = self.extent_profiles(roots)
        if action == "verify":
            result["verified_files"] = db.execute("SELECT COUNT(*) FROM files WHERE seen=?", (token,)).fetchone()[0]
        if action == "apply" and not dry_run:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            excluded = {item["path"] for item in stats["skipped"]}
            self.forge.atomic_text(pending, json.dumps({"scope": scope, "profiles": list(names),
                                                       "volume": str(volume) if volume is not None else None}))
            try:
                result |= self.apply(db, token, [item for item in roots if str(item[2]) not in excluded], result, lock,
                                     progress=progress)
            except (*EXPECTED_ERRORS, KeyboardInterrupt, SystemExit) as exc:
                self.generate_report(result | {"status": "interrupted_or_failed", "error": str(exc) or "Interrupted"})
                raise
            result["blocked"] = blocked + result.get("blocked", [])
        if not dry_run:
            self.generate_report(result)
        if action == "apply" and not dry_run:
            pending.unlink()
        return result

    @staticmethod
    def estimate(roms, source_gb, output_gb, source_reduction, output_reduction, cache_gb, headroom_gb):
        values = (source_gb, output_gb, source_reduction, output_reduction, cache_gb, headroom_gb)
        if not all(0 <= x < float("inf") for x in values) or max(source_reduction, output_reduction) > 100:
            raise ForgeError("Sizes must be finite and nonnegative; reduction must be 0–100 percent")
        source, output = roms * source_gb, roms * output_gb
        optimised_source, optimised_output = source * (1-source_reduction/100), output * (1-output_reduction/100)
        return {"units": "decimal GB", "planning_only": True, "traditional": source + output + cache_gb + headroom_gb,
                "optimised": optimised_source + optimised_output + cache_gb + headroom_gb,
                "sources": optimised_source, "outputs": optimised_output, "caches": cache_gb, "headroom": headroom_gb,
                "potential_savings": source + output - optimised_source - optimised_output}


EXPECTED_ERRORS = (ForgeError, OSError, sqlite3.Error, ValueError)


# Tasks that write sources or outputs take priority over storage maintenance that only rearranges extents.
PREEMPTING_TASKS = ("sync", "build", "switch")
PREEMPTIBLE_TASKS = ("dedup", "scan", "compare")


class TaskSupervisor:
    """Durable FIFO for managed operations; the worker does not belong to the TUI."""

    def __init__(self, forge):
        self.forge = forge

    def connection(self):
        self.forge.config()
        db = self.forge.database("rw")
        with db:
            db.execute('''CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, kind TEXT NOT NULL,
                profile TEXT, state TEXT NOT NULL, created REAL NOT NULL, started REAL, finished REAL,
                attempts INTEGER NOT NULL DEFAULT 0, cancel INTEGER NOT NULL DEFAULT 0, detail TEXT, log TEXT)''')
        db.row_factory = sqlite3.Row
        return db

    def list(self):
        with closing(self.forge.database()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='tasks'").fetchone():
                return []
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM tasks WHERE state IN ('queued','running') UNION ALL "
                    "SELECT * FROM (SELECT * FROM tasks WHERE state NOT IN ('queued','running') ORDER BY created DESC LIMIT 250) "
                    "ORDER BY created DESC")]

    def start(self):
        # ponytail: one sequential worker; durable state is independent of the terminal, not of host shutdown.
        script = str(Path(__file__).resolve())
        log = self.forge.path("logs/task-supervisor.log")
        # Prefer a transient systemd user service: a worker started from a terminal, the TUI or an agent session
        # otherwise lives in that session's cgroup and is killed with it (SIGTERM mid-build, exit 143).
        runner = shutil.which("systemd-run", path=command_env()["PATH"])
        if runner:
            started = subprocess.run([runner, "--user", "--quiet", "--collect", f"--unit=romforge-worker-{uuid4().hex[:12]}",
                                      f"--working-directory={Path(script).parent}", "-p", f"StandardOutput=append:{log}",
                                      "-p", f"StandardError=append:{log}", "--", sys.executable, script,
                                      "--root", str(self.forge.root), "task", "worker"],
                                     stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            if started.returncode == 0:
                return
        with log.open("ab") as stream:
            process = subprocess.Popen([sys.executable, script, "--root", str(self.forge.root), "task", "worker"],
                                       stdin=subprocess.DEVNULL, stdout=stream, stderr=stream, start_new_session=True)
        from threading import Thread
        Thread(target=process.wait, daemon=True).start()

    def operation_busy(self):
        path = self.forge.path("state/.operation.lock")
        if not path.exists():
            return False
        with path.open("rb") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def reconnect(self):
        if any(task["state"] in {"running", "queued"} for task in self.list()):
            with self.forge.path("state/.tasks.lock").open("ab") as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
            self.start()

    def enqueue(self, kind, profile=None, *, start=True):
        if kind not in {"sync", "build", "verify", "switch", "dedup", "scan", "inspect", "compare", "fsck", "overlap", "consolidate"}:
            raise ForgeError(f"Unknown task type: {kind}")
        if kind in {"dedup", "scan"}:
            if profile not in {None, "all", "sources", "outputs"}:
                raise ForgeError(f"{kind} scope must be sources, outputs or all")
            profile = None if profile == "all" else profile
        if kind not in {"dedup", "scan", "compare", "fsck", "overlap", "consolidate"}:
            data = self.forge.info(profile_id(profile or ""))
            if kind == "build":
                if not data["build_configured"]:
                    raise ForgeError("Configure and validate a build recipe first")
                self.forge.build_settings(data, self.forge.profile_data(profile)[1])
        with closing(self.connection()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT id,state FROM tasks WHERE kind=? AND profile IS ? AND state IN ('queued','running')",
                                  (kind, profile)).fetchone()
            if existing:
                task, state = existing
            else:
                task, state = uuid4().hex, "queued"
                db.execute("INSERT INTO tasks(id,kind,profile,state,created) VALUES(?,?,?,'queued',?)",
                           (task, kind, profile, time.time()))
            if kind in PREEMPTING_TASKS:
                # Sources and outputs come first: pause running deduplication (cancel=2 means "requeue afterwards";
                # duperemove's hash file and the dedup journal make the next run resume cheaply) and move queued
                # deduplication behind this task.
                note = f"Paused for {kind} {profile or ''}".strip() + "; resumes afterwards"
                db.execute(f"""UPDATE tasks SET cancel=2, detail=? WHERE state='running' AND cancel=0
                           AND kind IN ({",".join("?" * len(PREEMPTIBLE_TASKS))})""", (note, *PREEMPTIBLE_TASKS))
                db.execute(f"""UPDATE tasks SET created=? WHERE state='queued'
                           AND kind IN ({",".join("?" * len(PREEMPTIBLE_TASKS))})""", (time.time(), *PREEMPTIBLE_TASKS))
        if start:
            self.start()
        return {"task": task, "state": state}

    def cancel(self, task):
        with closing(self.connection()) as db, db:
            changed = db.execute("""UPDATE tasks SET cancel=1, state=CASE WHEN state='queued' THEN 'cancelled' ELSE state END,
                                 finished=CASE WHEN state='queued' THEN ? ELSE finished END
                                 WHERE id=? AND state IN ('queued','running')""", (time.time(), task)).rowcount
        if not changed:
            raise ForgeError("Select a queued or running task")
        return {"cancel_requested": task}

    def retry(self, identifier):
        with closing(self.connection()) as db:
            row = db.execute("SELECT * FROM tasks WHERE id=? AND state IN ('failed','interrupted','cancelled')", (identifier,)).fetchone()
        if row is None:
            raise ForgeError("Select a failed, interrupted, or cancelled task")
        queued = self.enqueue(row["kind"], row["profile"])
        if row["kind"] == "sync" and re.search(r"RESOURCE_EXHAUSTED|check quota|HTTP 429|server rate limit",
                                               row["detail"] or "", re.I):
            with closing(self.connection()) as db, db:
                db.execute("UPDATE tasks SET detail='Queued after server rate limit' WHERE id=? AND state='queued'",
                           (queued["task"],))
        return queued

    def background_limits(self, argv, stream=None):
        """Run deduplication gently: lowest CPU priority and, through a systemd user scope, a memory.high cap.

        memory.high also covers the page cache, so reading ~100 GB of build output cannot fill RAM (under WSL that
        RAM belongs to Windows too and the whole PC stalls). memory.high only throttles, so a process whose own memory
        outgrows it would crawl into swap for days; memory.max (1.5x) and a swap cap end such a run instead.
        """
        section = self.forge.config().get("storage", {}).get("deduplication", {})
        limit = section.get("memory_limit_gb", 6) if isinstance(section, dict) else 6
        if type(limit) not in (int, float) or limit < 0:
            raise ForgeError("[storage.deduplication].memory_limit_gb must be a nonnegative number (0 = no cap)")
        nice = shutil.which("nice", path=command_env()["PATH"])
        argv = [nice, "-n", "19", *argv] if nice else argv
        runner = shutil.which("systemd-run", path=command_env()["PATH"])
        if not limit or runner is None:
            return argv
        probe = subprocess.run([runner, "--user", "--scope", "--quiet", "--collect", "-p", "MemoryHigh=1G", "true"],
                               capture_output=True, text=True, timeout=30)
        if probe.returncode:
            if stream is not None:
                stream.write(f"romforge: no systemd user scope ({probe.stderr.strip()[:200]}); running without a memory cap\n".encode())
                stream.flush()
            return argv
        return [runner, "--user", "--scope", "--quiet", "--collect", "-p", f"MemoryHigh={int(limit * 1024)}M",
                "-p", f"MemoryMax={int(limit * 1536)}M", "-p", f"MemorySwapMax={int(limit * 1024)}M",
                "-p", "CPUWeight=10", "--", *argv]

    def worker(self):
        # At most one worker waits behind the running one: every submission starts a worker, and during a long task
        # they used to pile up. The waiter reads the queue after the running worker exits, so it sees every task
        # submitted while it waited; a task submitted after that starts a worker that becomes the next waiter.
        with self.forge.path("state/.tasks.waiter.lock").open("ab") as waiter:
            try:
                fcntl.flock(waiter, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"worker": "another worker is already waiting"}
            guard = self.forge.path("state/.tasks.lock").open("ab")
            fcntl.flock(guard, fcntl.LOCK_EX)
        with guard, closing(self.connection()) as db:
            # Blocking hand-off avoids losing a submission as the previous worker exits.
            with db:
                for task in db.execute("SELECT id FROM tasks WHERE state='running'"):
                    if self.forge.path(f"logs/task-{task['id']}.json").is_file():
                        db.execute("UPDATE tasks SET state='succeeded',finished=?,detail=NULL WHERE id=?", (time.time(), task["id"]))
                db.execute("""UPDATE tasks SET state=CASE WHEN cancel=1 THEN 'cancelled' WHEN cancel=2 THEN 'queued'
                           WHEN kind='sync' AND attempts<3 THEN 'queued' ELSE 'interrupted' END, cancel=0,
                           finished=?, detail='Previous worker stopped' WHERE state='running'""", (time.time(),))
            while row := db.execute("SELECT * FROM tasks WHERE state='queued' ORDER BY created LIMIT 1").fetchone():
                if self.operation_busy():
                    time.sleep(2)
                    continue
                if row["kind"] in PREEMPTIBLE_TASKS and self.forge.yield_request_active():
                    # A direct command paused deduplication; run other queued work meanwhile, never dedup.
                    other = db.execute(f"""SELECT * FROM tasks WHERE state='queued'
                                       AND kind NOT IN ({",".join("?" * len(PREEMPTIBLE_TASKS))})
                                       ORDER BY created LIMIT 1""", PREEMPTIBLE_TASKS).fetchone()
                    if other is None:
                        time.sleep(2)
                        continue
                    row = other
                identifier = row["id"]
                log = self.forge.path(f"logs/task-{identifier}.log")
                with db:
                    if not db.execute("UPDATE tasks SET state='running',started=?,finished=NULL,attempts=attempts+1,log=? WHERE id=? AND state='queued'",
                                      (time.time(), str(log), identifier)).rowcount:
                        continue
                with log.open("ab") as stream:
                    argv = [sys.executable, str(Path(__file__).resolve()), "--root", str(self.forge.root),
                            "task", "perform", identifier]
                    if row["kind"] in PREEMPTIBLE_TASKS:
                        argv = self.background_limits(argv, stream)
                    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stream,
                                             stderr=stream, pass_fds=(guard.fileno(),),
                                             env=os.environ | {"ROMFORGE_TASK_GUARD": str(guard.fileno())})
                    signalled = False
                    while True:
                        try:
                            code = child.wait(timeout=1)
                            break
                        except subprocess.TimeoutExpired:
                            if not signalled and db.execute("SELECT cancel FROM tasks WHERE id=?", (identifier,)).fetchone()[0]:
                                child.terminate()
                                signalled = True
                    cancelled = db.execute("SELECT cancel FROM tasks WHERE id=?", (identifier,)).fetchone()[0]
                with log.open("rb") as stream:
                    stream.seek(max(0, log.stat().st_size - 16384))
                    tail = stream.read().decode(errors="replace").strip()
                diagnostic = tail
                if row["kind"] == "sync":
                    state_file = self.forge.path(f"manifests/{row['profile']}/sync.json")
                    if state_file.is_file():
                        try:
                            previous = json.loads(state_file.read_text()).get("log", "")
                        except EXPECTED_ERRORS:
                            previous = ""
                        sync_log = self.forge.path(f"logs/{Path(previous).name}")
                        if previous and sync_log.is_file() and str(sync_log) == previous and sync_log.stat().st_mtime >= row["created"]:
                            with sync_log.open("rb") as stream:
                                stream.seek(max(0, sync_log.stat().st_size - 32768))
                                diagnostic += "\n" + stream.read().decode(errors="replace")
                # Server quota (googlesource RESOURCE_EXHAUSTED / HTTP 429) clears with time, so it gets more
                # attempts and a longer, growing pause than ordinary network drops.
                throttled = bool(re.search(r"RESOURCE_EXHAUSTED|check quota|HTTP 429|Too Many Requests|rate limit",
                                           diagnostic, re.I))
                transient = throttled or bool(re.search(
                    r"Could not resolve host|Connection timed out|Connection reset|HTTP (502|503|504)|early EOF|"
                    r"RPC failed|unexpected disconnect|remote end hung up", diagnostic, re.I))
                conflict = "holds the operation lock" in tail
                retry = row["kind"] == "sync" and transient and row["attempts"] + 1 < (5 if throttled else 3)
                preempted = cancelled == 2
                state = ("succeeded" if not code else "queued" if preempted else "cancelled" if cancelled
                         else "queued" if conflict or retry else "failed")
                if preempted:
                    with db:  # back of the queue, behind the sync or build that paused it
                        db.execute("UPDATE tasks SET state='queued',cancel=0,created=?,attempts=attempts-1 WHERE id=?",
                                   (time.time(), identifier))
                    continue
                with db:
                    db.execute("UPDATE tasks SET state=?,finished=?,detail=?,attempts=attempts-? WHERE id=?",
                               (state, time.time(), None if not code else (tail[tail.rfind("romforge: "):][:2000] if "romforge: " in tail
                                else tail.splitlines()[-1][:400] if tail else f"Exit {code}"),
                                int(conflict), identifier))
                if state == "queued":
                    attempt = row["attempts"] + 1  # row was read before this attempt was counted
                    pause = 300 * attempt if throttled and retry else 30 if retry else 5
                    with db:
                        db.execute("UPDATE tasks SET detail=? WHERE id=?", (
                            f"Retrying in {pause // 60 or pause} {'min' if pause >= 60 else 's'} "
                            f"({'server rate limit' if throttled else 'network error'})" if retry else None, identifier))
                    time.sleep(pause)
        return {}

    def perform(self, identifier):
        if os.environ.get("ROMFORGE_TASK_GUARD") is None:
            raise ForgeError("Tasks are executed by the background supervisor")
        if not re.fullmatch(r"[0-9a-f]{32}", identifier):
            raise ForgeError("Invalid task ID")
        with closing(self.connection()) as db:
            row = db.execute("SELECT * FROM tasks WHERE id=? AND state='running'", (identifier,)).fetchone()
        if row is None:
            raise ForgeError("Task is not running")
        kind, profile = row["kind"], row["profile"]
        if kind == "overlap":
            result = RepositoryIndex(self.forge).analyse(objects=True, progress=True)["summary"]
        elif kind == "consolidate":
            with self.forge.lock():
                result = self.forge.consolidate_packs(progress=True)
        elif kind in {"dedup", "scan", "compare"}:
            manager = DeduplicationManager(self.forge)
            scope = profile if profile in {"sources", "outputs"} else "all"  # task start dedup [sources|outputs]
            try:
                result = manager.execute("apply" if kind == "dedup" else kind, scope=scope, progress=True)
            except ForgeError as exc:
                if kind != "dedup" or "interrupted apply exists" not in str(exc):
                    raise
                # A sync or build paused the previous run: continue from its journal (it revalidates every file).
                result = manager.execute("apply", scope=scope, resume=True, progress=True)
        elif kind == "fsck":
            result = self.forge.fsck()
        elif kind == "inspect":
            result = self.forge.local_manifest("inspect", profile)
        elif kind == "sync":
            jobs = None
            if "server rate limit" in (row["detail"] or ""):
                # Back off parallelism after each quota rejection: 16 -> 8 -> 4 -> 2.
                jobs = max(2, self.forge.info(profile)["sync_jobs"] >> max(1, row["attempts"]))
            result = self.forge.sync(profile, jobs=jobs)
            if jobs:
                result["jobs"] = jobs
            result |= self.forge.verify(profile)
            try:  # Keep the repository index current after every verified sync (summary only; cheap and read-only).
                RepositoryIndex(self.forge).analyse()
            except EXPECTED_ERRORS as exc:
                print(f"romforge: repository index not refreshed: {exc}", file=sys.stderr)
            try:  # Store any pack this sync downloaded that another ROM already holds only once.
                with self.forge.lock():
                    result["consolidated"] = self.forge.consolidate_packs()
            except EXPECTED_ERRORS + (OSError,) as exc:
                print(f"romforge: identical packs not consolidated: {exc}", file=sys.stderr)
        else:
            result = getattr(self.forge, kind)(profile)
        self.forge.atomic_text(self.forge.path(f"logs/task-{identifier}.json"), json.dumps(result))
        return {"task": identifier, "completed": True}

    def result(self, identifier):
        if not re.fullmatch(r"[0-9a-f]{32}", identifier):
            raise ForgeError("Invalid task ID")
        return json.loads(self.forge.path(f"logs/task-{identifier}.json").read_text())


def tui(forge):
    try:
        from rich.text import Text
        from textual import work
        from textual.app import App, ComposeResult
        from textual.binding import Binding
        from textual.containers import Horizontal, VerticalScroll
        from textual.screen import ModalScreen
        from textual.widgets import Button, DataTable, Footer, Input, Label, ProgressBar, RichLog, Select, Static, TextArea
    except ImportError as exc:
        raise ForgeError("The TUI requires Textual and Rich. Install them or run with --help for CLI commands.") from exc

    tasks = TaskSupervisor(forge)
    sections = ("Overview", "ROMs", "Sync", "Builds", "Queue", "Storage", "Deduplication", "Manifests", "Repositories",
                "Releases", "Activity", "Diagnostics", "Settings")

    def size(number):
        return f"{number / 1024**3:,.1f} GiB"

    class Form(ModalScreen):
        def __init__(self, title, fields=(), submit="Save", choices=None, on_change=None):
            super().__init__()
            self.title_text, self.fields, self.submit = title, fields, submit
            self.choices, self.on_change = choices or {}, on_change

        def compose(self):
            wide = any(key == "xml" for key, _, _ in self.fields)
            with VerticalScroll(classes="dialog wide" if wide else "dialog"):
                yield Label(self.title_text, classes="heading", markup=False)
                for key, label, value in self.fields:
                    yield Label(label, markup=False)
                    if key in self.choices:
                        yield Select([(choice, choice) for choice in self.choices[key]], value=value,
                                     allow_blank=False, id=f"field-{key}")
                    elif key in {"setup-command", "build-command", "xml"}:
                        yield TextArea(value, id=f"field-{key}", classes="xml" if key == "xml" else "recipe")
                    else:
                        yield Input(value=value, id=f"field-{key}")
                with Horizontal(classes="actions"):
                    yield Button(self.submit, variant="primary", id="submit-form")
                    yield Button("Cancel", id="cancel-form")

        def on_select_changed(self, event):
            if self.on_change is not None:
                self.on_change(event.select.id.removeprefix("field-"), event.value)

        def on_button_pressed(self, event):
            if event.button.id not in {"submit-form", "cancel-form"}:
                return
            if event.button.id != "submit-form":
                self.dismiss(None)
                return
            self.dismiss({key: widget.text if isinstance(widget := self.query_one(f"#field-{key}"), TextArea)
                         else widget.value for key, _, _ in self.fields})

        BINDINGS = [("escape", "dismiss", "Cancel")]

    class Dashboard(App):
        TITLE = "ROMForge"
        BINDINGS = [Binding("ctrl+q", "quit", "Exit"), Binding("f1", "help", "Help"),
                    Binding("ctrl+r", "refresh_page", "Refresh")]
        CSS = """
        Screen { background: $background; }
        #frame { height: 1fr; }
        #sidebar { width: 22; padding: 1 1; background: $surface; }
        #sidebar Button { width: 100%; min-width: 0; height: 1; border: none; margin-bottom: 1; }
        #brand { color: $accent; text-style: bold; margin-bottom: 1; }
        #main { width: 1fr; padding: 1 2; }
        .heading { text-style: bold; color: $accent; margin-bottom: 1; }
        #summary { margin-bottom: 1; }
        #table { height: auto; max-height: 14; margin-bottom: 1; }
        .actions { height: auto; min-height: 3; overflow-x: auto; }
        .actions Button { margin-right: 1; }
        #viewer { height: 15; border-top: solid $primary; }
        #progress { height: 1; }
        #search { margin-top: 1; }
        #rom-select { width: 40; max-width: 100%; margin-bottom: 1; }
        Form { align: center middle; }
        .dialog { width: 70; max-width: 95%; height: auto; max-height: 90%; padding: 1 2; background: $surface; border: solid $primary; }
        .recipe { height: 5; }
        .xml { height: 24; }
        .dialog.wide { width: 120; }
        .compact #sidebar { width: 14; padding: 0 1; }
        .compact #main { padding: 0 1; }
        """

        def __init__(self):
            super().__init__()
            self.page = "Overview"
            self.profile = None
            self.selected_task = None
            self.last_log = None
            self.busy = False
            self.boot_refresh = True
            self.rows = []
            self.activity_log = None

        def compose(self) -> ComposeResult:
            with Horizontal(id="frame"):
                with VerticalScroll(id="sidebar"):
                    yield Static("ROMForge", id="brand")
                    for page in sections:
                        yield Button(page, id=f"nav-{page.lower()}", variant="primary" if page == self.page else "default")
                with VerticalScroll(id="main"):
                    yield Static(id="title", classes="heading", markup=False)
                    yield Select([], prompt="Select ROM", allow_blank=True, id="rom-select")
                    yield Static(id="summary", markup=False)
                    yield Input(placeholder="Filter profiles, tasks, or log lines", id="search")
                    yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
                    yield ProgressBar(total=None, show_eta=False, id="progress")
                    with Horizontal(id="actions", classes="actions"):
                        yield Button("Initialize root", id="do-init")
                    yield RichLog(id="viewer", markup=False, wrap=True, max_lines=500)
            yield Footer()

        def on_mount(self):
            preferences = forge.path("state/tui.json")
            if preferences.is_file():
                try:
                    theme = json.loads(preferences.read_text()).get("theme")
                    if theme in self.available_themes:
                        self.theme = theme
                except EXPECTED_ERRORS:
                    pass
            self.action_refresh_page()
            self.set_interval(2, self.tick)

        def on_resize(self, event):
            self.set_class(event.size.width < 78, "compact")

        def action_help(self):
            self.push_screen(Form("Tab moves between controls. Enter selects a row or activates a button. "
                                  "Sync and build jobs continue when the dashboard closes. Ctrl+R refreshes.", submit="Close"))

        def action_refresh_page(self):
            self.activity_log = None
            self.load(self.page, self.profile, self.boot_refresh)
            self.boot_refresh = False

        def tick(self):
            if (not self.busy and not isinstance(self.screen, Form) and self.activity_log is None
                    and self.page in {"Overview", "Sync", "Builds", "Queue", "Activity"}):
                self.action_refresh_page()

        @work(thread=True, group="page", exclusive=True, exit_on_error=False)
        def load(self, page, profile, reconnect):
            from textual.worker import get_current_worker
            worker = get_current_worker()
            try:
                if reconnect:
                    tasks.reconnect()
                model = self.read_page(page, profile)
            except EXPECTED_ERRORS as exc:
                model = (str(exc), [], [], [("init", "Initialize root")] if not forge.path("config.toml").exists() else [], [], None)
            if not worker.is_cancelled:
                self.call_from_thread(self.render_page, page, model)

        def read_page(self, page, profile):
            profiles = forge.list()
            live = tasks.list()
            valid = [p for p in profiles if "error" not in p]
            selected = next((p for p in valid if p["id"] == profile), valid[0] if valid else None)
            self.rom_choices = ([(p["name"], p["id"]) for p in valid], selected["id"] if selected else None)
            actions, rows, columns, lines = [], [], [], []
            summary, progress = "", None
            if page in {"Overview", "ROMs"}:
                _, _, free = shutil.disk_usage(forge.root)
                running = sum(t["state"] == "running" for t in live)
                queued = sum(t["state"] == "queued" for t in live)
                host = "WSL2" if "microsoft" in os.uname().release.lower() else "Linux"
                external = " · external operation holds lock" if not running and tasks.operation_busy() else ""
                summary = f"{host}  ·  {len(profiles)} registered  ·  {running} running  ·  {queued} queued  ·  {size(free)} free{external}"
                try:
                    import psutil
                    mem = psutil.virtual_memory()
                    summary += f"\nCPU {psutil.cpu_percent():g}%  ·  RAM {size(mem.used)} / {size(mem.total)}"
                except ImportError:
                    pass
                columns = ["ROM", "Branch", "Device", "State"]
                for p in profiles:
                    name = p["id"]
                    state_file = forge.path(f"manifests/{name}/sync.json")
                    state = "Invalid profile" if "error" in p else "Registered"
                    if state_file.is_file() and "error" not in p:
                        try:
                            forge.sync_state(name)
                        except EXPECTED_ERRORS:
                            state = "Sync required"
                        else:
                            materialized = not forge.single() or forge.owner(forge.workspace(name)) == name
                            state = ("Not materialized" if not materialized else "Synced · recipe configured"
                                     if p.get("build_configured") else "Synced · configure build")
                    active = next((t for t in live if t["profile"] == name and t["state"] in {"running", "queued"}), None)
                    failed = next((t for t in live if t["profile"] == name and t["kind"] in {"sync", "build"}), None)
                    if active:
                        state = f"{active['kind'].title()} · {active['state']}"
                    elif failed and failed["state"] == "failed":
                        state += f" · {failed['kind']} failed"
                    rows.append((name, p.get("name", name), p.get("branch", "—"), p.get("device", "—"), state))
                actions = [("register", "Register"), ("register-file", "Register TOML")]
                if selected:
                    summary += f"\nSelected: {selected['name']} · Android {selected.get('android_version') or 'unspecified'}"
                    if page == "ROMs":
                        summary += (f"\nManifest: {selected['manifest_url']}\nVariant: {selected['variant'] or 'not configured'}"
                                    f" · Sync jobs: {selected['sync_jobs']} · {forge.status()['workspace_mode']} workspace")
                    actions += [("configure", "Configure"), ("sync", "Sync"), ("verify", "Verify"), ("switch", "Switch")]
                    if selected.get("build_configured"):
                        actions.append(("build", "Build"))
                    if page == "ROMs":
                        actions.append(("unregister", "Unregister"))
                if page == "Overview":
                    lines = [f"{t['kind'].title()} {t['profile'] or 'all profiles'} · {t['state']}" for t in live[:5]]
            elif page in {"Queue", "Sync", "Builds", "Activity"}:
                visible = [t for t in live if page not in {"Sync", "Builds"} or t["kind"] == {"Sync":"sync", "Builds":"build"}[page]]
                columns = ["Operation", "ROM", "State", "Attempts", "Elapsed"]
                for t in visible:
                    elapsed = int((t["finished"] or time.time()) - t["started"]) if t["started"] else None
                    rows.append((t["id"], t["kind"], t["profile"] or "All", t["state"], str(t["attempts"]),
                                 f"{elapsed // 60:02}:{elapsed % 60:02}" if elapsed is not None else "—"))
                summary = f"{len(visible)} recorded tasks · {sum(t['state']=='running' for t in visible)} running"
                if page in {"Sync", "Builds"} and selected:
                    summary += f"\nSelected ROM: {selected['name']} (change in ROMs)"
                    if page == "Sync" or selected.get("build_configured"):
                        actions.append(("sync" if page == "Sync" else "build", "Queue sync" if page == "Sync" else "Queue build"))
                    else:
                        actions.append(("configure", "Configure build"))
                    if page == "Sync" and len(valid) > 1:
                        actions.append(("sync-all", "Queue all ROMs"))
                default_task = next((t for t in visible if t["state"] == "running"), visible[0] if visible else None)
                task = next((t for t in visible if t["id"] == self.selected_task), default_task)
                if task:
                    if task["state"] == "succeeded":
                        actions.append(("task-result", "Results"))
                    if task["state"] in {"queued", "running"}:
                        actions.append(("cancel-task", "Cancel task"))
                    if task["state"] in {"failed", "cancelled", "interrupted"}:
                        actions.append(("retry-task", "Retry task"))
                    if task.get("detail"):
                        summary += "\n" + task["detail"]
                    if task["state"] == "running":
                        progress = -1
                        try:
                            import psutil
                            memory = psutil.virtual_memory()
                            summary += f"\nCPU {psutil.cpu_percent():g}% · RAM {size(memory.used)} / {size(memory.total)}"
                        except ImportError:
                            pass
                    path = self.task_log(task)
                    if path:
                        lines = self.read_log(path)
                        # Only consume progress explicitly emitted by Repo or the compiler, never estimate it.
                        matches = re.findall(r"(?:Checking out|Syncing):\s+\d+%\s*\((\d+)/(\d+)\)|\[\s*(\d+)%\s+\d+/\d+\]", "\n".join(lines))
                        if matches and progress == -1:
                            done, total, percent = matches[-1]
                            progress = int(percent) if percent else int(done) * 100 / max(1, int(total))
                if page == "Activity" and selected:
                    columns = ["Activity", "ROM", "State / type", "Attempts", "Elapsed"]
                    rows += [(Path(file).name, Path(file).name, selected["name"],
                              "Sync log" if "-sync-" in Path(file).name else "Build log", "—", "—")
                             for file in forge.logs(selected["id"])]
            elif page in {"Storage", "Deduplication"}:
                fs = forge.filesystem()
                total, used, free = shutil.disk_usage(forge.root)
                summary = f"{size(used)} used of {size(total)} · {size(free)} free\n{fs} · "
                summary += "native extents unavailable" if fs not in {"btrfs", "xfs"} else "native support checked before apply"
                manager = DeduplicationManager(forge)
                report = manager.execute("report")
                if report.get("whole_file_potential_logical_bytes") is not None:
                    summary += f"\nCandidate duplicate bytes: {size(report['whole_file_potential_logical_bytes'])} (not reclaimed space)"
                if page == "Storage":
                    actions = [("usage", "Measure storage"), ("cleanup", "Preview cleanup")]
                    if selected and selected.get("build_configured"):
                        actions.append(("archive", "Archive ROM output"))
                else:
                    actions = [("scan", "Queue scan"), ("dedup", "Queue dedup"), ("compare", "Compare ROMs")]
                    if forge.path("state/deduplication/pending.json").is_file():
                        actions.append(("discard", "Archive stuck journal"))
            elif page == "Manifests":
                summary = f"Managed overlays for {selected['name']}" if selected else "Register a ROM first."
                if selected:
                    source = forge.local_manifest("source-info", selected["id"])
                    owned = set(source["files"]) if source else set()
                    if source:
                        summary += (f"\nGit source: {source['url']}  ·  branch {source['branch']}  ·  "
                                    f"commit {source['commit'][:12]}")
                    columns = ["Local manifest", "Source"]
                    rows = [(filename, filename, f"Git · {source['branch']}" if filename in owned else "Imported")
                            for filename in forge.local_manifest("list", selected["id"])]
                    # Files skipped from the Git source stay listed so they can be included again.
                    listed = {row[0] for row in rows}
                    rows += [(filename, filename, f"Git · {source['branch']} · excluded")
                             for filename in (source or {}).get("exclude", []) if filename not in listed]
                    if source and source.get("exclude"):
                        summary += f"\nExcluded from the repo: {', '.join(source['exclude'])}"
                    actions = [("manifest-git", "From Git repo")]
                    if source:
                        actions += [("manifest-update", "Update from repo"), ("manifest-exclude", "Exclude / include")]
                    actions += [("import", "Import XML"), ("edit-manifest", "Edit XML"),
                                ("remove-manifest", "Remove XML"), ("inspect", "Resolve manifest")]
            elif page == "Repositories":
                report = RepositoryIndex(forge).latest()
                actions = [("repos-refresh", "Refresh index"), ("overlap", "Measure fork overlap"), ("consolidate", "Merge identical packs"),
                           ("repos-view", "Show forks" if getattr(self, "repo_view", "repos") == "repos" else "Show repositories")]
                if report is None:
                    summary = "No repository index yet. Refresh index resolves every ROM manifest (read-only)."
                else:
                    sm = report["summary"]
                    age = int((time.time() - report["generated"]) / 60)
                    summary = (f"{sm['registered_roms']} ROMs · {sm['project_entries']} projects · "
                               f"{sm['unique_repository_urls']} repositories ({sm['shared_repository_urls']} shared) · "
                               f"updated {age} min ago\n"
                               f"Exact matches {sm['exact_matches']} · other revision {sm['same_repository_different_revision']} · "
                               f"other path {sm['same_repository_different_path']} · ROM-specific {sm['rom_specific']} · "
                               f"forked paths {sm['forked_paths']} · unresolved {sm['unresolved']}\n"
                               f"Source reuse via shared store: {size(sm['shared_url_reuse_bytes'])}"
                               + (f" · fork pack data also present in another ROM: {size(sm['fork_object_overlap_bytes'])}"
                                  if sm.get("fork_object_overlap_bytes") is not None else " · fork overlap not measured"))
                    roms = sorted(report["roms"])
                    label = {"exact": "✓ exact", "different_revision": "≈ other rev", "different_path": "↔ other path",
                             "rom_specific": "● only"}
                    if getattr(self, "repo_view", "repos") == "repos":
                        columns = ["Repository", *roms, "Shared store"]
                        for repo in report["repositories"]:
                            rows.append((repo["url"], repo["url"].split("://", 1)[-1],
                                         *(label.get(repo["status"].get(rom), "—") for rom in roms),
                                         size(repo["shared_store_bytes"]) if repo["shared_store_bytes"] else ""))
                    else:
                        columns = ["Path", *roms, "Objects held elsewhere"]
                        for fork in report["forks"]:
                            by_rom = {v["rom"]: v["url"].split("://", 1)[-1] for v in fork["variants"]}
                            measured = fork.get("objects") or {}
                            held = ", ".join(f"{rom} {size(v['already_held_elsewhere_bytes'])}/{size(v['own_packed_bytes'])}"
                                             for rom, v in measured.items()) or "not measured"
                            rows.append(("fork:" + fork["path"], fork["path"], *(by_rom.get(rom, "—") for rom in roms), held))
            elif page == "Releases":
                summary = "Artifacts from successful managed builds"
                if selected:
                    columns = ["Build", "Status", "Artifacts"]
                    for record in forge.history(selected["id"]):
                        rows.append((record["id"], record["id"], record["result"], record.get("release") or "—"))
                    if any(r[3] != "—" for r in rows):
                        actions = [("ota", "Generate OTA metadata"), ("publish", "Preview upload")]
            elif page == "Diagnostics":
                summary = f"Root: {forge.root}\nWorkspace transition: " + ("recovery pending" if forge.transition().exists() else "none pending")
                actions = [("doctor", "Run checks"), ("fsck", "Check Git objects")]
                if forge.transition().exists():
                    actions.append(("repair", "Preview repair"))
            elif page == "Settings":
                config = forge.config()
                summary = f"Root: {forge.root}\nWorkspace mode: {config.get('workspace_mode', 'independent')}"
                summary += f"\nShared Git objects: {'enabled' if config.get('repo', {}).get('shared_objects') else 'disabled'}"
                keys = forge.signing_keys_git("info")
                if keys["source"]:
                    summary += (f"\nSigning keys (all ROMs): {keys['source']} · {keys['branch']} @ {keys['commit']}"
                                f" · {keys['private_keys']} private keys{'' if keys.get('keys_mk') else ' · no keys.mk'}")
                elif keys["private_keys"]:
                    summary += f"\nSigning keys (all ROMs): {keys['private_keys']} private keys in {keys['path']}"
                else:
                    summary += "\nSigning keys: none (builds use AOSP test keys)"
                auto = forge.auto_dedup()
                summary += "\nAutomatic dedup after builds: " + (f"on ({auto['scope']})" if auto["auto_after_build"] else "off")
                actions = [("settings", "Preferences"),
                           ("auto-dedup-off", "Disable auto dedup") if auto["auto_after_build"] else ("auto-dedup-on", "Enable auto dedup"),
                           ("keys-git", "Signing keys from Git")]
                if keys["source"]:
                    actions.append(("keys-update", "Update signing keys"))
                try:
                    uploads = forge.upload_status()
                except EXPECTED_ERRORS as exc:
                    summary += f"\nUploads: {exc}"
                else:
                    if not uploads["remote"]:
                        summary += "\nUploads: off (set [upload] remote in config.toml)"
                    else:
                        last = next((r for r in reversed(uploads["recent"])), None)
                        summary += (f"\nUploads: {uploads['remote']}{' (automatic)' if uploads['auto_after_build'] else ''}"
                                    f" · {'uploading' if uploads['uploading'] else 'idle'} · {len(uploads['pending'])} pending"
                                    + (f" · last: {last['result']} {last['file']}" if last else "")
                                    + ("" if uploads["rclone"] or uploads["windows"] else " · rclone missing"))
                        if uploads["pending"] and not uploads["uploading"]:
                            actions.append(("upload-start", "Upload pending ROMs"))
            return summary, columns, rows, actions, lines, progress

        def task_log(self, task):
            paths = []
            if task["profile"] and task["kind"] in {"sync", "build"}:
                for entry in forge.logs(task["profile"]):
                    path = Path(entry)
                    if f"-{task['kind']}-" in path.name and not path.is_symlink() and path.stat().st_mtime >= (task["started"] or task["created"]):
                        paths.append(path)
            if task["state"] == "running" and paths:
                return max(paths, key=lambda p: p.stat().st_mtime)
            if task.get("log"):
                return forge.path(f"logs/{Path(task['log']).name}")
            return None

        @staticmethod
        def read_log(path):
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 65536))
                return stream.read().decode(errors="replace").splitlines()[-250:]

        def render_page(self, page, model):
            if page != self.page:
                return
            summary, columns, rows, actions, lines, progress = model
            self.query_one("#title", Static).update(page)
            self.query_one("#summary", Static).update(summary)
            choices, chosen = getattr(self, "rom_choices", ([], None))
            picker = self.query_one("#rom-select", Select)
            picker.display = page in self.rom_pages and len(choices) > 1
            with picker.prevent(Select.Changed):
                if getattr(self, "shown_choices", None) != choices:
                    picker.set_options(choices)
                    self.shown_choices = choices
                if chosen is not None and picker.value != chosen:
                    picker.value = chosen
            self.rows = rows
            self.columns = columns
            self.lines = lines
            self.render_rows()
            bar = self.query_one("#progress", ProgressBar)
            bar.display = progress is not None
            bar.update(total=None if progress == -1 else 100, progress=0 if progress in {None, -1} else progress)
            self.render_actions(actions)

        @work(exclusive=True, group="actions")
        async def render_actions(self, actions):
            box = self.query_one("#actions", Horizontal)
            if [(child.id, str(child.label)) for child in box.children] == [(f"do-{key}", title) for key, title in actions]:
                return
            await box.remove_children()
            await box.mount(*(Button(title, id=f"do-{key}", variant="primary" if index == 0 else "default")
                              for index, (key, title) in enumerate(actions)))

        def render_rows(self):
            table = self.query_one(DataTable)
            current = table.cursor_row
            table.clear(columns=True)
            table.display = bool(self.columns)
            table.add_columns(*self.columns)
            search = self.query_one("#search", Input).value.casefold()
            page, column, reverse = getattr(self, "sort_order", (None, None, False))
            rows = self.rows
            if page == self.page and column <= len(self.columns):
                rows = sorted(rows, key=lambda row: str(row[column]).casefold(), reverse=reverse)
            for key, *cells in rows:
                if search and not any(search in str(cell).casefold() for cell in cells):
                    continue
                table.add_row(*(Text(str(cell), style="green" if str(cell) in {"succeeded", "running"} else
                                    "red" if "failed" in str(cell) else "") for cell in cells), key=key)
            if table.row_count:
                table.move_cursor(row=min(current, table.row_count - 1))
            viewer = self.query_one("#viewer", RichLog)
            lines = [line for line in self.lines if not search or search in line.casefold()]
            if lines != self.last_log:
                viewer.clear()
                for line in lines:
                    viewer.write(Text(line))
                self.last_log = lines
            viewer.display = bool(lines)

        def on_input_changed(self, event):
            if event.input.id == "search" and hasattr(self, "columns"):
                self.render_rows()

        def on_data_table_row_selected(self, event):
            key = event.row_key.value
            if self.page in {"Overview", "ROMs"}:
                self.profile = key
                self.page = "ROMs"
            elif self.page == "Activity" and key.endswith(".log"):
                profile = self.current_profile()
                self.run_operation("ROM log", lambda: forge.live_log(profile, key), after=self.open_log)
                return
            elif self.page in {"Queue", "Sync", "Builds", "Activity"}:
                self.selected_task = key
            elif self.page == "Repositories":
                report = RepositoryIndex(forge).latest() or {"repositories": [], "forks": []}
                if key.startswith("fork:"):
                    record = next((f for f in report["forks"] if f["path"] == key[5:]), None)
                else:
                    record = next(({"url": r["url"], "roms": r["roms"], "projects": [
                        {k: e[k] for k in ("rom", "path", "name", "remote", "revision", "commit", "groups")}
                        for e in r["entries"]]} for r in report["repositories"] if r["url"] == key), None)
                self.run_operation("Repository usage", lambda: record or {"error": "No longer in the index"})
                return
            elif self.page == "Manifests":
                self.run_operation("Local manifest", lambda: forge.path(f"manifests/{self.current_profile()}/local_manifests/{key}").read_text())
                return
            elif self.page == "Releases":
                def record():
                    value = next((r for r in forge.history(self.current_profile()) if r["id"] == key), None)
                    if value is None:
                        raise ForgeError("Build record no longer exists")
                    return value
                self.run_operation("Build record", record)
                return
            self.action_refresh_page()

        rom_pages = {"ROMs", "Sync", "Builds", "Storage", "Manifests", "Releases", "Activity"}

        def on_select_changed(self, event):
            if event.select.id == "rom-select" and isinstance(event.value, str) and event.value != self.profile:
                self.profile = event.value
                self.action_refresh_page()

        def on_data_table_header_selected(self, event):
            column = event.column_index + 1
            previous = getattr(self, "sort_order", (None, None, False))
            self.sort_order = (self.page, column, not previous[2] if previous[:2] == (self.page, column) else False)
            self.render_rows()

        def current_profile(self):
            valid = [p["id"] for p in forge.list() if "error" not in p]
            return self.profile if self.profile in valid else valid[0] if valid else None

        def show_result(self, title, result):
            self.query_one("#summary", Static).update(title)
            viewer = self.query_one("#viewer", RichLog)
            viewer.clear()
            lines = []
            def show(record, indent=""):
                if isinstance(record, dict):
                    for key, value in record.items():
                        lines.append(f"{indent}{key.replace('_', ' ').title()}")
                        show(value, indent + "  ")
                elif isinstance(record, list):
                    for value in record:
                        show(value, indent)
                else:
                    lines.extend(indent + line for line in str(record if record is not None else "Unavailable").splitlines())
            show(result)
            self.lines = lines[-500:]
            for line in self.lines:
                viewer.write(Text(line))
            viewer.display = True
            self.last_log = None
            if self.page in {"Queue", "Sync", "Builds", "Activity"}:
                self.activity_log = title

        @work(thread=True, group="backend", exit_on_error=False)
        def operation(self, title, callback, *, refresh=False, after=None):
            try:
                result = callback()
            except EXPECTED_ERRORS as exc:
                self.call_from_thread(self.notify, str(exc), title=title, severity="error")
            else:
                if after:
                    self.call_from_thread(after, result)
                elif not refresh:
                    self.call_from_thread(self.show_result, title, result)
                else:
                    self.call_from_thread(self.notify, title)
            finally:
                self.call_from_thread(self.end_operation, refresh)

        def end_operation(self, refresh):
            self.busy = False
            if refresh:
                self.action_refresh_page()

        def run_operation(self, title, callback, **options):
            if self.busy:
                running = self.busy if isinstance(self.busy, str) else "another request"
                self.notify(f"Still running: {running}. Try again when it finishes.", severity="warning")
                return
            self.busy = title
            self.operation(title, callback, **options)

        def confirm(self, message, callback):
            self.push_screen(Form(message, submit="Confirm"), lambda value: callback() if value is not None else None)

        def profile_editor(self, name):
            data = forge.profile_data(name)[1] if name else {}
            entries = (("rom", "id", "Profile ID", ""), ("rom", "name", "Display name", ""),
                       ("rom", "android_version", "Android version", ""), ("manifest", "url", "Manifest URL", ""),
                       ("manifest", "branch", "Manifest branch", ""), ("device", "codename", "Device codename", "amethyst"),
                       ("sync", "jobs", "Sync jobs", os.cpu_count() or 4), ("build", "product", "Build product", ""),
                       ("build", "variant", "Build variant", "userdebug"), ("build", "release", "Build release (optional)", ""),
                       ("build", "environment", "Environment script (optional)", ""),
                       ("build", "setup_command", "Setup command", ""), ("build", "build_command", "Build command", ""),
                       ("build", "flags", "Extra build flags, put in the product makefile (e.g. WITH_GMS=true; "
                        "TARGET_BOOT_ANIMATION_RES=1080). Empty = none", {}),
                       ("cache", "ccache", "Compiler cache (ccache)", False))
            def shown(group, key, default):
                value = data.get(group, {}).get(key, default)
                if isinstance(default, dict):
                    return "; ".join(f"{k}={str(v).lower() if isinstance(v, bool) else v}" for k, v in value.items())
                return str(value).lower() if isinstance(default, bool) else str(value)
            fields = [(key.replace("_", "-"), label, shown(group, key, default)) for group, key, label, default in entries]
            def save(values):
                identifier = profile_id(values["id"].strip())
                if name and identifier != name:
                    raise ForgeError("Cannot rename an existing profile")
                path = forge.path(f"profiles/{identifier}.toml")
                with forge.profile_lock():
                    if name is None and path.exists():
                        raise ForgeError("Profile file already exists; register it from the existing file option")
                    if name and forge.profile_data(name)[1] != data:
                        raise ForgeError("Profile changed while editing; reopen the form")
                    merged = {key: dict(value) if isinstance(value, dict) else value for key, value in data.items()}
                    for group, key, _, default in entries:
                        value = values[key.replace("_", "-")].strip()
                        if group == "build" and not (values["product"] or values["setup-command"] or values["build-command"] or "build" in data):
                            continue
                        table = merged.setdefault(group, {})
                        if isinstance(default, dict):
                            table.pop(key, None)
                            if value:
                                table[key] = parse_build_flags(value)
                        elif not value and key in {"android_version", "release", "environment"}:
                            table.pop(key, None)
                        elif isinstance(default, bool):
                            if value not in {"true", "false"}:
                                raise ForgeError("Cache setting must be true or false")
                            table[key] = value == "true"
                        else:
                            table[key] = int(value) if type(default) is int else value
                    profile = forge.profile(identifier, (path, merged))
                    if profile["build_configured"]:
                        forge.build_settings(profile, merged)
                    forge.atomic_text(path, toml_text(merged))
                if name is None:
                    return forge.add(identifier)  # takes the operation lock itself
                return profile
            self.push_screen(Form("Configure ROM" if name else "Register ROM", fields,
                                  choices={"ccache": ["true", "false"], "variant": list(dict.fromkeys(
                                      ["userdebug", "user", "eng", {k: v for k, _, v in fields}.get("variant") or "userdebug"]))}),
                             lambda values: self.run_operation("Profile saved", lambda: save(values), refresh=True) if values is not None else None)

        def on_button_pressed(self, event):
            key = event.button.id
            if key.startswith("nav-"):
                self.activity_log = None
                self.page = next(page for page in sections if page.lower() == key[4:])
                for button in self.query("#sidebar Button"):
                    button.variant = "primary" if button.id == key else "default"
                self.query_one("#search", Input).value = ""
                self.selected_task = None
                self.action_refresh_page()
                return
            action = key.removeprefix("do-")
            try:
                self.handle_action(action)
            except EXPECTED_ERRORS as exc:
                self.notify(str(exc), severity="error")

        def handle_action(self, action):
            if action == "init":
                self.run_operation("Root initialized", forge.init, refresh=True)
                return
            profile = self.current_profile()
            if action in {"register", "configure"}:
                self.profile_editor(profile if action == "configure" else None)
            elif action == "register-file":
                self.push_screen(Form("Register an existing profile", [("id", "Profile ID", "")], "Register"),
                                 lambda value: self.run_operation("Profile registered", lambda: forge.add(value["id"]), refresh=True) if value else None)
            elif action in {"sync", "build", "verify", "switch", "inspect", "scan", "dedup", "compare", "fsck", "overlap", "consolidate"}:
                target = None if action in {"scan", "dedup", "compare", "fsck", "overlap", "consolidate"} else profile
                queue = lambda: self.run_operation(f"{action.title()} queued", lambda: tasks.enqueue(action, target), refresh=True)
                if action == "dedup":
                    self.confirm("Apply kernel-verified deduplication to eligible idle ROM trees?", queue)
                else:
                    queue()
            elif action == "sync-all":
                def enqueue_all():
                    try:
                        return [tasks.enqueue("sync", p["id"], start=False) for p in forge.list() if "error" not in p]
                    finally:
                        tasks.start()
                self.run_operation("Sync tasks queued", enqueue_all, refresh=True)
            elif action in {"cancel-task", "retry-task", "task-result"}:
                visible = [t for t in tasks.list() if self.page not in {"Sync", "Builds"} or
                           t["kind"] == {"Sync":"sync", "Builds":"build"}[self.page]]
                if not visible:
                    raise ForgeError("No task selected")
                default_task = next((t for t in visible if t["state"] == "running"), visible[0])
                identifier = next((t["id"] for t in visible if t["id"] == self.selected_task), default_task["id"])
                if action == "task-result":
                    self.run_operation("Task results", lambda: tasks.result(identifier))
                elif action == "cancel-task":
                    self.confirm("Cancel this task? Partial sync data will be retained.",
                                 lambda: self.run_operation("Cancellation requested", lambda: tasks.cancel(identifier), refresh=True))
                else:
                    self.run_operation("Retry queued", lambda: tasks.retry(identifier), refresh=True)
            elif action == "unregister":
                self.confirm("Unregister this ROM without deleting its files?", lambda: self.run_operation(
                    "Profile unregistered", lambda: forge.remove(profile, yes=True), refresh=True))
            elif action == "usage":
                self.run_operation("Allocated storage (not exclusive extents)", forge.storage)
            elif action in {"cleanup", "repair"}:
                preview = (lambda: forge.storage_action("gc", dry_run=True)) if action == "cleanup" else (lambda: forge.repair(dry_run=True))
                apply = (lambda: forge.storage_action("gc", yes=True)) if action == "cleanup" else (lambda: forge.repair(yes=True))
                def confirm_preview(result):
                    self.show_result("Preview", result)
                    if result.get("paths") or (action == "repair" and result.get("action")):
                        self.confirm("Apply this operation? ROMForge revalidates paths under lock.", lambda: self.run_operation("Operation complete", apply))
                self.run_operation("Preview", preview, after=confirm_preview)
            elif action == "archive":
                self.confirm("Archive the selected ROM output? This does not free space.", lambda: self.run_operation(
                    "Output archived", lambda: forge.clean(profile, yes=True)))
            elif action == "discard":
                self.confirm("Archive the interrupted journal without undoing extent changes?", lambda: self.run_operation(
                    "Journal archived", lambda: DeduplicationManager(forge).execute("discard-pending"), refresh=True))
            elif action == "doctor":
                self.run_operation("Diagnostic results", getattr(forge, action))
            elif action == "repos-refresh":
                self.run_operation("Repository index refreshed", lambda: RepositoryIndex(forge).analyse()["summary"], refresh=True)
            elif action == "repos-view":
                self.repo_view = "forks" if getattr(self, "repo_view", "repos") == "repos" else "repos"
                self.action_refresh_page()
            elif action == "upload-start":
                self.run_operation("Upload started", forge.start_upload, refresh=True)
            elif action == "keys-update":
                self.run_operation("Signing keys updated", lambda: forge.signing_keys_git("update"), refresh=True)
            elif action == "keys-git":
                def import_keys(values):
                    if values is not None:
                        self.run_operation("Signing keys imported", lambda: forge.signing_keys_git(
                            "source", values["url"], values["branch"]), refresh=True)
                self.push_screen(Form("Signing keys for every ROM from a Git repository", [
                    ("url", "Repository URL (private: git@github.com:you/keys.git uses your SSH key)", ""),
                    ("branch", "Branch", "main")], "Import"), import_keys)
            elif action in {"manifest-git", "manifest-update"}:
                recorded = forge.local_manifest("source-info", profile) or {}
                def preview_git(values):
                    if values is None:
                        return
                    url, branch = (recorded.get("url"), recorded.get("branch")) if values == {} else (values["url"], values["branch"])
                    kind = "update" if action == "manifest-update" else "source"
                    def describe(plan):
                        lines = [f"{plan['url']} ({plan['branch']} @ {plan['commit'][:12]})"]
                        for key in ("added", "changed", "removed", "kept", "excluded"):
                            if plan[key]:
                                lines.append(f"{key.title()}: {', '.join(plan[key])}")
                        if not plan["requires_resync"]:
                            lines.append("No file changes; the source will be recorded for future updates.")
                        else:
                            lines.append("The ROM will need a new sync.")
                        self.confirm("\n".join(lines), lambda: self.run_operation("Local manifests updated", lambda: forge.local_manifest(
                            kind, profile, branch, url, yes=True), refresh=True))
                    self.run_operation("Fetching manifest repository", lambda: forge.local_manifest(kind, profile, branch, url, dry_run=True),
                                       after=describe)
                if action == "manifest-update":
                    preview_git({})
                else:
                    self.push_screen(Form("Local manifests from a Git repository", [
                        ("url", "Repository URL (https://github.com/owner/repo or git@...)", recorded.get("url", "")),
                        ("branch", "Branch", recorded.get("branch", ""))], "Preview"), preview_git)
            elif action == "manifest-exclude":
                recorded = forge.local_manifest("source-info", profile) or {}
                table = self.query_one(DataTable)
                if not table.row_count:
                    self.notify("No local manifest selected", severity="warning")
                    return
                filename = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
                excluded = set(recorded.get("exclude", []))
                if filename in excluded:
                    exclude, verb = sorted(excluded - {filename}), "Include"
                elif filename in set(recorded.get("files", [])):
                    exclude, verb = sorted(excluded | {filename}), "Exclude"
                else:
                    self.notify(f"{filename} was imported separately, not from the Git repo; use Remove XML",
                                severity="warning")
                    return
                def confirm_exclude(plan):
                    lines = [f"{verb} {filename} for {profile} ({plan['branch']} @ {plan['commit'][:12]})"]
                    for key in ("added", "removed", "changed"):
                        if plan[key]:
                            lines.append(f"{key.title()}: {', '.join(plan[key])}")
                    lines.append(f"Excluded afterwards: {', '.join(plan['excluded']) or 'none'}")
                    lines.append("Kept for future updates. The ROM will need a new sync." if plan["requires_resync"]
                                 else "Kept for future updates.")
                    self.confirm("\n".join(lines), lambda: self.run_operation("Local manifests updated", lambda: forge.local_manifest(
                        "update", profile, yes=True, exclude=exclude), refresh=True))
                self.run_operation("Fetching manifest repository", lambda: forge.local_manifest(
                    "update", profile, dry_run=True, exclude=exclude), after=confirm_exclude)
            elif action == "edit-manifest":
                table = self.query_one(DataTable)
                if not table.row_count:
                    self.notify("No local manifest selected", severity="warning")
                    return
                filename = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
                if not forge.path(f"manifests/{profile}/local_manifests/{filename}").is_file():
                    self.notify(f"{filename} is excluded; include it first", severity="warning")
                    return
                original = forge.path(f"manifests/{profile}/local_manifests/{filename}").read_text()
                def save_xml(values):
                    if values is None or values["xml"] == original:
                        return
                    def write():
                        forge.validate_local_manifest(values["xml"], filename)
                        with NamedTemporaryFile("w", dir=forge.path("state"), suffix=".xml", delete=False) as stream:
                            stream.write(values["xml"])
                        try:
                            return forge.local_manifest("put", profile, filename, stream.name, yes=True)
                        finally:
                            os.unlink(stream.name)
                    self.confirm(f"Save {filename}? The ROM will need a new sync."
                                 + ("\nIt came from a Git source; the next 'Update from repo' replaces it." if filename in set(
                                     (forge.local_manifest("source-info", profile) or {}).get("files", [])) else ""),
                                 lambda: self.run_operation("Manifest saved", write, refresh=True))
                self.push_screen(Form(f"Edit {filename}", [("xml", "Manifest XML", original)], "Save"), save_xml)
            elif action in {"import", "remove-manifest"}:
                highlighted = "amethyst.xml"
                table = self.query_one(DataTable)
                if action == "remove-manifest" and table.row_count:
                    highlighted = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
                fields = [("file", "Local XML filename", highlighted)]
                if action == "import":
                    fields.append(("path", "Local path or https:// link to the XML file", ""))
                def mutate(values):
                    if values is None:
                        return
                    self.confirm("Update managed local manifests? The ROM will need a new sync.", lambda: self.run_operation(
                        "Manifest updated", lambda: forge.local_manifest("put" if action == "import" else "remove", profile,
                        values["file"], values.get("path"), yes=True), refresh=True))
                self.push_screen(Form("Local manifest", fields, "Review"), mutate)
            elif action in {"ota", "publish"}:
                fields = [("id", "Build ID", "")]
                if action == "ota":
                    fields += [("url", "HTTPS download directory", "")]
                def release_action(values):
                    if not values:
                        return
                    if action == "ota":
                        self.run_operation("OTA metadata", lambda: forge.ota(profile, values["id"], values["url"]))
                    else:
                        self.run_operation("Upload preview", lambda: forge.publish(profile, values["id"], dry_run=True), after=lambda result: (
                            self.show_result("Upload preview", result), self.confirm("Upload verified artifacts to SourceForge?", lambda:
                            self.run_operation("Upload complete", lambda: forge.publish(profile, values["id"], yes=True)))))
                self.push_screen(Form("Release action", fields, "Continue"), release_action)
            elif action in {"auto-dedup-on", "auto-dedup-off"}:
                enabled = action == "auto-dedup-on"
                self.run_operation(f"Automatic dedup {'enabled' if enabled else 'disabled'}",
                                   lambda: forge.auto_dedup(enabled), refresh=True)
            elif action == "settings":
                original = self.theme
                preview = lambda key, value: setattr(self, "theme", value)
                self.push_screen(Form("Appearance preferences", [("theme", "Theme (previews as you choose)", original)], "Apply",
                                      choices={"theme": sorted(self.available_themes)}, on_change=preview),
                                 lambda values: self.save_theme(values) if values else setattr(self, "theme", original))

        def open_log(self, result):
            self.activity_log = result["path"]
            self.lines = result["tail"].splitlines()
            self.render_rows()
            self.query_one("#summary", Static).update(result["path"])

        def save_theme(self, values):
            if values is not None:
                if values["theme"] not in self.available_themes:
                    self.notify("Unknown theme", severity="error")
                else:
                    try:
                        forge.atomic_text(forge.path("state/tui.json"), json.dumps({"theme": values["theme"]}))
                    except EXPECTED_ERRORS as exc:
                        self.notify(str(exc), severity="error")
                    else:
                        self.theme = values["theme"]

    Dashboard().run()


# Variables ROMForge checks against the profile after lunch; flags must not redefine them.
BUILD_FLAG_RESERVED = frozenset({"PRODUCT_NAME", "PRODUCT_DEVICE", "TARGET_PRODUCT", "TARGET_BUILD_VARIANT",
                                 "TARGET_RELEASE", "TARGET_DEVICE", "OUT_DIR", "OUT_DIR_COMMON_BASE"})


SEINFO_KEYS = ("platform", "bluetooth")  # seinfo labels whose app crash-loops when the policy names another cert


def pem_certificate_hex(path):
    text = Path(path).read_text()
    body = re.search(r"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", text, re.S)
    return base64.b64decode("".join(body.group(1).split())).hex() if body else None


def check_seinfo_signers(out, keys):
    """Fail when the built mac_permissions maps platform/bluetooth to a certificate other than the mounted keys'.

    Stock AOSP config.mk points the Bluetooth signature at the test keys unless the product sets
    PRODUCT_MAINLINE_BLUETOOTH_SEPOLICY_DEV_CERTIFICATES. The app, signed with keys/bluetooth, then gets seinfo
    "default" and Bluetooth crash-loops (selinux_android_setcontext failed for uid 1002)."""
    checked = {}
    for policy in sorted(Path(out).glob("target/product/*/system/etc/selinux/plat_mac_permissions.xml")):
        signers = {}
        for signature, seinfo in re.findall(r'<signer signature="([0-9a-fA-F]+)"\s*>\s*<seinfo value="([^"]+)"',
                                            policy.read_text()):
            signers.setdefault(seinfo, set()).add(signature.lower())
        for seinfo in SEINFO_KEYS:
            certificate = Path(keys) / f"{seinfo}.x509.pem"
            if seinfo not in signers or not certificate.is_file():
                continue
            if pem_certificate_hex(certificate) not in signers[seinfo]:
                hint = (" Add 'PRODUCT_MAINLINE_BLUETOOTH_SEPOLICY_DEV_CERTIFICATES := vendor/lineage-priv/keys' to "
                        "keys.mk." if seinfo == "bluetooth" else "")
                raise ForgeError(f"{policy}: SELinux seinfo '{seinfo}' expects a different certificate than "
                                 f"{certificate.name} in the signing keys, so that app would crash at start.{hint}")
            checked[seinfo] = "matches"
    return checked


def btrfs_nested_subvolumes(path):
    """Subvolume roots below path (Btrfs gives every subvolume root inode 256); works without root."""
    found, stack = [], [Path(path)]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if entry.stat(follow_symlinks=False).st_ino == 256:
                        found.append(entry.path)
                    else:
                        stack.append(Path(entry.path))
    return found


def parse_build_flags(text):
    """'WITH_GMS=true; TARGET_X=1' (';' or newlines between entries) -> {"WITH_GMS": "true", ...}."""
    flags = {}
    for item in re.split(r"[;\n]", text):
        if not item.strip():
            continue
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise ForgeError(f"Build flag {item.strip()!r} must look like NAME=value")
        flags[key.strip()] = value.strip()
    return flags


def flag_script(product, flags):
    """Shell that prepends NAME := value lines to the makefile defining PRODUCT_NAME := <product>.

    It runs inside the build sandbox, whose writable layer is discarded afterwards: the checkout never changes."""
    if not flags:
        return ""
    lines = ["# Added for this build by ROMForge ([build.flags]); not in the checkout"]
    lines += [f"{key} := {value.replace('#', chr(92) + '#')}" for key, value in flags.items()]
    shown = " ".join(f"{key}={value}" for key, value in flags.items())
    pattern = rf"^[[:space:]]*PRODUCT_NAME[[:space:]]*:?=[[:space:]]*{re.escape(product)}[[:space:]]*$"
    return "\n".join([
        f"romforge_pm=$(grep -lE {shlex.quote(pattern)} device/*/*/*.mk device/*/*/*/*.mk 2>/dev/null | head -n 1 || true)",
        f'[[ -n "$romforge_pm" ]] || {{ echo "romforge: no device makefile sets PRODUCT_NAME := {product}; '
        'cannot apply [build.flags]" >&2; exit 65; }',
        "{ printf '%s\\n' " + " ".join(shlex.quote(line) for line in lines) + '; cat "$romforge_pm"; } > "$romforge_pm.romforge"',
        'mv "$romforge_pm.romforge" "$romforge_pm"',
        f'echo "romforge: build flags in $romforge_pm: {shown}"',
    ])


FAILURE_HINTS = (
    (r"--force-sync not enabled", "Repo refused to replace a project's Git metadata. Set force_sync = true in the "
     "profile's [sync] section (the default); ROMForge still refuses checkouts with uncommitted changes."),
    (r"RESOURCE_EXHAUSTED|check quota|HTTP 429|Too Many Requests",
     "The Git server is rate-limiting this machine. ROMForge waits and retries managed syncs; if it keeps "
     "happening, lower [sync].jobs (Google's servers throttle around 4-8 parallel fetches)."),
    (r"Could not resolve host|Connection timed out|Connection reset|Failed to connect|HTTP (429|5\d\d)|"
     r"early EOF|RPC failed|TLS", "Network problem; ROMForge retries managed syncs automatically."),
    (r"Repository not found|repository '.*' not found",
     "A manifest points at a repository that no longer exists upstream. Override that project with a local "
     "manifest (Manifests -> Import XML) that removes it or points it at a maintained fork."),
    (r"No space left on device", "The disk is full. Free space or move the ROMForge root."),
    (r"Permission denied \(publickey\)|Authentication failed|could not read Username",
     "The remote needs credentials. Check SSH keys or switch the manifest to an HTTPS URL."),
    (r"couldn't find remote ref|not our ref|unknown revision|Couldn't find remote ref",
     "A manifest references a branch or commit the remote does not have. Check the manifest branch and local manifests."),
    (r"duplicate path|conflicting revisions|remove-project.*not found|error parsing manifest|ManifestParseError",
     "The manifest or a local manifest is invalid. Open Manifests and resolve it."),
    (r"Killed|Out of memory|OOM|Cannot allocate memory", "The process ran out of memory. Lower sync or build jobs."),
)


def ninja_failures(log_path, blocks=3):
    """The FAILED: lines from a ninja/Soong log, each with the error lines printed under it."""
    progress = re.compile(r"^\[\s*\d+% \d+/\d+\]")
    wanted = re.compile(r"error:|\berror\b|Error\b|FAILED|exception|unresolved|cannot find|undefined|SELinux:|"
                        r"neverallow|not found|^[a-z_][a-z0-9_ ]+$", re.I)
    found, current = [], None
    try:
        with open(log_path, "rb") as stream:
            for raw in stream:
                line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw.decode(errors="replace")).strip()
                if line.startswith("FAILED: "):
                    if len(found) >= blocks:
                        break
                    current = [line]
                    found.append(current)
                elif current is not None:
                    if progress.match(line) or line.startswith("ninja: ") or len(current) > 12:
                        current = None
                    elif (line and wanted.search(line) and line not in current
                          and not line.startswith(("The failing command", "out/host/", "exit status"))):
                        current.append(line)
    except OSError:
        return []
    return [line for block in found for line in block[:6]]


def failure_summary(label, code, log_path, limit=8):
    """Turn a failed command's log into the lines a user needs, instead of a bare log path."""
    try:
        with open(log_path, "rb") as stream:
            stream.seek(max(0, os.path.getsize(log_path) - 65536))
            text = stream.read().decode(errors="replace")
    except OSError:
        text = ""
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|\r", "\n", text)
    pattern = re.compile(r"^(error|fatal|FAILED|ninja: error|E:|\[ERROR\])|\b\w*Error\b[:\]]|"
                         r"Repo command failed|: error:|No space left|^(stdout|stderr): remote: |^remote: .*"
                         r"(error|denied|not found|RESOURCE_EXHAUSTED|quota)", re.I)
    found = []
    for line in text.splitlines():
        line = line.strip()
        if line and pattern.search(line) and line not in found:
            found.append(line)
    found = [line[:400] for line in found[-limit:]]
    # Ninja stops at the first failed step but keeps printing output from steps already running (kernel modules,
    # other compilers), so the real error can be far before the tail. Collect every FAILED: block from the whole log.
    failed = ninja_failures(log_path)
    if failed:
        found = [line[:400] for line in failed[:limit]]
        text = "\n".join(failed)  # hints must describe the failure, not unrelated noise in the tail
    if not found:
        found = [line.strip()[:400] for line in text.splitlines() if line.strip()][-3:]
    hints = [hint for regex, hint in FAILURE_HINTS if re.search(regex, text, re.I)]
    message = f"{label} failed (exit {code})"
    if found:
        message += ":\n" + "\n".join(f"  {line}" for line in found)
    if hints:
        message += "\n" + "\n".join(f"Hint: {hint}" for hint in dict.fromkeys(hints))
    return message + f"\nFull log: {log_path}"


def toml_text(data):
    """Serialize TOML profile values without discarding unrelated configuration."""
    def value(item):
        if isinstance(item, str):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, bool):
            return str(item).lower()
        if isinstance(item, (int, float)):
            return repr(item)
        if isinstance(item, list):
            return "[" + ", ".join(map(value, item)) + "]"
        if isinstance(item, dict):
            return "{" + ", ".join(f"{value(k)} = {value(v)}" for k, v in item.items()) + "}"
        raise ForgeError(f"Cannot safely edit TOML value: {type(item).__name__}")

    return "\n".join(f"{value(key)} = {value(item)}" for key, item in data.items()) + "\n"


def make_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent,
                        help="managed data directory (default: script directory)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable results and errors")
    parser.add_argument("--progress", action="store_true", help="send progress updates to stderr")
    commands = parser.add_subparsers(dest="command")
    task_commands = commands.add_parser("task", help="manage durable background tasks").add_subparsers(dest="action", required=True)
    for action in ("start", "list", "resume", "cancel", "retry", "result", "worker", "perform"):
        command = task_commands.add_parser(action)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if action == "start":
            command.add_argument("kind", choices=("sync", "build", "dedup", "scan", "verify", "switch", "inspect", "compare",
                                                  "fsck", "overlap", "consolidate"))
            command.add_argument("id", nargs="?")
        if action in {"cancel", "retry", "result", "perform"}:
            command.add_argument("id")
    for name, help_text in (
        ("init", "initialize managed directories and state"), ("list", "list registered profiles"),
        ("add", "register profiles/ID.toml"), ("info", "show a registered profile"),
        ("remove", "unregister a profile without deleting its files"), ("status", "show registry status"),
        ("sync", "sync a profile in its independent workspace"), ("verify", "check the last synced manifest"),
        ("switch", "validate and select a synced workspace"),
        ("build", "build a verified workspace in an isolated shell"), ("logs", "list profile logs"),
        ("history", "list recorded builds for a profile"),
        ("clean", "archive output without deleting it"), ("doctor", "report machine capabilities"),
        ("fsck", "verify Git object integrity in the shared store"),
        ("repair", "preview or recover an interrupted single-workspace transition"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        if name in {"add", "info", "remove", "switch", "build", "logs", "clean", "history"}:
            command.add_argument("id")
        if name in {"sync", "verify"}:
            selection = command.add_mutually_exclusive_group(required=True)
            selection.add_argument("id", nargs="?")
            selection.add_argument("--all", action="store_true")
        if name == "sync":
            command.add_argument("--jobs", type=positive_int)
            command.add_argument("--dry-run", action="store_true")
        if name == "build":
            command.add_argument("--jobs", type=positive_int)
            command.add_argument("--target")
            command.add_argument("--device")
            command.add_argument("--sync", action="store_true")
            command.add_argument("--clean", action="store_true")
            command.add_argument("--dedup-after", action="store_true")
        if name == "clean":
            command.add_argument("--out", action="store_true", required=True)
        if name == "logs":
            command.add_argument("--tail", metavar="LOGFILE")
        if name in {"remove", "clean", "repair"}:
            flags = command.add_mutually_exclusive_group()
            flags.add_argument("--dry-run", action="store_true")
            flags.add_argument("--yes", action="store_true")
    keys = commands.add_parser("keys", help="shared release signing keys (keys/shared) from a Git repository")
    keys_actions = keys.add_subparsers(dest="action", required=True)
    keys_source = keys_actions.add_parser("source", help="import keys from a (private) Git repository branch")
    keys_source.add_argument("url")
    keys_source.add_argument("--branch", required=True)
    keys_update = keys_actions.add_parser("update", help="pull the latest keys from the recorded repository")
    keys_info = keys_actions.add_parser("info", help="show where the keys come from")
    for sub in (keys, keys_source, keys_update, keys_info):
        sub.add_argument("--name", default="shared", help="key set (default: shared, used by every ROM)")
        sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    upload = commands.add_parser("upload", help="upload finished ROM zips to one cloud folder (rclone, e.g. Google Drive)")
    upload_actions = upload.add_subparsers(dest="action", required=True)
    upload_actions.add_parser("status", help="remote, pending files and recent uploads")
    upload_actions.add_parser("run", help="upload every pending file now (foreground)")
    upload_actions.add_parser("start", help="upload pending files in the background")
    upload_add = upload_actions.add_parser("add", help="queue a file (e.g. an earlier ROM zip) for upload")
    upload_add.add_argument("file")
    for sub in (upload, *upload_actions.choices.values()):
        sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    repos = commands.add_parser("repos", help="cross-ROM repository index and manifest overlap report")
    repos_actions = repos.add_subparsers(dest="action", required=True)
    overlap = repos_actions.add_parser("overlap", help="resolve every ROM manifest and grade repository matches")
    overlap.add_argument("--objects", action="store_true", help="also measure shared Git objects between forks")
    overlap.add_argument("--rom", action="append", default=[])
    repos_actions.add_parser("report", help="show the most recent overlap report summary")
    consolidate = repos_actions.add_parser("consolidate", help="store identical Git packs once across ROMs (hard links)")
    consolidate.add_argument("--dry-run", action="store_true")
    show = repos_actions.add_parser("show", help="which ROMs use repositories matching a URL or path")
    show.add_argument("query")
    for sub in (repos, overlap, show, consolidate, repos_actions.choices["report"]):
        sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    diff = commands.add_parser("diff", help="compare verified manifest fetch URLs and revision IDs")
    diff.add_argument("left")
    diff.add_argument("right")
    diff.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    for group, actions in (("queue", ("add", "start", "status", "stop")),
                           ("snapshot", ("create", "list", "restore")),
                           ("storage", ("analyse", "deduplicate", "optimise", "gc")),
                           ("manifest", ("list", "inspect", "resolved", "upstream", "put", "remove", "source",
                                         "update", "source-info"))):
        command_group = commands.add_parser(group)
        command_group.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        nested = command_group.add_subparsers(dest="action", required=group != "storage")
        for action in actions:
            command = nested.add_parser(action)
            command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
            if action in {"add", "create", "restore"} or group == "manifest":
                command.add_argument("id")
            if action == "start":
                command.add_argument("--keep-going", action="store_true")
                command.add_argument("--retry", action="store_true")
                command.add_argument("--dedup-after-queue", action="store_true")
            if group == "storage" and action == "gc":
                command.add_argument("--profile")
            if action == "restore":
                command.add_argument("snapshot_id")
            if group == "manifest" and action in {"put", "remove"}:
                command.add_argument("filename")
                if action == "put":
                    command.add_argument("source", help="local XML path or https:// link to one XML file")
            if group == "manifest" and action == "source":
                command.add_argument("url", help="Git repository holding local manifest XML files")
                command.add_argument("--branch", required=True)
            if group == "manifest" and action in {"source", "update"}:
                command.add_argument("--exclude", action="append", metavar="FILE.xml",
                                     help="skip this top-level XML from the repository (repeatable; remembered for "
                                          "later updates; pass --exclude '' to clear)")
            if action in {"restore", "deduplicate", "optimise", "gc", "put", "remove", "source", "update"}:
                flags = command.add_mutually_exclusive_group(required=True)
                flags.add_argument("--dry-run", action="store_true")
                flags.add_argument("--yes", action="store_true")
    for name in ("publish", "ota"):
        command = commands.add_parser(name)
        command.add_argument("id")
        command.add_argument("build_id")
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if name == "publish":
            flags = command.add_mutually_exclusive_group(required=True)
            flags.add_argument("--dry-run", action="store_true")
            flags.add_argument("--yes", action="store_true")
        else:
            command.add_argument("base_url")
    device = commands.add_parser("device").add_subparsers(dest="action", required=True)
    device_diff = device.add_parser("diff")
    device_diff.add_argument("left")
    device_diff.add_argument("right")
    transfer = device.add_parser("cherry-pick", help="prepare and check a device patch without changing the target")
    for flag in ("from", "to", "project", "commit"):
        transfer.add_argument(f"--{flag}", required=True)
    flags = transfer.add_mutually_exclusive_group(required=True)
    flags.add_argument("--yes", action="store_true")
    flags.add_argument("--dry-run", action="store_true")
    for command in (device_diff, transfer):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    dedup = commands.add_parser("dedup", help="scan, compare, and share byte-identical data")
    nested = dedup.add_subparsers(dest="action", required=True)
    discard = nested.add_parser("discard-pending", help="archive an unrecoverable journal without changing files")
    discard.add_argument("--yes", action="store_true", required=True)
    discard.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    for action in ("doctor", "status", "scan", "compare", "plan", "apply", "verify", "report", "history"):
        command = nested.add_parser(action)
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        if action == "doctor":
            command.add_argument("--probe", action="store_true", help="test kernel support with disposable files in managed containers")
        if action not in {"doctor", "status", "report", "history"}:
            select = command.add_mutually_exclusive_group()
            for scope in ("all", "sources", "outputs"):
                select.add_argument(f"--{scope}", dest="scope", action="store_const", const=scope, default="all")
            command.add_argument("--roms", default="")
        if action == "compare":
            command.add_argument("profiles", nargs="*")
            command.add_argument("--extents", dest="extent_kib", nargs="?", const=128, type=int, metavar="BLOCK_KIB",
                                 help="compare matching aligned ranges (default block: 128 KiB)")
        if action in {"scan", "apply"}:
            command.add_argument("--changed-only", action="store_true")
        if action == "apply":
            command.add_argument("--dry-run", action="store_true")
            command.add_argument("--resume", action="store_true")
    auto = nested.add_parser("auto", help="show, enable or disable the automatic dedup after builds")
    auto.add_argument("state", nargs="?", choices=("on", "off"))
    auto.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    calculator = nested.add_parser("estimate")
    calculator.add_argument("roms", type=positive_int)
    for value in ("source_gb", "output_gb", "source_reduction", "output_reduction", "cache_gb", "headroom_gb"):
        calculator.add_argument(value, type=float)
    calculator.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    migration = nested.add_parser("migration-plan", help="inspect a separate, existing destination without copying")
    migration.add_argument("destination", type=Path)
    migration.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    migration = nested.add_parser("migration-copy", help="make a verified, inactive copy without moving originals")
    migration.add_argument("destination", type=Path)
    migration.add_argument("--yes", action="store_true", required=True)
    migration.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    for action in ("compression", "snapshot"):
        command = nested.add_parser(action)
        command.add_argument("id")
        if action == "compression":
            command.add_argument("algorithm", choices=("zstd", "lzo", "zlib", "none"))
        flags = command.add_mutually_exclusive_group(required=True)
        flags.add_argument("--dry-run", action="store_true")
        flags.add_argument("--yes", action="store_true")
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    parser.command_names = frozenset(commands.choices)
    return parser


def dispatch(forge, args):
    positional = [args.id] if getattr(args, "id", None) is not None else []
    name = args.command
    if name == "task":
        manager = TaskSupervisor(forge)
        if args.action == "resume":
            manager.start()
            return {"worker_requested": True}
        if args.action == "start":
            return manager.enqueue(args.kind, args.id)
        return getattr(manager, args.action)(*positional)
    if name == "dedup":
        if args.action == "auto":
            return forge.auto_dedup(None if args.state is None else args.state == "on")
        if args.action == "estimate":
            return DeduplicationManager.estimate(args.roms, args.source_gb, args.output_gb, args.source_reduction,
                                                 args.output_reduction, args.cache_gb, args.headroom_gb)
        if args.action in {"migration-plan", "migration-copy"}:
            return DeduplicationManager(forge).migrate(args.destination, copy=args.action == "migration-copy")
        if args.action in {"compression", "snapshot"}:
            return DeduplicationManager(forge).btrfs_action(args.action, args.id, algorithm=getattr(args, "algorithm", None),
                                                            dry_run=args.dry_run)
        names = getattr(args, "profiles", []) or (args.roms.split(",") if getattr(args, "roms", "") else [])
        return DeduplicationManager(forge).execute(args.action, scope=getattr(args, "scope", "all"), names=names,
                dry_run=getattr(args, "dry_run", False), changed_only=getattr(args, "changed_only", False),
                resume=getattr(args, "resume", False), probe=getattr(args, "probe", False), progress=args.progress,
                extent_kib=getattr(args, "extent_kib", None))
    if name == "upload":
        if args.action == "status":
            return forge.upload_status()
        if args.action == "run":
            return forge.upload_pending()
        if args.action == "add":
            return {"queued": forge.add_upload(args.file), "upload": forge.start_upload()}
        return forge.start_upload()
    if name == "keys":
        return forge.signing_keys_git(args.action, getattr(args, "url", None), getattr(args, "branch", None),
                                      name=args.name)
    if name == "repos":
        index = RepositoryIndex(forge)
        if args.action == "overlap":
            report = index.analyse(args.rom or None, objects=args.objects, progress=args.objects)
            return report["summary"]
        if args.action == "consolidate":
            if args.dry_run:
                return forge.consolidate_packs(dry_run=True, progress=args.progress)
            with forge.lock():
                return forge.consolidate_packs(progress=args.progress)
        report = index.latest()
        if report is None:
            raise ForgeError("No overlap report yet; run: repos overlap")
        if args.action == "report":
            return report["summary"]
        query = args.query.casefold()
        return [r for r in report["repositories"]
                if query in r["url"].casefold() or any(query in e["path"].casefold() for e in r["entries"])]
    if name == "diff":
        return forge.diff(args.left, args.right)
    if name == "logs" and args.tail:
        return forge.live_log(args.id, args.tail)
    if name == "queue":
        return forge.queue(args.action, *positional, keep_going=getattr(args, "keep_going", False),
                           retry=getattr(args, "retry", False), dedup_after_queue=getattr(args, "dedup_after_queue", False))
    if name == "snapshot":
        return forge.snapshot(args.action, *positional, identifier=getattr(args, "snapshot_id", None),
                              dry_run=getattr(args, "dry_run", False), yes=getattr(args, "yes", False))
    if name == "storage" and args.action:
        return forge.storage_action(args.action, dry_run=getattr(args, "dry_run", False),
                                    yes=getattr(args, "yes", False), name=getattr(args, "profile", None))
    if name == "manifest":
        if args.action == "source":
            args.filename, args.source = args.branch, args.url
        return forge.local_manifest(args.action, args.id, getattr(args, "filename", None), getattr(args, "source", None),
                                    dry_run=getattr(args, "dry_run", False), yes=getattr(args, "yes", False),
                                    exclude=getattr(args, "exclude", None))
    if name == "publish":
        return forge.publish(args.id, args.build_id, dry_run=args.dry_run, yes=args.yes)
    if name == "ota":
        return forge.ota(args.id, args.build_id, args.base_url)
    if name == "device":
        if args.action == "diff":
            return forge.device_diff(args.left, args.right)
        return forge.cherry_pick(getattr(args, "from"), args.to, args.project, args.commit,
                                 dry_run=args.dry_run, yes=args.yes)
    options = {}
    if name in {"remove", "clean", "repair"}:
        options = {"dry_run": args.dry_run, "yes": args.yes}
    elif name == "sync":
        options = {"jobs": args.jobs, "dry_run": args.dry_run}
    elif name == "build":
        options = {key: getattr(args, key) for key in ("jobs", "target", "device", "sync", "clean", "dedup_after")}
    if getattr(args, "all", False):
        name += "_all"
    return getattr(forge, name)(*positional, **options)


def main(argv=None):
    parser = make_parser()
    args = parser.parse_args(argv)
    try:
        forge = Forge(args.root)
        if args.command is None:
            if sys.stdin.isatty() and sys.stdout.isatty() and not args.json:
                tui(forge)
            else:
                parser.print_help()
            return 0
        result = dispatch(forge, args)
    except KeyboardInterrupt:
        print(json.dumps({"error": "Operation interrupted"}) if args.json else "romforge: operation interrupted", file=sys.stderr)
        return 130
    except EXPECTED_ERRORS as exc:
        error = json.dumps({"error": str(exc)}) if args.json else f"romforge: {exc}"
        print(error, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result))
    elif args.command == "list":
        for profile in result:
            label = profile.get("error") or f"{profile['name']} · {profile['branch']} · {profile['device']}"
            if profile.get("build_configured") is False:
                label += " · manifest only"
            print(f"{profile['id']}: {label}")
        if not result:
            print("No ROM profiles registered.")
    elif isinstance(result, dict):
        for key, value in result.items():
            print(f"{key}: {value}")
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
