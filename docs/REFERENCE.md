# ROMForge reference

Every option and command. For a short start, see the [README](../README.md).

ROMForge syncs and builds several Android ROMs side by side on one machine, without downloading or
storing the same data twice. It is one Python file (`romforge.py`) with a command line and a Textual
terminal dashboard.

- **Isolated ROMs.** Each ROM has its own source tree, its own local manifests, its own build output
  and its own sandboxed build. Nothing one ROM does can change another.
- **Shared Git history.** History that ROMs have in common (AOSP, common forks, Clang and other
  prebuilts) is downloaded once into a shared object store and reused by every ROM.
- **Deduplicated files.** On Btrfs or XFS, identical source files and build outputs are stored once
  (copy-on-write). Editing a file in one ROM never affects another.
- **Background tasks.** Syncs and builds run as durable background tasks. Rate limits and network
  drops are retried automatically.
- **Automatic uploads.** Finished ROM zips can be copied to one Google Drive folder (or any rclone
  remote) without you doing anything.

**Contents:** [Quick start](#quick-start) · [1. Disk and filesystem](#1-disk-and-filesystem) ·
[2. Install](#2-install) · [3. Data root and config](#3-data-root-and-config) ·
[4. Add a ROM](#4-add-a-rom) · [5. Local manifests](#5-local-manifests) · [6. Sync](#6-sync) ·
[7. Build](#7-build) · [8. Uploads](#8-uploads) · [9. Storage and dedup](#9-storage-and-dedup) ·
[10. Dashboard](#10-dashboard) · [Command reference](#command-reference) ·
[Troubleshooting](#troubleshooting) · [Tests](#tests)

---

## Quick start

Once the disk, tools and data root are set up (sections 1–3):

```bash
romforge add lunaris                       # register profiles/lunaris.toml
romforge manifest source lunaris https://github.com/you/local_manifests --branch sixteen --yes
romforge task start sync lunaris           # download the source in the background
romforge task start build lunaris          # build after the sync (tasks run in order)
romforge task list                         # watch progress
romforge                                   # or do all of this from the dashboard
```

---

## 1. Disk and filesystem

Decide this **before** the first sync. Moving hundreds of gigabytes later is slow.

| Filesystem | Shared Git store | Source/output dedup | Compression | Verdict |
|---|---|---|---|---|
| **Btrfs** | ✓ | ✓ reflink + extent dedup | ✓ zstd | **Recommended** |
| **XFS** (`reflink=1`) | ✓ | ✓ reflink + extent dedup | – | Good (slightly faster builds) |
| ext4 | ✓ | ✗ (measure only) | – | Works, but every checkout and output is a full copy |
| NTFS / FAT / exFAT / `/mnt/c` | ✗ | ✗ | – | **Never.** Android cannot build there |

On this machine, Evolution X + RisingOS + LineageOS synced (about 3,700 projects) took ~680 GB on ext4
and 288 GB on Btrfs with zstd:3, before any source dedup.

Rules, whichever you pick:

- The data root must be on a Linux filesystem, with no spaces in its path (an Android build rule).
- Keep everything under **one data root on one filesystem**. Hard links and reflinks cannot cross
  filesystems.
- Leave headroom. A sync refuses to start below 80 GB free (`min_sync_free_bytes`). A first build
  of one ROM adds roughly 45–55 GB; a rebuild adds less.

Preparing a dedicated disk (check the device name carefully, `mkfs` erases it):

```bash
lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS
sudo apt install btrfs-progs                  # XFS: xfsprogs
sudo mkfs.btrfs -L AndroidBuilds /dev/sdX     # XFS: sudo mkfs.xfs -L AndroidBuilds -m reflink=1 /dev/sdX
sudo mkdir -p /mnt/android-builds
sudo blkid /dev/sdX                           # copy the UUID
```

`/etc/fstab` (`nofail` lets the machine boot without the disk):

```
UUID=<uuid>  /mnt/android-builds  btrfs  defaults,noatime,compress=zstd:3,nofail  0 0
# XFS:  UUID=<uuid>  /mnt/android-builds  xfs  defaults,noatime,nofail  0 0
```

```bash
sudo mount /mnt/android-builds
sudo btrfs subvolume create /mnt/android-builds/romforge   # XFS: sudo mkdir /mnt/android-builds/romforge
sudo chown $USER:$USER /mnt/android-builds/romforge
```

Android builds also want about 32 GB of RAM plus swap.

---

## 2. Install

```bash
sudo apt install git git-lfs python3 python3-venv repo bubblewrap rsync ccache util-linux \
                 btrfs-progs duperemove          # xfsprogs instead of btrfs-progs on XFS
git lfs install
python3 -m venv ~/.venvs/romforge
~/.venvs/romforge/bin/pip install textual rich psutil     # for the dashboard
```

| Tool | Used for |
|---|---|
| Python 3.11+ | ROMForge itself |
| git, git-lfs | Syncing (some ROMs keep large files in LFS) |
| repo | Launcher only. ROMForge pins its own Repo version in `<root>/toolchain/git-repo` |
| bubblewrap (`bwrap`) ≥ 0.10 | Sandboxed builds (overlay support is needed to mount signing keys) |
| ccache | Optional compiler cache (`[cache] ccache = true`) |
| duperemove, btrfs-progs | Extent-level dedup on Btrfs/XFS |
| rsync | Snapshots, migration copies, SourceForge publishing |
| systemd (user session) | Keeps the task worker running after you close the terminal; caps dedup memory |
| rclone | Only if you upload to an rclone remote instead of a Windows folder |

Android's own build dependencies (the AOSP "Establishing a build environment" page) are needed for
building, not for syncing.

---

## 3. Data root and config

```bash
ln -s /mnt/android-builds/romforge ~/romforge-data    # short path; ROMForge resolves the link
alias romforge='~/.venvs/romforge/bin/python ~/romforge/romforge.py --root ~/romforge-data'
romforge init                     # create the folders and state database
romforge doctor                   # check tools, filesystem, sandbox, free space
romforge dedup doctor --probe     # confirm reflink/dedup work on this disk
```

Put the `alias` line in `~/.bashrc`. **Always pass `--root`** (the alias does). Without it ROMForge
uses the script's own folder, which is a different, empty data set.

What lives in the data root:

| Folder | Contents |
|---|---|
| `profiles/` | One `<id>.toml` per ROM |
| `manifests/<id>/` | That ROM's local manifests, Git source record, resolved and upstream manifests |
| `workspaces/<id>/` | That ROM's source checkout |
| `output/<id>/` | That ROM's build output (appears as `out/` inside the build) |
| `storage/repositories/` | Shared Git object store, plus each ROM's links into it |
| `storage/ccache/` | Shared compiler cache |
| `keys/` | Signing keys (`keys/shared` is used by every ROM) |
| `uploads/` | ROM zips waiting to upload, and upload history |
| `releases/`, `snapshots/` | Verified release folders and pinned manifest snapshots |
| `logs/`, `state/`, `reports/` | Logs, the task database, locks and reports |

### `config.toml`

```toml
schema_version = 1
min_sync_free_bytes = 85899345920   # 80 GiB: refuse to start a sync below this

[repo]
shared_objects = true               # use the shared Git object store (keep on)

[storage.deduplication]
backend = "auto"                    # duperemove if installed, else built-in whole-file dedup
managed_only = true                 # your promise that only ROMForge writes to the ROM folders
scan_threads = 8
memory_limit_gb = 6                 # cap for dedup/scan/compare, page cache included (0 = no cap)
auto_after_build = true             # queue a dedup after every successful build
# auto_scope = "outputs"            # what that automatic dedup covers: outputs (default), sources or all
# duperemove_max_files = 100000     # files per duperemove run; bigger trees run in chunks
# auto_after_queue = true

[upload]
remote = 'G:\My Drive\ROMs'   # a Windows folder, or an rclone "remote:folder"
auto_after_build = true

# [build.flags]                    # extra build flags for EVERY ROM; a profile's [build.flags] overrides
# WITH_GMS = "true"

# [storage.output_retention]
# keep_archives_per_profile = 1     # how many archived outputs "storage gc" keeps

# [sourceforge]                     # only for "publish"
# project = "myproject"
# user = "myuser"
```

- **`managed_only`.** Leave it off if other tools build in the ROM folders behind ROMForge's back.
  Dedup still checks for programs using the folders, and the kernel verifies bytes before sharing them.
- **`memory_limit_gb`.** Dedup reads hundreds of gigabytes. Under WSL that can fill the page cache
  and freeze Windows, so dedup, scan and compare run at `nice 19`, low CPU weight and this memory
  ceiling. Above it they are throttled. At 1.5× the limit, or once they have used as much swap as the
  limit, the kernel stops them, instead of letting them fill swap for days.
- **`auto_after_build`.** Switch it in the dashboard (**Settings → Enable/Disable auto dedup**) or with
  `romforge dedup auto on|off`. It is read when a build finishes, so a change also applies to a build that is already running.
- **`auto_scope`.** The automatic dedup after a build covers only `outputs`, the folders that just
  changed. To share sources as well, run `romforge task start dedup sources` (or with no scope, for all) when the PC is idle.
- **`duperemove_max_files`.** duperemove's memory grows with the number of files in one run. Bigger
  trees are split into runs of about this many files. The same path in every ROM stays in the same
  run, so identical files across ROMs still get shared.

---

## 4. Add a ROM

Create `profiles/<id>.toml` in the data root. The file name must match `[rom].id`.

```toml
[rom]
id = "lunaris"
name = "Lunaris AOSP"
android_version = "16"

[manifest]
url = "https://github.com/Lunaris-AOSP/android.git"
branch = "16.2"
# file = "default.xml"

[device]
codename = "amethyst"

[sync]                        # optional; defaults shown
# jobs = <CPU count>          # repo sync -j
# current_branch_only = true  # -c
# force_sync = true           # --force-sync (keep on)
# tags = false                # --no-tags
# optimized_fetch = true
# git_lfs = true

[build]                       # add once you know the ROM's build recipe
product = "lineage_amethyst"
variant = "userdebug"
release = "bp4a"              # optional; checked against TARGET_RELEASE
setup_command = "source build/envsetup.sh && lunch lineage_amethyst-bp4a-userdebug"
build_command = "m bacon -j{jobs}"    # {jobs} and {target} are filled in
# pre_build = "..."           # extra shell before the build command
# post_build = "..."
# jobs = 16
# keys = "shared"             # key set under keys/ (default: shared)
# env = { SOME_VAR = "x" }  # environment variables for the build shell
# artifacts = ["target/product/amethyst/Lunaris-*.zip"]   # makes a verified release folder

[build.flags]                 # optional: make variables for the product makefile (section 7)
# WITH_GMS = "true"
# TARGET_BOOT_ANIMATION_RES = "1080"

[cache]
ccache = true
```

```bash
romforge add lunaris       # register it
romforge list              # all registered ROMs
romforge info lunaris      # the parsed profile
```

Dashboard: **ROMs → Register** (and **Configure** to edit the build recipe).

---

## 5. Local manifests

Each ROM has its own local manifests in `manifests/<id>/local_manifests/`. They are copied into the
checkout's `.repo/local_manifests/` at sync time. They are never shared between ROMs, so changing one
ROM's device trees cannot break another.

**From a Git repository (recommended).** Every top-level `.xml` on the branch is installed.
`update` pulls the latest commit, adding, changing or removing files to match the repo. Files
you imported separately are left alone.

```bash
romforge manifest source lunaris https://github.com/you/local_manifests --branch sixteen --dry-run   # preview
romforge manifest source lunaris https://github.com/you/local_manifests --branch sixteen --yes
romforge manifest update lunaris --yes                 # pull the latest from the same repo/branch
```

**Leaving out a file from the repo** (for example building one ROM without the kernel source):

```bash
romforge manifest update lunaris --exclude amethyst-kernel.xml --yes   # skip it for this ROM only
romforge manifest update lunaris --exclude a.xml --exclude b.xml --yes # several
romforge manifest update lunaris --exclude '' --yes                    # clear: include everything again
```

The exclude list is saved with the source, so later updates (and TUI resyncs) keep it. Passing
`--exclude` replaces the whole list; leaving it off keeps the current list.

**Single files:**

```bash
romforge manifest put lunaris amethyst.xml ./amethyst.xml --yes          # local file
romforge manifest put lunaris amethyst.xml https://.../amethyst.xml --yes   # or an https link
romforge manifest remove lunaris amethyst.xml --yes
romforge manifest list lunaris
```

**Checking the result without syncing:**

```bash
romforge manifest inspect lunaris        # resolve upstream + local manifests, count projects
romforge manifest resolved lunaris       # the manifest pinned by the last verified sync
romforge manifest upstream lunaris       # the ROM's manifest without local changes
romforge manifest source-info lunaris    # which repo/branch/commit, owned and excluded files
```

Any change to local manifests needs a **new sync** before it reaches the checkout.

Dashboard: **Manifests** page. It has *From Git repo*, *Update from repo*, *Exclude / include* (on
the selected file; excluded files stay listed as `· excluded`), *Import XML*, *Edit XML*,
*Remove XML* and *Resolve manifest*. Each one previews before changing anything.

---

## 6. Sync

```bash
romforge task start sync evolutionx      # sync the most AOSP-heavy ROM first: it fills the shared store
romforge task start sync lunaris         # later ROMs reuse what is already downloaded
romforge task list                       # progress, retries, results
```

Tasks run **one at a time, in the order queued**. Syncs and builds pause a running dedup/scan/compare,
which continues afterwards. Direct commands do too: if `manifest update`, a TUI action or anything else
needs the lock while background dedup holds it, dedup pauses, the command runs, and dedup resumes. A
running sync or build is never interrupted; the command fails with "holds the operation lock" instead. Things that happen automatically:

- **Rate limits** (`RESOURCE_EXHAUSTED`, HTTP 429) are retried after 5, 10, 15 … minutes with
  fewer parallel downloads each time (16 → 8 → 4 → 2). This is normal on the first big sync.
- **Network drops** (early EOF, RPC failed, hung up) are retried up to 3 times.
- **Interrupted syncs** resume. Half-created Git folders go to `.repo/romforge-quarantine/` instead
  of being deleted.
- **After a verified sync:**
  - New Git objects are linked into the shared store.
  - Identical packs are merged.
  - The cross-ROM repository index is refreshed.
  - The resolved manifest is pinned to `manifests/<id>/resolved.xml`.

A foreground sync (`romforge sync lunaris`) does the same thing without the queue.

---

## 7. Build

```bash
romforge task start build lunaris        # queued, in the background (recommended)
romforge build lunaris                   # foreground
romforge build lunaris --sync            # sync first, then build
romforge history lunaris                 # past builds: result, time, output, upload
romforge logs lunaris                    # list log files
romforge logs lunaris --tail <logfile>   # follow a log live
```

How a build runs:

- **Sandbox.** It runs in a bubblewrap sandbox: no network, no home directory, no other ROM.
- **Private writable layer.** The checkout gets a temporary writable layer, so setup scripts that
  generate files in the tree work. Nothing they write survives the build, and the real checkout never
  changes.
- **Output.** `output/<id>/` appears as the usual in-tree `out/`.
- **Checks before compiling.** ROMForge checks that the setup command selected the profile's product,
  variant, release and device (`Unexpected TARGET_…` means it didn't).
- **Read-only access to the shared Git store.** The ROM's own reference links and the shared object
  store are mounted read-only, so git commands inside the build work, for example `repo manifest -r`
  for `build-manifest.xml`.
- **Shell options.** The ROM's own shell code runs with `set -e` but not `pipefail`, because vendor
  scripts often use `producer | head`, which would otherwise abort the build.

After a successful build, ROMForge stages the ROM zip for upload (section 8), queues an output dedup
if `auto_after_build` is set, and makes a verified release folder if `[build].artifacts` is set.

### Extra build flags (`[build.flags]`)

These are flags that would normally be added to the device's `lineage_<device>.mk`, such as `WITH_GMS := true`
or `TARGET_BOOT_ANIMATION_RES := 1080`. They are kept in ROMForge instead, so each ROM can differ while
sharing one device tree:

- **Every ROM:** `config.toml` → `[build.flags]`
- **One ROM:** the profile's `[build.flags]` (overrides the global value), or in the dashboard
  **ROMs → Configure → Extra build flags**, written as `WITH_GMS=true; TARGET_BOOT_ANIMATION_RES=1080`.

How they're applied:

- Before `lunch`, ROMForge finds the device makefile that sets `PRODUCT_NAME := <product>` and adds
  `NAME := value` lines at its top.
- This happens inside the sandbox's temporary layer, so the real checkout never changes and a sync never
  conflicts with it.
- The build log shows `romforge: build flags in <file>: …`, and `history` records the flags used.
- Changing flags doesn't start a new output folder. GMS ↔ vanilla builds incrementally in the same `out/`.
- Variables ROMForge checks itself (`PRODUCT_NAME`, `PRODUCT_DEVICE`, `TARGET_PRODUCT`,
  `TARGET_BUILD_VARIANT`, `TARGET_RELEASE`, `TARGET_DEVICE`, `OUT_DIR`) can't be flags.

GMS only works if the ROM's sources include it. Lunaris syncs `vendor/pixel/gms`, Evolution X `vendor/gms`.
Some ROMs pick GMS in the setup command instead. Axion, for example, uses `axion amethyst userdebug gms`
(vs `va` for vanilla), so change `setup_command` there.

### Signing keys

Release keys go in `<root>/keys/shared/`, and every ROM signs with that set, so apps and updates stay
compatible between ROMs. A ROM can use another set with `[build] keys = "other"` (for `keys/other/`).
The folder is mounted into the build at `vendor/lineage-priv/keys`, where device trees include
`keys.mk`. It stays outside the checkout, so a sync never touches it and no other ROM sees it. Keep it
private (`chmod 700`).

```bash
romforge keys source https://github.com/you/lineage-priv_keys --branch main   # once, from a private repo
romforge keys update                                                          # pull changes
romforge keys info                                                            # where they came from
```

Before each build, ROMForge writes or refreshes `<apex>.avbpubkey` next to every `<apex>.pem`. Without
it, Soong pairs the AOSP public key with your private key and apexer fails with
`… .avbpubkey(pubkey) doesn't match …`. If that error still appears, ROMForge fixes the named keys,
makes Soong re-analyse and retries once.

Dashboard: **Settings → Signing keys from Git / Update signing keys**.

### Other build commands

```bash
romforge clean lunaris --yes             # archive (not delete) the current output; next build starts fresh
romforge storage gc --dry-run            # which archived outputs would be deleted (retention policy)
romforge verify lunaris                  # re-check the checkout against the last synced manifest
```

---

## 8. Uploads

Every finished build's flashable zip goes into **one folder**; sort it yourself afterwards.

**Which files.** Only top-level zips in `out/target/product/<device>/` that this build wrote and that
contain Android OTA metadata for the device. target-files and image zips are skipped.

**How.**
1. The zip is copied (a free reflink copy on Btrfs/XFS) into `uploads/pending/<build id>/`.
2. A separate background process uploads it, so the next sync or build doesn't wait. A later build
   overwriting its own zip doesn't affect the copy being uploaded.
3. A file only counts as uploaded after a checksum check, and then the pending copy is deleted.
   Failed uploads stay pending until retried.

**Destination, either:**

- **A Windows folder synced by Google Drive for desktop** (works when an organisation blocks rclone):
  `remote = 'G:\My Drive\ROMs'`. The copy goes through WSL with robocopy (restartable),
  and the SHA-256 is then compared with Windows' `Get-FileHash`. Drive for desktop does the actual upload.
- **An rclone remote:** `rclone config create gdrive drive scope=drive.file` once, then
  `remote = "gdrive:ROMForge"`. rclone verifies the checksum itself.

A rebuild with the same zip name replaces the file in the folder. To keep both, rename the first one
in Drive before the next build finishes uploading.

```bash
romforge upload status                 # destination, pending files, recent results
romforge upload add path/to/rom.zip    # queue any file and start uploading
romforge upload start                  # upload pending files in the background (log: logs/upload.log)
romforge upload run                    # the same, in the foreground
```

Dashboard: **Settings** shows the upload state; **Upload pending ROMs** retries.

---

## 9. Storage and dedup

```bash
romforge storage                       # where the space goes, per folder
romforge repos overlap --objects       # which repositories the ROMs share, and how much forks share
romforge repos report                  # last overlap report
romforge repos show frameworks/base    # which ROMs use a repository
romforge repos consolidate             # store identical Git packs once (also runs after every sync)
romforge task start dedup              # share identical source/output files (Btrfs/XFS)
romforge task start dedup outputs      # only build outputs (sources: only checkouts)
romforge dedup report                  # what dedup found and shared
```

How sharing works:

1. **Git history.** There is one shared store in `storage/repositories/objects/`, keyed by repository
   URL.
   - Each ROM's `.repo` borrows from it through Git alternates. The alternates point at
     `storage/repositories/references/<id>/`, that ROM's links into the store.
   - Forks borrow from the original's store, so only the fork's own changes are downloaded.
2. **Identical packs.** These are hard-linked, but only after a byte-for-byte index and checksum match.
   Packs never change once written.
3. **Checkouts and outputs.** These are shared at the block level with copy-on-write (reflink /
   extent dedup), never with hard links, because an in-place edit would leak into other ROMs.
   - Output folders are never merged; only identical blocks are shared.
   - Files in use are skipped.

The shared store is never garbage-collected (`gc.auto=0`, `gc.pruneExpire=never`), because ROMs depend
on its objects. Don't run `git gc --prune` inside it.

`du` and `df` don't show shared extents, so ROMForge only reports savings it has measured.

---

## 10. Dashboard

```bash
romforge          # no command opens the dashboard
```

**Pages:** Overview, ROMs, Sync, Builds, Queue, Storage, Deduplication, Manifests, Repositories,
Releases, Activity, Diagnostics, Settings.

**Keys:** **F1** help, **Ctrl+R** refresh, **Ctrl+Q** quit.

Long operations go to the Queue and keep running after you close the dashboard or terminal. The task
worker runs as a systemd user service (`romforge-worker-*`), and the dashboard reconnects to it when
reopened. The worker does not survive a reboot or `wsl --shutdown`. Interrupted syncs resume when the
next task starts; interrupted builds must be queued again.

---

## Command reference

Every command takes the global options before it:
`romforge [--root DIR] [--json] [--progress] <command> …`

- **`--root DIR`.** The data root (the alias sets it).
- **`--json`.** Machine-readable output and errors.
- **`--progress`.** Progress updates on stderr.

### Getting help

```bash
romforge --help                  # all commands with a one-line description
romforge <command> --help        # that command's arguments, e.g. romforge build --help
romforge <command> <action> --help   # e.g. romforge manifest update --help
```

Commands that change or delete things refuse to run without either `--dry-run` (preview only, nothing
changes) or `--yes` (do it). Run with `--dry-run` first when unsure.

### Setup and ROMs

| Command | What it does |
|---|---|
| `init` | Creates the data root folders and state database. Safe to re-run. |
| `doctor` | Reports tools found, filesystem, WSL, free space, build jobs and whether the sandbox works. |
| `status` | Data root, number of registered ROMs, invalid profiles, workspace mode. |
| `add <id>` | Registers `profiles/<id>.toml` after validating it. |
| `list` | Lists registered ROMs. |
| `info <id>` | Shows a ROM's parsed profile. |
| `remove <id> --dry-run\|--yes` | Unregisters a ROM. **Deletes no files**: workspace, output and logs stay. |

### Background tasks (`task`)

| Command | What it does |
|---|---|
| `task start <kind> [id]` | Queues a task. Kinds: `sync`, `build`, `verify`, `switch`, `inspect` (need a ROM id); `dedup`, `scan`, `compare`, `fsck`, `overlap`, `consolidate` (whole data root). `dedup`/`scan` take an optional scope: `sources` or `outputs`. Starts the worker if needed; only one worker waits at a time. |
| `task list` | All tasks with state (`queued`, `running`, `succeeded`, `failed`, `cancelled`, `interrupted`), attempts, log path and error. |
| `task cancel <task-id>` | Cancels a queued task, or stops a running one. |
| `task retry <task-id>` | Queues a failed or cancelled task again. |
| `task result <task-id>` | The finished task's result. |
| `task resume` | Starts the worker if tasks are waiting (e.g. after a reboot). |
| `task worker`, `task perform` | Internal: what the background worker runs. |

### Sync and verify

| Command | What it does |
|---|---|
| `sync <id> \| --all [--jobs N] [--dry-run]` | Syncs in the foreground: installs local manifests, `repo sync`, links objects into the shared store, pins the resolved manifest. `--dry-run` shows the plan. |
| `verify <id> \| --all` | Checks the checkout still matches the last synced manifest (clean projects, right commits). |
| `diff <idA> <idB>` | Compares two ROMs' synced manifests: same commit, different revision, different remote, only in one. |
| `switch <id>` | Validates a synced ROM and marks it active (mainly for single-workspace mode). |
| `repair --dry-run\|--yes` | Recovers an interrupted single-workspace switch. Rarely needed. |
| `fsck` | Runs `git fsck` over every repository in the shared store. |

### Build

| Command | What it does |
|---|---|
| *(profile/config)* `[build.flags]` | Extra make variables for the product makefile, e.g. `WITH_GMS = "true"`. See "Extra build flags". |
| `build <id>` | Builds in the foreground, sandboxed. Options: `--jobs N`, `--target T` (fills `{target}`), `--device D` (must match the profile), `--sync` (sync first), `--clean` (archive the old output first), `--dedup-after`. |
| `history <id>` | Past builds, newest first: result, times, output, disk growth, upload state. |
| `logs <id>` | Lists the ROM's sync and build logs. `--tail <logfile>` follows one live. |
| `clean <id> --dry-run\|--yes` | Archives (does not delete) the current output, so the next build starts from scratch. |
| `queue add <id>` / `queue start [--keep-going] [--retry] [--dedup-after-queue]` / `queue status` / `queue stop` | Older sync-then-build queue that runs in the foreground. `task start` is the usual way. |

### Local manifests (`manifest`)

| Command | What it does |
|---|---|
| `manifest list <id>` | Local manifest files for the ROM. |
| `manifest source <id> <git-url> --branch B [--exclude F.xml]… --dry-run\|--yes` | Installs every top-level `.xml` from a Git branch and remembers the source. GitHub `/tree/<branch>` links are accepted. |
| `manifest update <id> [--exclude F.xml]… --dry-run\|--yes` | Pulls the latest commit from the remembered source. `--exclude` sets which repo files to skip (saved); `--exclude ''` clears it. |
| `manifest source-info <id>` | Remembered repo, branch, commit, installed and excluded files. |
| `manifest put <id> <file.xml> <path-or-https-url> --dry-run\|--yes` | Adds or replaces one file. |
| `manifest remove <id> <file.xml> --dry-run\|--yes` | Removes one file. |
| `manifest inspect <id>` | Resolves the upstream manifest plus local manifests without syncing; reports project counts. |
| `manifest resolved <id>` / `manifest upstream <id>` | Prints the pinned manifest from the last sync / the ROM's own manifest. |

### Signing keys (`keys`)

| Command | What it does |
|---|---|
| `keys source <git-url> --branch B [--name shared]` | Imports a key set from a (private) Git repo into `keys/<name>`. |
| `keys update [--name shared]` | Pulls the latest keys from the remembered repo. Never while a build runs. |
| `keys info [--name shared]` | Where the key set came from. |

### Uploads (`upload`)

| Command | What it does |
|---|---|
| `upload status` | Destination, whether an upload is running, pending files, recent results. |
| `upload add <file>` | Stages any file (e.g. an older ROM zip) and starts uploading. |
| `upload start` | Uploads pending files in a background process. |
| `upload run` | Uploads pending files in the foreground; fails if any upload fails (they stay pending). |

### Storage, repositories and dedup

| Command | What it does |
|---|---|
| `storage` | Space used per data-root folder, plus volume used/free. |
| `storage analyse` | The same, plus retained outputs/workspaces and shared repositories. |
| `storage gc [--profile id] --dry-run\|--yes` | Deletes archived outputs past the retention policy. Never prunes Git objects. |
| `storage deduplicate\|optimise --dry-run\|--yes` | Shortcuts for `dedup apply`. |
| `repos overlap [--objects] [--rom id]…` | Resolves every ROM's manifest and grades which repositories they share; `--objects` measures shared Git objects between forks. |
| `repos report` | Summary of the last overlap report. |
| `repos show <url-or-path>` | Which ROMs use matching repositories, at which paths. |
| `repos consolidate [--dry-run]` | Hard-links identical Git packs across the store. |
| `dedup doctor [--probe]` | Whether this filesystem supports reflink/dedup; `--probe` tests with throwaway files. |
| `dedup auto [on\|off]` | Shows or switches the automatic dedup after builds (`off` also turns off `auto_after_queue`). |
| `dedup status` / `dedup report` / `dedup history` | Current state / last results / past runs. |
| `dedup scan [--sources\|--outputs] [--roms a,b] [--changed-only]` | Indexes files and finds identical ones. Changes nothing. |
| `dedup compare [ids…] [--extents [KiB]]` | How much two or more ROMs have in common, whole files or aligned blocks. |
| `dedup plan` | What `apply` would share. |
| `dedup apply [--dry-run] [--resume] [--changed-only]` | Shares identical data (kernel-verified, skips files in use). |
| `dedup verify` | Re-checks that shared files are still identical. |
| `dedup discard-pending --yes` | Archives a stuck dedup journal without touching files. |
| `dedup estimate <roms> <source_gb> <output_gb> <src_%> <out_%> <cache_gb> <headroom_gb>` | Planning calculator for disk size. |
| `dedup compression <id> <zstd\|lzo\|zlib\|none> --dry-run\|--yes` | Sets Btrfs compression on a ROM's output folder. |
| `dedup snapshot <id> --dry-run\|--yes` | Read-only Btrfs snapshot of a ROM's output folder. |
| `dedup migration-plan <dest>` / `dedup migration-copy <dest> --yes` | Inspects / makes a verified copy of the data root elsewhere (originals untouched). |

### Snapshots, releases and device work

| Command | What it does |
|---|---|
| `snapshot create <id>` | Saves the ROM's exact synced manifest (every commit) to `snapshots/`. |
| `snapshot list` | Saved snapshots. |
| `snapshot restore <id> <snapshot-id> --dry-run\|--yes` | Creates a **new** profile pinned to that snapshot; the existing ROM is untouched. |
| `publish <id> <build-id> --dry-run\|--yes` | Uploads a verified release folder to SourceForge with rsync (needs `[sourceforge]`). |
| `ota <id> <build-id> <https-base-url>` | Prints LineageOS-style OTA updater JSON for a release. |
| `device diff <idA> <idB>` | Like `diff`, limited to `device/`, `kernel/`, `vendor/`, `hardware/`. |
| `device cherry-pick --from A --to B --project P --commit SHA --dry-run\|--yes` | Prepares and checks a patch from one ROM's project for another, as a review patch. The target checkout is not changed. |

---

## Troubleshooting

| Message | Meaning / fix |
|---|---|
| `Retrying in N min (server rate limit)` | Google throttling. Nothing to do; it retries with fewer jobs. |
| `Another ROMForge process holds the operation lock` | A sync, build or other command is running (background dedup would have paused itself); wait, or check `task list`. |
| `Insufficient storage for sync` | Below `min_sync_free_bytes`; free space or lower the floor. |
| `Upstream changed the identity of shared reference …` | A repository at a path now comes from a different URL. Fixed automatically on a fresh workspace; otherwise use a new profile. |
| `Untracked source link escapes workspace` | A symlink points outside the tree and isn't committed in Git; remove or commit it. |
| `Repository not found` | The manifest points at a deleted or renamed repo (or a deleted local manifest branch); fix it in a local manifest. |
| `Unexpected TARGET_PRODUCT / TARGET_DEVICE / TARGET_RELEASE` | The setup command lunched something other than the profile says. Fix `setup_command` or the profile. |
| Build exits 141 with no error | A pipeline got SIGPIPE under `pipefail`. ROMForge no longer applies `pipefail` to ROM scripts; check `pre_build`/`build_command` for your own `\| head`. |
| `unable to normalize alternate object path` | Git couldn't reach the shared store from inside the build; fixed by mounting the ROM's reference links. Re-run the build. |
| Sync log: `<path> moved from <old remote> to <new remote>; old checkout kept at …` | Normal. The ROM moved a project to a fork. ROMForge moves the clean old checkout to `storage/retired/<rom>/<time>/` (never deleted) and checks the project out fresh. It still stops if that checkout has local changes or commits. Delete old entries in `storage/retired/` when you no longer need them. |
| `ninja may be stuck` | Usually one long step (e.g. kernel modules). Check CPU use before cancelling. |
| `<apex>.avbpubkey(pubkey) doesn't match …` | Fixed automatically when keys are in `keys/`. |
| `SELinux seinfo 'bluetooth' expects a different certificate` | The ROM's stock `config.mk` points the Bluetooth SELinux signature at AOSP test keys, so Bluetooth would crash-loop on the phone. Add `PRODUCT_MAINLINE_BLUETOOTH_SEPOLICY_DEV_CERTIFICATES := vendor/lineage-priv/keys` to `keys/<set>/keys.mk` and rebuild. ROMForge checks this after every build with keys and fails the build before upload. |
| Build killed (exit 143) | Something stopped the worker (reboot, `wsl --shutdown`). Queue the build again; it continues from the existing output. |
| Upload `sha256 MISMATCH` / `robocopy … not reachable` | The Windows drive wasn't available (Drive for desktop not running or not signed in). Start it, then `upload start`. |
| Dedup: `Every selected tree is in use` | A program has a file or working directory in a ROM folder; close it. |
| Dedup: `managed_only opt-in` | Set `managed_only = true` if only ROMForge writes there. |
| PC freezes during dedup | Lower `memory_limit_gb` (WSL counts page cache as memory). |
| Dedup task stopped with exit 137 / `oom` | It reached the hard ceiling (1.5× `memory_limit_gb`). Lower `duperemove_max_files` or raise the limit. |
| `romforge: pausing background deduplication` | Normal: a direct command needed the lock. Dedup continues once it finishes. |

## Tests

```bash
~/.venvs/romforge/bin/python test_romforge.py --tui     # registry, tasks, uploads, dashboard
~/.venvs/romforge/bin/python test_dedup.py
TMPDIR=/mnt/android-builds/tmp ~/.venvs/romforge/bin/python test_migration.py   # needs a real disk, not tmpfs
```
