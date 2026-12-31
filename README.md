# ROMForge

Sync and build several Android ROMs on one Linux machine, from a terminal dashboard or the command line.

- Each ROM gets its own source, local manifests and output. Git history they share is downloaded once.
- Syncs and builds run in the background, so you can close the terminal.
- Finished zips can be uploaded to Google Drive automatically.

![Dashboard](docs/dashboard.svg)

## Requirements

- Linux or WSL2 with systemd, and Python 3.11+
- About 32 GB of RAM plus swap
- A few hundred GB free on a Linux disk. Btrfs is best because identical files are stored once. `/mnt/c` won't work.
- The [Android build packages](https://source.android.com/docs/setup/start/requirements)

## Install

These commands are for Ubuntu/Debian.

**1. Install the tools and ROMForge**

```bash
sudo apt install git git-lfs python3 python3-venv repo bubblewrap rsync ccache btrfs-progs duperemove
git lfs install
git clone https://github.com/bluekyeet/romforge.git ~/romforge
python3 -m venv ~/.venvs/romforge
~/.venvs/romforge/bin/pip install textual rich psutil
```

**2. Choose where the ROMs go**

Use a folder on your big disk, with no spaces in the path:

```bash
mkdir -p /path/to/big-disk/romforge
ln -s /path/to/big-disk/romforge ~/romforge-data
```

**3. Add the `romforge` command**

```bash
echo "alias romforge='~/.venvs/romforge/bin/python ~/romforge/romforge.py --root ~/romforge-data'" >> ~/.bashrc
source ~/.bashrc
```

**4. Set up and check**

```bash
romforge init
romforge doctor     # "sandbox_available" must be True to build
```

Then put this in `~/romforge-data/config.toml` **before your first sync**, so ROMs share Git history:

```toml
schema_version = 1

[repo]
shared_objects = true
```

## Add a ROM

Create `~/romforge-data/profiles/lunaris.toml`. The file name must match `id`.

```toml
[rom]
id = "lunaris"
name = "Lunaris AOSP"
android_version = "16"

[manifest]
url = "https://github.com/Lunaris-AOSP/android.git"
branch = "16.2"

[device]
codename = "amethyst"

[build]
product = "lineage_amethyst"
variant = "userdebug"
release = "bp4a"
setup_command = "source build/envsetup.sh && lunch lineage_amethyst-bp4a-userdebug"
build_command = "m bacon -j{jobs}"
```

Change the device, branch and build commands to match your ROM's own instructions.

## Use the dashboard (TUI)

Run `romforge` with no command. Use the mouse, or **Tab** and **Enter**.

1. **ROMs → Register TOML**: enter the ROM's id (`lunaris`). **Register** lets you fill in a form instead of writing the file.
2. **Manifests → From Git repo**: add the local manifests for your device.
3. **Sync → Queue sync**: download the source.
4. **Builds → Queue build**: build it.
5. **Queue**: watch, cancel or retry tasks.

**F1** help · **Ctrl+R** refresh · **Ctrl+Q** quit (tasks keep running)

## Use the command line (CLI)

```bash
romforge add lunaris
romforge manifest source lunaris https://github.com/you/local_manifests --branch main --yes
romforge task start sync lunaris
romforge task start build lunaris      # runs after the sync
romforge task list
```

The zip ends up under `~/romforge-data/output/lunaris/`, in `target/product/<device>/`.

| Command | What it does |
|---|---|
| `task list` | Show tasks and their ids |
| `task cancel <task-id>` / `task retry <task-id>` | Stop a task, or run it again |
| `manifest update <rom> --yes` | Get the latest local manifests (sync afterwards) |
| `history <rom>` | Past builds |
| `logs <rom>` | List logs; add `--tail <file>` to read one |
| `clean <rom> --yes` | Start the next build fresh; the old output is kept |
| `storage` | See what is using space |

Add `--help` to any command for its options.

## Upload to Google Drive (optional)

Add this to `config.toml`:

```toml
[upload]
remote = "gdrive:ROMs"              # an rclone remote
# remote = 'G:\My Drive\ROMs'       # or, on WSL, a Google Drive for desktop folder
auto_after_build = true
```

For rclone, first run `rclone config create gdrive drive scope=drive.file`. Check uploads with `romforge upload status`.

## If something goes wrong

- **A task failed:** `romforge task list` shows the error and the log file.
- **Rate limited while syncing:** normal on a first sync. It retries by itself.
- **The PC restarted during a build:** queue the build again. It continues from the existing output.

Signing keys, build flags, disk setup, every command and more fixes are in the [full reference](docs/REFERENCE.md).

## License

[MIT](LICENSE)
