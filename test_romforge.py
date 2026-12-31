#!/usr/bin/env python3
"""Run with python3 test_romforge.py; no network or TUI dependencies."""

import json
from contextlib import closing
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


with TemporaryDirectory() as directory:
    root = Path(directory)
    script = Path(__file__).with_name("romforge.py")

    def run(*args, code=0):
        result = subprocess.run([sys.executable, script, "--root", root, "--json", *args],
                                capture_output=True, text=True)
        assert result.returncode == code, (args, result)
        return json.loads(result.stdout if not code else result.stderr)

    assert "run init" in run("list", code=1)["error"]
    assert not list(root.iterdir())
    run("init")
    run("init")
    assert run("list") == []
    assert "Profile ID" in run("add", "../fixture", code=1)["error"]
    profile = root / "profiles/fixture.toml"
    content = """\
[rom]
id = "fixture"
name = "Fixture ROM"
android_version = "16"
[manifest]
url = "https://example.invalid/manifest.git"
branch = "fixture-branch"
[device]
codename = "fixture-device"
[build]
variant = "userdebug"
product = "fixture_product"
environment = "build/envsetup.sh"
setup_command = "true"
build_command = "true"
"""
    profile.write_text(content.replace("fixture-branch", "REPLACE_WITH_BRANCH"))
    assert "non-placeholder" in run("add", "fixture", code=1)["error"]
    profile.write_text(content.split("[build]", 1)[0])
    assert run("add", "fixture")["build_configured"] is False
    profile.write_text(content)
    assert run("info", "fixture")["build_configured"] is True
    assert "Already registered" in run("add", "fixture", code=1)["error"]
    assert run("info", "fixture")["device"] == "fixture-device"
    database = root / "state/romforge.sqlite3"
    before = database.read_bytes(), database.stat().st_mtime_ns
    assert run("remove", "fixture", "--dry-run")["dry_run"]
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
    run("remove", "fixture", code=1)
    profile.write_text("not TOML")
    assert run("status")["invalid_profiles"] == ["fixture"]
    assert run("remove", "fixture", "--yes")["unregistered"]
    assert profile.read_text() == "not TOML"
    assert run("list") == []
    (root / "profiles/alias.toml").symlink_to(profile)
    assert "must not be a symlink" in run("add", "alias", code=1)["error"]

    from unittest.mock import patch
    from romforge import Forge, ForgeError

    forge = Forge(root)
    with forge.lock() as lock:
        def stop_sync():
            raise ForgeError("fixture free-space floor")

        try:
            forge.run(["sleep", "30"], root, lock, usage_sample=stop_sync)
        except ForgeError as exc:
            assert str(exc) == "fixture free-space floor"
        else:
            raise AssertionError("space monitor did not stop child")
    workspace = root / "workspaces/fixture"
    (workspace / ".repo").mkdir(parents=True)
    local = root / "manifests/fixture/local_manifests"
    local.mkdir(parents=True)
    (local / "one.xml").write_text("<manifest/>")
    write = forge.atomic_text

    def interrupted_write(path, text):
        if path.name == "romforge-local.json":
            raise OSError("simulated interruption")
        write(path, text)

    with patch.object(forge, "atomic_text", interrupted_write):
        try:
            forge.install_local_manifests("fixture", workspace)
        except OSError as exc:
            assert "simulated interruption" in str(exc)
        else:
            raise AssertionError("manifest fault was not injected")
    installed = workspace / ".repo/local_manifests/one.xml"
    installed.write_text("external change")
    try:
        forge.install_local_manifests("fixture", workspace)
    except ForgeError as exc:
        assert "Unmanaged local manifest" in str(exc)
    else:
        raise AssertionError("accepted unrelated manifest bytes")
    assert installed.read_text() == "external change"
    installed.write_text("<manifest/>")
    assert "one.xml" in forge.install_local_manifests("fixture", workspace)
    assert not (workspace / ".repo/romforge-local-pending.json").exists()
    import zipfile

    ota = root / "ota.zip"
    with zipfile.ZipFile(ota, "w") as package:
        package.writestr("META-INF/com/android/metadata", "pre-device=fixture|other\n")
    forge.check_ota_device(ota, "fixture")
    try:
        forge.check_ota_device(ota, "different")
    except ForgeError as exc:
        assert "expected different" in str(exc)
    else:
        raise AssertionError("accepted incorrect OTA device")
    try:
        forge.release({"id": "fixture", "device": "different"}, {"artifacts": ["ota.zip"]}, root,
                      {"started": 0}, ota)
    except ForgeError as exc:
        assert "expected different" in str(exc)
    else:
        raise AssertionError("staged wrong-device OTA")
    assert not list((root / "releases").iterdir())
    try:
        Forge(root / "with spaces").sync("fixture")
    except ForgeError as exc:
        assert "--root without spaces" in str(exc)
    else:
        raise AssertionError("accepted incompatible Android path")

    # Committed absolute links (device-image paths) are upstream content; untracked or ROMForge-reaching ones are not.
    import subprocess
    from romforge import Forge as _Forge
    links = root / "links/workspaces/x"
    project = links / "p"
    project.mkdir(parents=True)
    (links / ".repo").mkdir()
    (project / "unit.service").symlink_to("/etc/systemd/system/unit.service")
    git = lambda *a: subprocess.run(["git", "-C", str(project), *a], check=True, capture_output=True)
    git("init", "-q")
    git("add", "unit.service")
    git("-c", "user.email=f@example.invalid", "-c", "user.name=F", "commit", "-qm", "link")
    links_manifest = "<manifest><project name='p' path='p'/></manifest>"
    _Forge.check_workspace_paths(links, links_manifest, {"p"})
    for name, target in (("loose.service", "/etc/loose"), ("peek", str(root / "links/state"))):
        (project / name).symlink_to(target)
        if name == "peek":
            git("add", name)
            git("-c", "user.email=f@example.invalid", "-c", "user.name=F", "commit", "-qm", name)
        try:
            _Forge.check_workspace_paths(links, links_manifest, {"p"})
        except ForgeError as exc:
            assert ("Untracked" if name == "loose.service" else "another ROM") in str(exc), exc
        else:
            raise AssertionError(f"accepted {name}")
        (project / name).unlink()

    # Repository index: revision precedence, relative fetch URLs, match grading, forks never merged by name.
    from romforge import RepositoryIndex
    idx_root = root / "index"
    idx = Forge(idx_root)
    idx.init()
    manifests = {
        "alpha": ("https://github.com/LineageOS/android.git", """<manifest>
          <remote name="aosp" fetch="https://android.googlesource.com" revision="refs/tags/android-17.0.0_r1"/>
          <remote name="github" fetch=".."/>
          <default remote="github" revision="refs/heads/lineage-24.0"/>
          <project name="platform/development" path="development" remote="aosp"/>
          <project name="LineageOS/android_art" path="art"/>
          <project name="LineageOS/android_bionic" path="bionic" revision="refs/heads/special"/>
          <project name="platform/build" path="build/make" remote="aosp"/>
          <project name="LineageOS/only_alpha" path="vendor/alpha"/>
        </manifest>"""),
        "beta": ("https://github.com/Other/manifest.git", """<manifest>
          <remote name="aosp" fetch="https://android.googlesource.com" revision="refs/tags/android-17.0.0_r1"/>
          <remote name="lin" fetch="https://github.com"/>
          <remote name="fork" fetch="https://github.com/Fork"/>
          <default remote="lin" revision="refs/heads/lineage-24.0"/>
          <project name="platform/development" path="development" remote="aosp"/>
          <project name="LineageOS/android_art" path="art" revision="refs/heads/other"/>
          <project name="android_bionic" path="bionic" remote="fork"/>
          <project name="platform/build" path="build" remote="aosp"/>
        </manifest>"""),
    }
    for name, (url, xml) in manifests.items():
        (idx_root / f"profiles/{name}.toml").write_text(
            f'[rom]\nid = "{name}"\nname = "{name}"\n[manifest]\nurl = "{url}"\nbranch = "main"\n[device]\ncodename = "x"\n')
        idx.add(name)
        (idx_root / f"manifests/{name}").mkdir(parents=True, exist_ok=True)
        (idx_root / f"manifests/{name}/resolved.xml").write_text(xml)
        (idx_root / f"manifests/{name}/sync.json").write_text(json.dumps({"status": "synced", "projects": {}}))
    report = RepositoryIndex(idx).analyse()
    alpha = RepositoryIndex(idx).resolve(idx.info("alpha"))["projects"]
    assert alpha["development"]["revision"] == "refs/tags/android-17.0.0_r1"  # remote revision beats default
    assert alpha["bionic"]["revision"] == "refs/heads/special"                  # project revision wins
    assert alpha["art"]["url"] == "https://github.com/LineageOS/android_art"    # ".." resolved from manifest URL
    status = {r["url"]: r["status"] for r in report["repositories"]}
    assert status["https://android.googlesource.com/platform/development"] == {"alpha": "exact", "beta": "exact"}
    assert status["https://github.com/LineageOS/android_art"] == {"alpha": "different_revision", "beta": "different_revision"}
    assert status["https://android.googlesource.com/platform/build"] == {"alpha": "different_path", "beta": "different_path"}
    assert status["https://github.com/LineageOS/only_alpha"] == {"alpha": "rom_specific"}
    assert [f["path"] for f in report["forks"]] == ["bionic"]  # same path, different repositories: not merged
    assert report["summary"]["unresolved"] == 0 and (idx_root / "reports/manifest-overlap/latest.json").is_file()

    # Fork stores borrow from same-path sibling stores: lines only added, gc pinned off, cycles and deep chains refused.
    import subprocess as _sp
    a_url, b_url, c_url = "https://example.invalid/a", "https://example.invalid/b", "https://example.invalid/c"
    store_a = idx.object_store(a_url)
    store_a.parent.mkdir(parents=True, exist_ok=True)
    _sp.run(["git", "init", "-q", "--bare", str(store_a)], check=True)
    assert idx.link_fork_store(b_url, [store_a]) == [str((store_a / "objects").resolve())]
    store_b = idx.object_store(b_url)
    assert _sp.run(["git", "-C", str(store_b), "config", "gc.auto"], capture_output=True, text=True).stdout.strip() == "0"
    assert idx.link_fork_store(b_url, [store_a]) == []           # idempotent
    assert idx.link_fork_store(a_url, [store_b]) == []           # would form a cycle a -> b -> a
    assert idx.link_fork_store(c_url, [store_b]) != []           # c -> b -> a: two levels, allowed
    store_c = idx.object_store(c_url)
    assert idx.link_fork_store("https://example.invalid/d", [store_c]) == []  # d -> c -> b -> a: too deep
    assert idx.store_alternates(store_a) == []

    # Identical packs held by several ROMs are stored once (hard links); a same-named but different pack is left alone.
    import shutil as _sh
    seed = idx_root / "seedrepo"
    _sp.run(["git", "init", "-q", str(seed)], check=True)
    (seed / "f").write_text("data\n" * 1000)
    _sp.run(["git", "-C", str(seed), "add", "f"], check=True)
    _sp.run(["git", "-C", str(seed), "-c", "user.email=f@example.invalid", "-c", "user.name=F", "commit", "-qm", "c"], check=True)
    _sp.run(["git", "-C", str(seed), "repack", "-qad"], check=True)
    head = _sp.run(["git", "-C", str(seed), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    copies = {}
    for name in ("alpha", "beta"):
        bare = idx.workspace(name) / ".repo/project-objects/p.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        _sp.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        for part in (seed / ".git/objects/pack").iterdir():
            _sh.copy(part, bare / "objects/pack" / part.name)
        _sp.run(["git", "-C", str(bare), "update-ref", "refs/heads/main", head], check=True)
        copies[name] = next((bare / "objects/pack").glob("*.pack"))
    tampered = idx.workspace("beta") / ".repo/project-objects/q.git/objects/pack"
    tampered.mkdir(parents=True)
    for part in copies["alpha"].parent.iterdir():
        _sh.copy(part, tampered / part.name)
    bad = tampered / copies["alpha"].name
    bad.chmod(0o644)
    data = bytearray(bad.read_bytes()); data[-1] ^= 1; bad.write_bytes(bytes(data))
    assert idx.consolidate_packs(dry_run=True)["links"] == 1 and copies["alpha"].stat().st_nlink == 1
    outcome = idx.consolidate_packs()
    assert outcome["links"] == 1 and outcome["skipped_mismatch"] == 1 and outcome["freed_bytes"] > 0, outcome
    assert copies["alpha"].stat().st_ino == copies["beta"].stat().st_ino
    assert copies["alpha"].with_suffix(".idx").stat().st_ino == copies["beta"].with_suffix(".idx").stat().st_ino
    assert bad.stat().st_nlink == 1
    for pack in copies.values():
        _sp.run(["git", "-C", str(pack.parents[2]), "fsck", "--strict", "--no-progress"], capture_output=True, check=True)
    assert idx.consolidate_packs()["links"] == 0  # idempotent

    # APEX public keys: derived for private keys that lack one or have a stale one; certificates are skipped.
    from romforge import AVBPUBKEY_SYNC
    tree = idx_root / "avbtree"
    (tree / "external/avb").mkdir(parents=True)
    (tree / "vendor/lineage-priv/keys").mkdir(parents=True)
    (tree / "external/avb/avbtool.py").write_text(
        "import sys\nargs = dict(zip(sys.argv[2::2], sys.argv[3::2]))\n"
        "open(args['--output'], 'w').write('pub:' + open(args['--key']).read())\n")
    keys = tree / "vendor/lineage-priv/keys"
    (keys / "com.android.x.pem").write_text("k1")
    (keys / "releasekey.x509.pem").write_text("cert")
    (keys / "com.android.y.pem").write_text("k2")
    (keys / "com.android.y.avbpubkey").write_text("stale")
    first = subprocess.run(["bash", "-c", "set -e -o pipefail\n" + AVBPUBKEY_SYNC], cwd=tree, capture_output=True, text=True)
    assert first.returncode == 0 and first.stdout.count("romforge: wrote") == 2, first
    assert (keys / "com.android.x.avbpubkey").read_text() == "pub:k1"
    assert (keys / "com.android.y.avbpubkey").read_text() == "pub:k2"
    assert not (keys / "releasekey.x509.avbpubkey").exists()
    again = subprocess.run(["bash", "-c", "set -e -o pipefail\n" + AVBPUBKEY_SYNC], cwd=tree, capture_output=True, text=True)
    assert again.returncode == 0 and again.stdout == "", again

    # Host-side APEX public keys and the retry after apexer's mismatch error.
    keydir = idx_root / "keys/shared"
    keydir.mkdir(parents=True)
    subprocess.run(["openssl", "genrsa", "-out", str(keydir / "com.android.z.pem"), "2048"], check=True, capture_output=True)
    (keydir / "platform.x509.pem").write_text("cert")
    assert idx.sync_avb_public_keys(keydir) == ["com.android.z.avbpubkey"]
    blob = (keydir / "com.android.z.avbpubkey").read_bytes()
    assert int.from_bytes(blob[:4], "big") == 2048 and len(blob) == 8 + 2 * 256
    assert idx.sync_avb_public_keys(keydir) == []
    out_dir = idx_root / "outdir"
    (out_dir / "soong").mkdir(parents=True)
    (out_dir / "soong/build.x.ninja").write_text("")
    log = idx_root / "build.log"
    log.write_text("packages/modules/z/com.android.z.avbpubkey(pubkey) doesn't match with "
                   "vendor/lineage-priv/keys/com.android.z.pem(key).\n")
    (keydir / "com.android.z.avbpubkey").write_bytes(b"stale")
    assert idx.repair_avb_mismatch(log, keydir, out_dir) and (keydir / "com.android.z.avbpubkey").read_bytes() == blob
    assert (out_dir / "soong/build.x.ninja").exists()      # key was stale: fixing it is enough
    assert idx.repair_avb_mismatch(log, keydir, out_dir)    # already right: force Soong to look again
    assert not (out_dir / "soong/build.x.ninja").exists()
    log.write_text("FAILED: something else\n")
    assert not idx.repair_avb_mismatch(log, keydir, out_dir)

    # Finished flashable zips are staged (independent copy) and uploaded with rclone; failures stay pending.
    import zipfile, time as _time
    with (idx_root / "config.toml").open("a") as stream:
        stream.write('\n[upload]\nremote = "t:ROMForge"\n')
    product = idx_root / "upout/target/product/amethyst"
    product.mkdir(parents=True)
    with zipfile.ZipFile(product / "ROM-amethyst.zip", "w") as archive:
        archive.writestr("META-INF/com/android/metadata", "pre-device=amethyst\n")
    with zipfile.ZipFile(product / "lineage_amethyst-target_files.zip", "w") as archive:
        archive.writestr("SYSTEM/x", "x")
    record = {"id": "fixture-build-" + "0" * 32, "started": _time.time() - 5}
    assert idx.stage_upload({"device": "amethyst"}, idx_root / "upout", record) == ["ROM-amethyst.zip"]
    (product / "ROM-amethyst.zip").write_bytes(b"rebuilt")          # the next build overwrites its own zip
    drive = idx_root / "drive"
    stub = idx_root / "rclone-stub"
    stub.write_text(f"#!/bin/sh\n[ -e {idx_root}/fail ] && exit 1\nfor a; do s=$d; d=$a; done\n"
                    f"mkdir -p {drive} && cp \"$s\" {drive}/\"${{d#t:ROMForge/}}\"\n")
    stub.chmod(0o755)
    idx.rclone_binary = lambda: str(stub)
    (idx_root / "fail").touch()
    try:
        idx.upload_pending()
        raise AssertionError("failed upload must raise")
    except ForgeError as exc:
        assert "stay pending" in str(exc)
    assert [f.name for f in idx.pending_uploads()] == ["ROM-amethyst.zip"]
    (idx_root / "fail").unlink()
    assert idx.upload_pending() == {"uploaded": ["ROM-amethyst.zip"]}
    assert zipfile.ZipFile(drive / "ROM-amethyst.zip").namelist() == ["META-INF/com/android/metadata"]
    assert idx.pending_uploads() == [] and [r["result"] for r in idx.upload_status()["recent"]] == ["failed", "uploaded"]

    # A sync or build pauses running deduplication (requeued behind it) and moves queued deduplication behind it.
    from romforge import TaskSupervisor
    sup = TaskSupervisor(idx)
    running = sup.enqueue("dedup", start=False)["task"]
    queued_scan = sup.enqueue("scan", start=False)["task"]
    with closing(sup.connection()) as db, db:
        db.execute("UPDATE tasks SET state='running' WHERE id=?", (running,))
    sync = sup.enqueue("sync", "alpha", start=False)["task"]
    with closing(sup.connection()) as db:
        rows = {r["id"]: r for r in db.execute("SELECT * FROM tasks")}
    assert rows[running]["cancel"] == 2 and "Paused for sync alpha" in rows[running]["detail"]
    assert rows[queued_scan]["created"] >= rows[sync]["created"]
    sup.cancel(running)  # an explicit user cancel still wins
    with closing(sup.connection()) as db:
        assert db.execute("SELECT cancel FROM tasks WHERE id=?", (running,)).fetchone()[0] == 1

    if "--tui" in sys.argv:
        import asyncio
        from textual.app import App
        from textual.widgets import Button, DataTable, Input, Select, Static
        from romforge import Forge, TaskSupervisor, tui

        async def check(app):
            async with app.run_test() as pilot:
                await app.workers.wait_for_complete()
                assert app.query_one(DataTable).row_count == 0
                await pilot.press("f1")
                await pilot.pause()
                assert type(app.screen).__name__ == "Form", "F1 help binding failed"
                await pilot.press("escape")
                await pilot.pause()
                await pilot.press("ctrl+r")
                await pilot.pause()
                await app.workers.wait_for_complete()
                app.query_one("#do-register-file", Button).press()
                await pilot.pause()
                app.screen.query_one("#field-id", Input).value = "fixture"
                app.screen.query_one("#submit-form", Button).press()
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app.query_one(DataTable).row_count == 1
                for page in ("roms", "sync", "builds", "queue", "storage", "deduplication", "manifests",
                             "releases", "activity", "diagnostics", "settings"):
                    app.query_one(f"#nav-{page}", Button).press()
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    assert str(app.query_one("#title", Static).render()).lower() == page
                for state in ("on", "off"):
                    app.query_one(f"#do-auto-dedup-{state}", Button).press()
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    assert Forge(root).auto_dedup()["auto_after_build"] is (state == "on")
                app.query_one("#do-auto-dedup-on", Button)
                start = app.theme
                app.query_one("#do-settings", Button).press()
                await pilot.pause()
                app.screen.query_one("#field-theme", Select).value = "nord"
                await pilot.pause()
                assert app.theme == "nord", "theme preview failed"
                await pilot.press("escape")
                await pilot.pause()
                assert app.theme == start, "cancelled theme was not reverted"
                app.profile_editor("fixture")
                await pilot.pause()
                assert app.screen.query_one("#field-ccache", Select).value in {"true", "false"}
                assert app.screen.query_one("#field-variant", Select).value == "userdebug"
                await pilot.press("escape")
                await pilot.pause()
                await pilot.resize_terminal(70, 24)
                assert app.has_class("compact")
                app.query_one("#nav-deduplication", Button).press()
                await pilot.pause()
                await app.workers.wait_for_complete()
                app.query_one("#do-scan", Button).press()
                await pilot.pause()
                await app.workers.wait_for_complete()

        profile.write_text(content)
        with patch.object(App, "run", lambda app: asyncio.run(check(app))):
            tui(Forge(root))
        assert run("info", "fixture")["id"] == "fixture"
        supervisor = TaskSupervisor(forge)
        import time
        deadline = time.monotonic() + 10
        while supervisor.list()[0]["state"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.05)
        task = supervisor.list()[0]
        assert task["state"] == "succeeded", task
        assert supervisor.result(task["id"])["action"] == "scan"
        with forge.lock():
            waiting = supervisor.enqueue("scan", start=False)["task"]
            assert supervisor.enqueue("scan", start=False)["task"] == waiting
            supervisor.reconnect()
            assert next(row for row in supervisor.list() if row["id"] == waiting)["state"] == "queued"
            supervisor.cancel(waiting)
        restored = TaskSupervisor(Forge(root))
        assert next(row for row in restored.list() if row["id"] == waiting)["state"] == "cancelled"
        print("Textual sidebar, registration, resizing and detached scan checks passed")

# [build.flags]: parsing, config + profile merge, validation, and out/ not changing when flags change.
import tempfile as _tempfile
from pathlib import Path as _Path
from romforge import Forge as _FlagForge, ForgeError as _FlagError, parse_build_flags, flag_script
assert parse_build_flags("WITH_GMS=true; TARGET_X = a,b\nEMPTY=") == {"WITH_GMS": "true", "TARGET_X": "a,b", "EMPTY": ""}
try:
    parse_build_flags("WITH_GMS")
except _FlagError:
    pass
else:
    raise AssertionError("flag without = accepted")
with _tempfile.TemporaryDirectory() as _temp:
    _forge = _FlagForge(_temp)
    _forge.init()
    _cfg = _Path(_temp) / "config.toml"
    _cfg.write_text(_cfg.read_text() + '\n[build.flags]\nWITH_GMS = true\nTARGET_A = "1"\n')
    _build = {"product": "lineage_x", "variant": "userdebug", "flags": {"TARGET_A": "2", "TARGET_B": 3}}
    assert _forge.build_flags(_build) == {"WITH_GMS": "true", "TARGET_A": "2", "TARGET_B": "3"}
    for _bad in ({"TARGET_PRODUCT": "x"}, {"bad-name": "x"}, {"X": "a\nb"}):
        try:
            _forge.build_flags({"flags": _bad})
        except _FlagError:
            pass
        else:
            raise AssertionError(f"accepted {_bad}")
    _profile = {"id": "x", "device": "dev", "branch": "b", "manifest_url": "u", "manifest_file": "default.xml",
                "android_version": "16"}
    assert (_forge.output(_profile, {"variant": "userdebug"}, {}, {})
            == _forge.output(_profile, {"variant": "userdebug", "flags": {"WITH_GMS": "true"}}, {}, {}))
    assert "WITH_GMS := true" in flag_script("lineage_x", {"WITH_GMS": "true"}) and flag_script("lineage_x", {}) == ""
print("Build flag checks passed")
print("ROMForge registry smoke test passed")

# dedup auto on|off: edits one line, keeps comments, creates a missing section, leaves unusual layouts alone.
with _tempfile.TemporaryDirectory() as _temp:
    _forge = _FlagForge(_temp)
    _forge.init()
    _cfg = _Path(_temp) / "config.toml"
    assert _forge.auto_dedup() == {"auto_after_build": False, "scope": "outputs"}
    assert _forge.auto_dedup(True)["auto_after_build"] and _forge.config()["storage"]["deduplication"] == {"auto_after_build": True}
    _text = ("schema_version = 1\n\n[storage.deduplication]  # dedup\nscan_threads = 8\n# keep me\n"
             "auto_after_build = true  # note\nauto_after_queue = true\n\n[upload]\nauto_after_build = true\n")
    _cfg.write_text(_text)
    _forge.auto_dedup(True)
    assert _cfg.read_text() == _text
    _forge.auto_dedup(False)
    assert _cfg.read_text() == _text.replace("= true  # note\nauto_after_queue = true", "= false  # note\nauto_after_queue = false")
    _forge.auto_dedup(True)
    assert _forge.config()["upload"]["auto_after_build"] and not _forge.config()["storage"]["deduplication"]["auto_after_queue"]
    _text = "schema_version = 1\nstorage = { deduplication = { auto_after_build = true } }\n"
    _cfg.write_text(_text)
    try:
        _forge.auto_dedup(False)
    except _FlagError:
        assert _cfg.read_text() == _text
    else:
        raise AssertionError("rewrote an inline table")

# An upload started from a build must run in its own systemd service, not the worker's; without systemd it still starts.
import subprocess as _subprocess
from unittest.mock import patch as _patch
with _tempfile.TemporaryDirectory() as _temp:
    _forge = _FlagForge(_temp)
    _forge.init()
    _done = _subprocess.CompletedProcess
    with (_patch.object(_FlagForge, "pending_uploads", lambda self: ["x"]), _patch("romforge.shutil.which", return_value="/bin/systemd-run"),
          _patch("romforge.subprocess.Popen") as _popen, _patch("romforge.subprocess.run", return_value=_done([], 0)) as _run):
        assert _forge.start_upload() == {"started": True, "pending": 1}
        _argv = _run.call_args.args[0]
        assert any(a.startswith("--unit=romforge-upload-") for a in _argv) and _argv[-2:] == ["upload", "run"]
        assert not _popen.called
        _run.return_value = _done([], 1)
        assert _forge.start_upload()["started"] and _popen.call_args.args[0][-2:] == ["upload", "run"]
