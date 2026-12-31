#!/usr/bin/env python3
"""Run with python3 test_dedup.py [directory-for-fixtures]."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory


with TemporaryDirectory(dir=sys.argv[1] if len(sys.argv) > 1 else None) as temp:
    root = Path(temp)
    script = Path(__file__).resolve().with_name("romforge.py")

    def run(*args, code=0):
        result = subprocess.run([sys.executable, script, "--root", root, "--json", *args], capture_output=True, text=True)
        assert result.returncode == code, (args, result.stdout, result.stderr)
        return json.loads(result.stdout if not code else result.stderr)

    run("init")
    config = root / "config.toml"
    config.write_text(config.read_text() + "\n[storage.deduplication]\nmanaged_only = true\nbackend = 'native'\n")
    data = os.urandom(1024 * 1024)
    for name in ("one", "two", "three"):
        (root / f"profiles/{name}.toml").write_text(f'''[rom]
id = "{name}"
name = "{name}"
[manifest]
url = "https://example.invalid/manifest"
branch = "main"
[device]
codename = "fixture"
''')
        run("add", name)
        out = root / f"output/{name}/soong/.intermediates"
        out.mkdir(parents=True)
        (out / "module.o").write_bytes(data)
    one, two, three = (root / f"output/{name}/soong/.intermediates" for name in ("one", "two", "three"))
    (one / "secret.pem").write_bytes(data)
    (one / "control.db").write_bytes(data)
    (one / "external.o").symlink_to(two / "module.o")
    (one / "existing.bin").write_bytes(data)
    os.link(one / "existing.bin", one / "existing-alias.bin")
    preview = run("dedup", "apply", "--outputs", "--dry-run")
    assert preview["whole_file_potential_logical_bytes"] == 2 * len(data), preview
    assert not (root / "state/deduplication").exists()
    first = run("dedup", "scan", "--outputs")
    assert first["unique_inodes"] == 4 and first["hashed_files"] == 4, first
    second = run("dedup", "scan", "--changed-only")
    assert second["bytes_hashed"] == 0 and second["reused_hashes"] == 5, second
    matrix = run("dedup", "compare", "two", "three")["matrix"]
    assert matrix == [{"left":"three", "right":"two", "matching_bytes":len(data), "overlap_percent":100.0}], matrix
    cross_link = two / "alias-from-one.bin"
    os.link(one / "existing.bin", cross_link)
    pair = run("dedup", "compare", "one", "two")["matrix"][0]
    assert pair["matching_bytes"] == len(data), pair
    cross_link.unlink()
    with (root / "state/.operation.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert "operation lock" in run("dedup", "apply", code=1)["error"]
    target = two / "module.o"
    keep_identity = target.stat().st_ino
    result = run("dedup", "apply", "--outputs")
    fs = next(iter(result["roots"].values()))["filesystem"]
    if fs not in {"xfs", "btrfs"}:
        assert not result["applied"] and "No supported filesystem" in result["reason"], result
    elif result["applied"]:
        assert sum(v["kernel_bytes_reported"] for v in result["volumes"]) >= len(data), result
        assert result["verified_files"] == 3
        # filefrag reports FIEMAP's shared flag on supported scratch volumes.
        fragments = subprocess.check_output(["filefrag", "-v", target], text=True)
        assert "shared" in fragments, fragments
    else:
        print("Native fixture not exercised:", result["reason"])
    assert target.stat().st_ino == keep_identity and target.read_bytes() == data
    if fs != "btrfs":
        assert "requires a Btrfs output directory" in run("dedup", "compression", "one", "zstd", "--yes", code=1)["error"]
        assert "requires a Btrfs output directory" in run("dedup", "snapshot", "one", "--yes", code=1)["error"]
        assert not (root / "output/.native-snapshots").exists()
    elif shutil.which("btrfs"):
        assert run("dedup", "compression", "one", "zstd", "--dry-run")["algorithm"] == "zstd"
        run("dedup", "compression", "one", "zstd", "--yes")
        output_root = root / "output/one"
        prop = subprocess.check_output(["btrfs", "property", "get", "-t", "inode", output_root, "compression"], text=True)
        assert "compression=zstd" in prop, prop
    assert run("dedup", "verify", "--all")["verified_files"] == 5
    changed = bytes([data[0] ^ 0xff]) + data[1:]
    target.write_bytes(changed)
    assert (one / "module.o").read_bytes() == data
    (three / "module.o").rename(three / "renamed.o")
    scan = run("dedup", "scan", "--changed-only")
    assert scan["whole_file_potential_logical_bytes"] == len(data), scan
    (three / "renamed.o").unlink()
    assert run("dedup", "scan", "--changed-only")["whole_file_potential_logical_bytes"] == 0
    assert run("dedup", "report")["action"] == "scan"
    assert run("dedup", "estimate", "4", "250", "150", "50", "25", "100", "200")["optimised"] == 1250
    pending = root / "state/deduplication/pending.json"
    pending.write_text(json.dumps({"scope": "outputs", "profiles": ["one", "two"]}))
    assert run("dedup", "apply", "--resume")["profiles"] == ["one", "two"] and not pending.exists()
    config.write_text(config.read_text() + "\n[storage.output_retention]\nkeep_archives_per_profile = 1\n")
    for profile in ("one", "two"):
        for serial in (1, 2):
            (root / "output" / f".retained-{profile}-{serial:032x}").mkdir()
    expired = root / "output" / f".retained-one-{1:032x}"
    assert run("storage", "gc", "--dry-run", "--profile", "one")["paths"] == [str(expired)]
    assert expired.exists()
    run("storage", "gc", "--yes", "--profile", "one")
    assert not expired.exists() and len(list((root / "output").glob(".retained-*"))) == 3
    block = 4096
    a, b, c = [os.urandom(block) for _ in range(3)]
    # Different files and different aligned offsets; duplicate ranges count by minimum multiplicity.
    left = one / "module.o"
    left.write_bytes(a + a + b + bytes(block) + b"tail-one")
    target.write_bytes(c + a + bytes(block) + bytes(block) + b"tail-two")
    compare = ("dedup", "compare", "one", "two", "--outputs", "--extents", "4")
    ranges = run(*compare)
    assert ranges["matrix"][0]["matching_bytes"] == 0
    extent = ranges["extent_candidates"]
    assert extent["matrix"][0]["matching_candidate_bytes"] == block, extent
    assert extent["eligible_bytes_by_profile"] == {"one": 4 * block + 8, "two": 4 * block + 8}, extent
    assert extent["bytes_hashed"] == 8 * block and extent["physical_savings_bytes"] is None, extent
    repeated = run(*compare)["extent_candidates"]
    assert repeated["bytes_hashed"] == 0 and repeated["files_reused"] == 2, repeated
    target.write_bytes(c + c + bytes(block) + bytes(block) + b"tail-two")
    updated = run(*compare)["extent_candidates"]
    assert updated["files_hashed"] == 1 and updated["matrix"][0]["matching_candidate_bytes"] == 0, updated
    target.unlink()
    run("dedup", "scan", "--outputs")
    with sqlite3.connect(root / "state/deduplication/hashes.db") as index:
        assert index.execute("SELECT count(*) FROM range_cache").fetchone()[0] == 1
    removed = run(*compare)["extent_candidates"]
    assert removed["matrix"] == [] and removed["files_reused"] == 1, removed
    with sqlite3.connect(root / "state/deduplication/hashes.db") as index:
        assert index.execute("SELECT count(*) FROM range_cache").fetchone()[0] == 1
    assert "power of two" in run("dedup", "compare", "--extents", "5", code=1)["error"]
    pending.write_text(json.dumps({"scope": "outputs", "profiles": [], "volume": str(root)}))
    if fs not in {"btrfs", "xfs"}:
        assert "discard-pending" in run("dedup", "apply", "--resume")["recovery"]
    abandoned = run("dedup", "discard-pending", "--yes")
    assert Path(abandoned["archived_journal"]).is_file() and not pending.exists()
    print(f"Extent comparison passed: {block:,} matching aligned bytes, zero whole-file overlap, {repeated['bytes_hashed']} unchanged range bytes hashed")
    if fs in {"xfs", "btrfs"} and result["applied"] and shutil.which("duperemove"):
        config.write_text(config.read_text().replace("'native'", "'duperemove'"))
        # A common aligned region in otherwise different files exercises partial deduplication.
        common = os.urandom(4 * 1024**2)
        left, right = one / "partial.o", two / "partial.o"
        # duperemove 0.15 matches whole extents, so each part is flushed as its own extent.
        a, b = b"", b""
        for path in (left, right):
            parts = (os.urandom(128 * 1024), common, os.urandom(128 * 1024))
            with path.open("wb") as f:
                for part in parts:
                    f.write(part)
                    f.flush()
                    os.fsync(f.fileno())
            if path == left:
                a = b"".join(parts)
            else:
                b = b"".join(parts)
        apply = run("dedup", "apply", "--outputs")
        assert apply["backend_completed"] and "shared" in subprocess.check_output(["filefrag", "-v", right], text=True), apply
        assert left.read_bytes() == a and right.read_bytes() == b
        print("duperemove partial-extent fixture passed")
        # Chunked runs: more files than duperemove_max_files still share identical files across ROMs, because the same
        # path inside every ROM lands in the same chunk.
        config.write_text(config.read_text() + "duperemove_max_files = 1000\n")
        payload = os.urandom(64 * 1024)
        for name in ("one", "two"):
            for group in range(3):
                folder = root / f"output/{name}/soong/.intermediates/g{group}"
                folder.mkdir(parents=True, exist_ok=True)
                for index in range(500):
                    (folder / f"f{index}.o").write_bytes(payload + group.to_bytes(2, "big") + index.to_bytes(4, "big"))
        os.sync()
        chunked = run("dedup", "apply", "--outputs")
        target = root / "output/two/soong/.intermediates/g2/f499.o"
        assert chunked["backend_completed"] and "shared" in subprocess.check_output(["filefrag", "-v", target], text=True), chunked
        print("duperemove chunked-run fixture passed")
    if fs == "btrfs" and shutil.which("btrfs"):
        (root / "output/three").rename(root / "output/fixture-stash")
        subvolume = root / "output/three"
        subprocess.run(["btrfs", "subvolume", "create", subvolume], check=True, capture_output=True)
        snapshot = None
        try:
            (subvolume / "fixture").write_bytes(data)
            preview = run("dedup", "snapshot", "three", "--dry-run")
            assert preview["read_only"] and not Path(preview["destination"]).exists()
            snapshot = Path(run("dedup", "snapshot", "three", "--yes")["destination"])
            (subvolume / "fixture").write_bytes(changed)
            assert (snapshot / "fixture").read_bytes() == data
            prop = subprocess.check_output(["btrfs", "property", "get", "-t", "subvol", snapshot, "ro"], text=True)
            assert "ro=true" in prop, prop
        finally:
            cleanup = [snapshot, subvolume] if snapshot else [subvolume]
            for leftover in cleanup:  # the owner may clear ro and delete without root
                subprocess.run(["btrfs", "property", "set", "-t", "subvol", leftover, "ro", "false"], capture_output=True)
                if subprocess.run(["btrfs", "subvolume", "delete", leftover], capture_output=True).returncode:
                    shutil.rmtree(leftover)
        print("Btrfs compression and read-only snapshot fixtures passed")
    print(f"Dedup fixture passed on {fs}: {first['bytes_hashed']:,} first-scan bytes, {second['bytes_hashed']} unchanged-scan bytes")
