#!/usr/bin/env python3
"""Verify migration on a disposable Linux filesystem directory."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from romforge import DeduplicationManager, Forge, ForgeError


with TemporaryDirectory(dir=sys.argv[1] if len(sys.argv) > 1 else None) as scratch:
    base = Path(scratch)
    source = base / "original"
    destination = base / "destination"
    destination.mkdir()
    fixture = Forge(source)
    fixture.init()
    original = source / "output/build with spaces.o"
    original.write_bytes(b"original payload")
    original.chmod(0o640)
    os.setxattr(original, "user.romforge-test", b"metadata")
    os.link(original, source / "output/alias.o")
    (source / "output/source-link").symlink_to(original)
    initial = original.stat()
    script = Path(__file__).with_name("romforge.py").resolve()

    def cli(root, *args, status=0):
        p = subprocess.run([sys.executable, script, "--root", root, "--json", *args], capture_output=True, text=True)
        assert p.returncode == status, (args, p.stdout, p.stderr)
        return json.loads(p.stderr if status else p.stdout)

    assert not cli(source, "dedup", "migration-plan", destination)["copied"]
    assert not list(destination.iterdir())
    with (source / "state/.operation.lock").open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert "operation lock" in cli(source, "dedup", "migration-copy", destination, "--yes", status=1)["error"]
    assert not list(destination.iterdir())
    report = cli(source, "dedup", "migration-copy", destination, "--yes")
    payload = Path(report["destination"])
    copy = payload / "output" / original.name
    assert report["verified"] and not report["activation_performed"]
    assert copy.read_bytes() == original.read_bytes()
    assert copy.stat().st_mtime_ns == initial.st_mtime_ns
    assert copy.stat().st_mode == initial.st_mode
    assert copy.stat().st_ino != initial.st_ino
    assert copy.stat().st_ino == (payload / "output/alias.o").stat().st_ino
    assert os.getxattr(copy, "user.romforge-test") == b"metadata"
    assert (payload / "output/source-link").readlink() == original
    assert "not an active workspace" in cli(payload, "list", status=1)["error"]
    assert "must be empty" in cli(source, "dedup", "migration-copy", destination, "--yes", status=1)["error"]

    # Inject same-size, same-mtime destination corruption after the real copy.
    corrupt = base / "corrupt"
    corrupt.mkdir()
    run = fixture.run

    def corrupt_after_transfer(argv, *args, **kwargs):
        output = run(argv, *args, **kwargs)
        if kwargs.get("log"):
            target = Path(argv[-1]) / "output" / original.name
            info = target.stat()
            target.write_bytes(b"corrupt! paylod!")
            assert target.stat().st_size == info.st_size
            os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        return output

    with patch.object(fixture, "run", corrupt_after_transfer):
        try:
            DeduplicationManager(fixture).migrate(corrupt, copy=True)
        except ForgeError as exc:
            assert "verification found differences" in str(exc), exc
        else:
            raise AssertionError("Corruption was not detected")
    journal = json.loads(next(corrupt.glob("*/migration.json")).read_text())
    assert journal["status"] == "incomplete" and not journal["verified"]
    assert next(corrupt.glob("*/verification.diff")).is_file()
    assert original.read_bytes() == b"original payload" and original.stat().st_ino == initial.st_ino
    print("Migration fixture passed: metadata, hardlinks, inactive copy, and injected corruption detected")
