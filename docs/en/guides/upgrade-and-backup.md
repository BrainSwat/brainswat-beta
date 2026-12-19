# Upgrades, backups and running in the background

English · [中文](../../zh/guides/upgrade-and-backup.md)

## Upgrade

1. Wait for running tasks to finish. Restarting the server interrupts them.
2. Run the install command again. It installs the latest version:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
   ```

3. Restart the server with `bswat service restart`. If you started it with `bswat serve`, press Ctrl-C and start it again.

The data directory stays as it is. The [CHANGELOG](../../../CHANGELOG.md) says what each version changed.

### Workers on other machines

Copy the package the server is running (the `.whl` from the [Releases](https://github.com/BrainSwat/brainswat-beta/releases) page) into `releases/` under the data directory. The node's card in Studio then shows "Upgrade to <version>"; click it while the Worker is idle. If the new version does not start, the Worker reinstalls the old one.

If the card says the Worker is too old, or the new version changed its dependencies, close the Worker on that machine and run the install command there.

## Backups

The first start of a new version copies the database and the canvas configuration to `backups/` under the data directory and keeps the last three copies.

**To go back to before an upgrade:** stop the server, move `broker.db-wal` and `broker.db-shm` out of the data directory, and replace `broker.db` and `studio_state.json` with the copies from the backup. Then install the old version and start it:

```bash
curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | BSWAT_VERSION=<old version> bash
```

**For a full backup:** stop the server and copy the whole data directory. The code repositories are in `repos/`, which the automatic backup leaves out. `secrets/` holds tokens, so keep the copy where only you can read it.

## Running in the background

| Command | What it does |
| --- | --- |
| `bswat service install` | Installs and starts the background service with any `bswat serve` option; run it again to change options |
| `bswat service status` | Shows whether it is running |
| `bswat service restart` | Restarts it |
| `bswat service uninstall` | Stops and removes it; the data directory stays |

- It is a systemd user service for Linux and WSL and needs no root. It does not replace another service of the same name; choose one with `--name`.
- **WSL:** after a Windows restart, open WSL once so that the service starts.
- Installing records the current PATH, which is how background agents find their CLIs. If a CLI you installed later is not found, run `bswat service install` again with the same options.
- The log is `logs/serve.log` in the data directory.
