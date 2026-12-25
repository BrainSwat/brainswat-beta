"""What a beta user relies on: installing, running in the background, upgrading safely and reporting a problem."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ma_core import diagnostics, serve, service, upgrade_backup, windows_service
from ma_core.config import BrokerConfig
from ma_core.security import redact_url_tokens
from ma_worker.worker_log import console_log

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "Zq3vK8operatorSecretValue77"


def _database(data_dir: Path, marker: str = "") -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "broker.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS marker (value TEXT)")
        conn.execute("INSERT INTO marker VALUES (?)", (marker,))
        conn.commit()
    return path


def _markers(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT value FROM marker")]


# ---- logs and diagnostics


def test_login_token_reaches_neither_the_access_log_nor_the_log_file(tmp_path, capsys):
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:1", "GET", f"/?token={TOKEN}&x=1", "1.1", 303), None)
    assert serve._RedactAccessLog().filter(record)
    assert TOKEN not in record.getMessage() and "&x=1" in record.getMessage()

    log = tmp_path / "logs" / "serve.log"
    with console_log(log, tag="ma-serve", name="Server", clean=redact_url_tokens):
        print(f"Open the Studio: http://127.0.0.1:8443/?token={TOKEN}")
    assert TOKEN in capsys.readouterr().out  # the person at the terminal still gets a link that works
    assert "Open the Studio" in log.read_text() and TOKEN not in log.read_text()


def test_stopping_the_server_does_not_wait_for_a_waiting_brain(tmp_path, monkeypatch):
    started = {}
    monkeypatch.setattr(serve.uvicorn, "run", lambda app, **options: started.update(options))
    assert serve.main(["--data-dir", str(tmp_path), "--no-local-worker"]) == 0
    # await_events holds its request for up to an hour, and the service is killed 20 seconds after it is asked to stop.
    assert 0 < started["timeout_graceful_shutdown"] < 20


def test_diagnostics_masks_secrets_and_leaves_task_content_out(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    cfg = BrokerConfig(data_dir=tmp_path / "data")
    app = serve.create_unified_app(cfg, auto_seed_project=False)
    storage = app.state.scheduler.storage
    report = {"summary": "private summary", "verification_results": [
        {"name": "private check", "cmd": "private command", "exit_code": 1, "duration_ms": 5, "required": True,
         "passed": False, "output_tail": "private output"}]}
    node = {"host_os": "linux", "tailscale_ip": "100.64.0.1", "executors": [
        {"agent_id": "private-agent", "executor_type": "codex", "health": "READY", "account": {"email": "a@b.example"},
         "health_detail": "signed in as a@b.example"}]}
    with storage.transaction() as conn:
        conn.execute("PRAGMA defer_foreign_keys=ON")
        conn.execute("PRAGMA foreign_keys=OFF")
    with closing(sqlite3.connect(cfg.db_path)) as conn:  # a second connection: foreign keys are off there
        conn.execute("INSERT INTO worker_nodes (node_id, registration_json, last_seen_at, status) VALUES (?,?,?,?)",
                     ("private-node", json.dumps(node), "2026-01-01", "ONLINE"))
        conn.execute(
            "INSERT INTO attempts (attempt_id, task_id, project_id, run_id, attempt_no, agent_id, lease_id, status, "
            "report_json, started_at) VALUES ('a','t-1','private-project','r',1,'private-agent','l',"
            "'FAILED_VERIFICATION',?,'2026-01-01')", (json.dumps(report),))
        conn.commit()
    (cfg.data_dir / "secrets").mkdir(exist_ok=True)
    (cfg.data_dir / "secrets" / "dashboard_token").write_text(TOKEN)
    (cfg.data_dir / "secrets" / "git-credentials.json").write_text(json.dumps({"host": {"token": "odd.looking.git.value"}}))
    (cfg.data_dir / "logs").mkdir(exist_ok=True)
    (cfg.data_dir / "logs" / "serve.log").write_text(
        f"GET /?token=SomeOlderToken123\nplain {TOKEN}\nodd.looking.git.value\n{tmp_path}/project\nkept line\n")

    with TestClient(app, client=("127.0.0.1", 1)) as client:
        response = client.get("/api/live/diagnostics")
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        files = {name: archive.read(name).decode() for name in archive.namelist()}
    everything = "\n".join(files.values())
    for leaked in (TOKEN, "SomeOlderToken123", "odd.looking.git.value", "private", "a@b.example", "100.64.0.1", str(tmp_path)):
        assert leaked not in everything, leaked
    assert "kept line" in files["serve.log"] and "~/project" in files["serve.log"]
    assert json.loads(files["system.json"])["nodes"][0]["executors"][0]["executor_type"] == "codex"
    [failure] = json.loads(files["failures.json"])
    assert failure["task_id"] == "t-1" and failure["checks"][0]["exit_code"] == 1


# ---- backup before an upgrade


def test_backup_runs_once_per_build_and_keeps_the_last_three(tmp_path):
    _database(tmp_path, "one")
    (tmp_path / "studio_state.json").write_text("{}")
    first = upgrade_backup.backup_before_upgrade(tmp_path, "b1")
    assert _markers(first / "broker.db") == ["one"] and (first / "studio_state.json").exists()
    assert upgrade_backup.backup_before_upgrade(tmp_path, "b1") is None
    for number in range(2, 6):
        assert upgrade_backup.backup_before_upgrade(tmp_path, f"b{number}")
    kept = [path.name for path in (tmp_path / "backups").glob("*-from-*")]
    assert len(kept) == 3 and not any(name.endswith("unknown") for name in kept)


def test_failed_backup_is_tried_again_at_the_next_start(tmp_path, monkeypatch):
    _database(tmp_path, "one")
    (tmp_path / "studio_state.json").write_text("{}")
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copy2", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            upgrade_backup.backup_before_upgrade(tmp_path, "b1")
    assert list((tmp_path / "backups").iterdir()) == []
    assert upgrade_backup.backup_before_upgrade(tmp_path, "b1")


# ---- background service


@pytest.fixture
def systemd(tmp_path, monkeypatch):
    """systemctl is recorded, never run: the developer's own service must not be touched."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    monkeypatch.setattr(service, "ON_WINDOWS", False)
    calls: list[tuple[str, ...]] = []

    def fake(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 3 if args[0] == "is-active" else 0, "", "")

    monkeypatch.setattr(service, "_systemctl", fake)
    monkeypatch.setattr(service, "_unsupported_reason", lambda: None)
    monkeypatch.setattr(service, "_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_wait_until_up", lambda url, name: True)
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    return calls


def test_service_install_writes_the_unit_and_uninstall_removes_only_its_own(tmp_path, systemd, monkeypatch, capsys):
    monkeypatch.setenv("PATH", '/opt/my agents/bin:/odd%h"dir')
    monkeypatch.chdir(tmp_path)
    assert serve.main(["service", "install", "--port", "8555", "--data-dir", "my $data"]) == 0
    unit = service.unit_path("bswat")
    text = unit.read_text()
    assert 'Environment="PATH=/opt/my agents/bin:/odd%%h\\"dir"' in text  # the agent CLIs stay reachable
    data_dir = str(tmp_path / "my $data").replace("\\", "\\\\").replace("$", "$$")
    assert f'"--data-dir" "{data_dir}"' in text  # absolute, and systemd does not expand it
    assert '"--port" "8555"' in text
    assert ("enable", "bswat") in systemd and ("restart", "bswat") in systemd
    assert "http://localhost:8555" in capsys.readouterr().out
    assert service.main(["uninstall"]) == 0 and not unit.exists()

    unit.write_text("[Service]\nExecStart=/someone/else\n")
    systemd.clear()
    assert service.main(["install", "--port", "8555"]) == 1 and service.main(["uninstall"]) == 1
    assert "someone/else" in unit.read_text() and systemd == []


def test_login_finds_the_installed_service_and_prints_its_link(tmp_path, systemd, monkeypatch, capsys):
    monkeypatch.setenv("MA_DASHBOARD_TOKEN", "from-this-terminal")  # the service does not see it
    data = tmp_path / "my $data 100%"
    install = ["service", "install", "--port", "8555", "--data-dir", str(data)]
    assert serve.main(install) == 0
    assert serve.main(["login"]) == 1 and "--data-dir" in capsys.readouterr().err  # it has never started
    (data / "secrets").mkdir(parents=True)
    (data / "broker.db").touch()
    (data / "secrets" / "dashboard_token").write_text("tok-1\n", encoding="utf-8")
    assert serve.main(["login"]) == 0
    local = capsys.readouterr().out
    assert "no sign-in" in local and "tok-1" not in local

    assert serve.main([*install, "--network-mode", "tailscale", "--host", "100.64.0.9"]) == 0
    assert "bswat login" in capsys.readouterr().out
    assert serve.main(["login"]) == 0
    assert "http://100.64.0.9:8555/?token=tok-1" in capsys.readouterr().out


def test_service_start_check_uses_the_address_the_server_listens_on(monkeypatch):
    """B145: with `--host <address>` nothing listens on 127.0.0.1, and a working service was reported as failed."""
    asked = []

    def refuse(url, timeout):
        asked.append(url)
        raise OSError

    monkeypatch.setattr(service.urllib.request, "build_opener", lambda *handlers: SimpleNamespace(open=refuse))
    monkeypatch.setattr(service, "_systemctl", lambda *args: SimpleNamespace(returncode=0))
    assert service._wait_until_up("http://100.64.0.9:8443", "x") is False
    assert asked == ["http://100.64.0.9:8443/api/health"]


def test_service_install_refuses_a_port_another_server_holds(systemd, monkeypatch, capsys):
    monkeypatch.setattr(service, "_port_in_use", lambda url: True)
    assert service.main(["install", "--port", "8555"]) == 1
    assert "8555 is already in use" in capsys.readouterr().err and not service.unit_path("bswat").exists()


@pytest.fixture
def windows(tmp_path, monkeypatch):
    """The Windows service with a recorded supervisor: no registry entry is written and no process is started."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData"))
    monkeypatch.setattr(service, "ON_WINDOWS", True)
    monkeypatch.setattr(service, "_port_in_use", lambda url: False)
    monkeypatch.setattr(service, "_wait_until_up", lambda url, name, failed: True)
    state = SimpleNamespace(running=False, calls=[])

    def call(action, running=None):
        def run(name):
            state.calls.append(action)
            if running is not None:
                state.running = running
            return True
        return run

    for action, running in (("start", True), ("stop", False), ("enable_at_sign_in", None), ("disable_at_sign_in", None)):
        monkeypatch.setattr(windows_service, action, call(action, running))
    monkeypatch.setattr(windows_service, "is_running", lambda name: state.running)
    monkeypatch.setattr(windows_service, "starts_at_sign_in", lambda name: True)
    return state


def test_windows_service_keeps_the_options_for_sign_in_and_login(tmp_path, windows, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:1")
    install = ["service", "install", "--port", "8555", "--data-dir", "数据 dir"]
    assert serve.main(install) == 0 and windows.calls == ["enable_at_sign_in", "start"]
    # `localhost` can lead to a server inside WSL on the same machine.
    assert "http://127.0.0.1:8555" in capsys.readouterr().out
    stored = windows_service.read_definition("bswat")
    assert stored["serve_args"][-1] == str(tmp_path / "数据 dir")  # absolute: sign-in starts it elsewhere
    assert stored["env"]["HTTPS_PROXY"] == "http://proxy.example:1" and "PATH" not in stored["env"]
    assert serve.main(["service", "status"]) == 0 and "8555" in capsys.readouterr().out

    (tmp_path / "数据 dir").mkdir()
    (tmp_path / "数据 dir" / "broker.db").touch()
    assert serve.main(["login"]) == 0 and "http://127.0.0.1:8555/" in capsys.readouterr().out

    windows.calls.clear()
    assert serve.main(install) == 0 and windows.calls == ["stop", "enable_at_sign_in", "start"]  # new options apply
    windows.calls.clear()
    assert serve.main(["service", "stop"]) == 0 and serve.main(["service", "status"]) == 3
    assert serve.main(["service", "uninstall"]) == 0 and windows.calls == ["stop", "stop", "disable_at_sign_in"]
    assert windows_service.read_definition("bswat") is None
    assert serve.main(["service", "restart"]) == 1 and "service install" in capsys.readouterr().err


def test_windows_service_leaves_a_file_it_did_not_write(windows, capsys):
    path = windows_service.definition_path("bswat")
    path.parent.mkdir(parents=True)
    path.write_text('{"serve_args": []}', encoding="utf-8")
    assert serve.main(["service", "install"]) == 1 and serve.main(["service", "uninstall"]) == 1
    assert path.read_text(encoding="utf-8") == '{"serve_args": []}' and windows.calls == []


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects and the registry")
def test_windows_supervisor_restarts_a_failed_server_and_stops_it_when_asked(tmp_path, monkeypatch):
    """The real supervisor with a stand-in for the server. Nothing is written to the registry."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData"))
    package = tmp_path / "stand_in" / "ma_core"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "serve.py").write_text(
        "import pathlib, signal, sys, time\n"
        "runs = pathlib.Path(sys.argv[1]); first = not runs.exists(); runs.open('a').write('run ')\n"
        "if first: sys.exit('broken start')\n"
        "def end(*_):\n    runs.open('a').write('asked'); sys.exit(0)\n"
        "signal.signal(signal.SIGBREAK, end)\n"
        "while True: time.sleep(0.05)\n", encoding="utf-8")
    name, runs = f"test-{os.getpid()}", tmp_path / "runs"
    windows_service.write_definition(name, [str(runs)], {"PYTHONPATH": str(package.parent)}, tmp_path / "logs")
    script = f"import ma_core.windows_service as w; w.RESTART_DELAY_SEC = 0.1; w.main([{name!r}])"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    supervisor = subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")), "-c", script], env=env)
    try:
        deadline = time.monotonic() + 60
        while not (runs.exists() and runs.read_text() == "run run ") and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(1)  # the stand-in installs its signal handler
        assert windows_service.is_running(name) and windows_service.stop(name)
        assert runs.read_text() == "run run asked"  # asked to end, not killed
        assert "broken start" in (tmp_path / "logs" / "service.log").read_text(encoding="utf-8")
    finally:
        supervisor.kill()


# ---- install script


def test_install_scripts_install_the_version_in_pyproject():
    version = re.search(r'^version = "(.+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M).group(1)
    assert f'BSWAT_VERSION:-{version}}}' in (ROOT / "install.sh").read_text(encoding="utf-8")
    assert f"else {{ '{version}' }}" in (ROOT / "install.ps1").read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs a POSIX shell")
@pytest.mark.parametrize("good", [True, False])
def test_install_sh_installs_only_a_package_whose_checksum_matches(tmp_path, good):
    """curl and uv are stand-ins: the download is a local file, and what uv is asked to do is recorded."""
    import hashlib

    tools = tmp_path / "bin"
    tools.mkdir()
    digest = hashlib.sha256(b"wheel").hexdigest() if good else "0" * 64
    (tools / "curl").write_text(
        '#!/bin/sh\nfor last; do :; done\nwhile [ "$1" != "-o" ]; do shift; done\n'
        f'case "$last" in *SHA256SUMS) echo "{digest}  brainswat-9.9-py3-none-any.whl" > "$2";; *) printf wheel > "$2";; esac\n')
    (tools / "uv").write_text(
        f'#!/bin/sh\nif [ "$2" = dir ]; then echo "{tools}"; else echo "$@" >> "{tmp_path}/uv.log"; fi\n')
    (tools / "bswat").write_text("#!/bin/sh\necho bswat 9.9\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    done = subprocess.run(["bash", str(ROOT / "install.sh")], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "BSWAT_VERSION": "9.9"})
    log = tmp_path / "uv.log"
    if good:
        assert done.returncode == 0, done.stderr
        assert "--with pip" in log.read_text() and "brainswat-9.9-py3-none-any.whl[dev]" in log.read_text()
    else:
        assert done.returncode == 1 and "nothing was installed" in done.stderr and not log.exists()
