# The Windows installer

`build.py` lays out one folder with everything BrainSwat needs and packs it with NSIS. It runs on Linux or WSL; nothing is built on Windows.

| Part | From |
| --- | --- |
| `BrainSwat.exe` | `desktop/`: a window, a tray icon and a few questions (Rust, Tauri 2). It decides nothing; it asks `python -m ma_core.desktop` |
| `python\` | python-build-standalone 3.12 with the packages of `requirements.txt` and the wheel of this checkout, already compiled to bytecode |
| `BrainSwat.png` | the icon on its notifications |
| `git\` | MinGit plus `git-http-backend.exe` from the full package of the same version. Used only when the user has no Git, one older than 2.25, or one without that program |
| `files.txt` | the list of everything above; an update and the uninstaller remove exactly that |

## Build

Needs Python 3.12, `uv`, `npm` and `makensis` (NSIS 3) on PATH, and for the window program Rust with the target `x86_64-pc-windows-gnullvm` and [llvm-mingw](https://github.com/mstorsjo/llvm-mingw) (on Ubuntu 20.04 its release `20250402`; newer ones need a newer system).

```bash
python packaging/windows/build.py            # dist/BrainSwat-<version>-setup.exe
python packaging/windows/build.py --stage-only   # only the folder dist/windows-<version>
```

Downloads are kept in `~/.cache/brainswat-windows-build` and compared with the checksums in `build.py`. The build stops when a path of the building machine is found in any file.

`requirements.txt` holds the versions the tests ran with. To renew it, run the full test suite with the new versions first, then:

```bash
uv pip freeze | grep == > /tmp/tested.txt
uv pip compile pyproject.toml -c /tmp/tested.txt --python-platform x86_64-pc-windows-msvc --python-version 3.12 \
  --generate-hashes --only-binary :all: --no-header --no-annotate --upgrade -o packaging/windows/requirements.txt
```

The program's own update looks for `BrainSwat-<version>-setup.exe` and `SHA256SUMS` in the newest GitHub Release, so both belong there under the tag `v<version>`.

## Try it beside a real installation

```bat
set BSWAT_APP_NAME=trial
set BSWAT_APP_DATA=C:\some\empty\folder\data
set BSWAT_APP_NO_SIGN_IN=1
BrainSwat-<version>-setup.exe /TRIAL /S /D=C:\some\empty\folder\program
```

`/TRIAL` writes no shortcut and no registry entry, so Explorer's menu does not get "Open with BrainSwat" either: `BrainSwat.exe --open "C:\some folder"` is what that entry runs. The variables give the program its own name, port and data, keep it from starting at sign-in, and make it a program of its own: starting it again wakes the trial, not the real one. When it runs, the program writes one registry key, a trial too: the name and icon on its notifications, `HKCU\Software\Classes\AppUserModelId\dev.brainswat.app` (with `.trial` behind it here). Uninstalling removes it. `/D=` has to come last and takes no quotes.
