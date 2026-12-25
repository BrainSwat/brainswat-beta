"""Cross-platform configuration dataclasses and loaders for Broker & Local Worker."""

from __future__ import annotations

import json
import os
import platform
import tempfile
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ma_core.secret_files import open_secret_file, protect_secret_acl


# F3: everything the code reads at runtime ships inside the packages; nothing refers to a source checkout.
PACKAGE_DIR = Path(__file__).resolve().parent
SCHEMAS_DIR = PACKAGE_DIR / "schemas"
PROJECT_TEMPLATE_FILE = PACKAGE_DIR / "project_template.json"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_local_root() -> Path:
    if platform.system().lower().startswith("win"):
        return Path("C:/ma")
    return Path.home() / ".ma"


VALID_NETWORK_MODES = ("local", "lan", "tailscale", "public_https")


@dataclass
class BrokerConfig:
    host: str = "127.0.0.1"
    port: int = 8443
    data_dir: Path = field(default_factory=lambda: Path.home() / ".ma" / "broker")
    worker_token_ref: str = "env:MA_WORKER_TOKEN"
    hmac_secret_ref: str = "env:MA_HMAC_SECRET"
    dashboard_token_ref: str = "env:MA_DASHBOARD_TOKEN"
    require_hmac: bool = True
    allow_loopback_dev: bool = True
    network_mode: str = "local"  # "local" | "lan" | "tailscale" | "public_https"
    public_url: str | None = None
    peer_tailscale_ip: str | None = None
    lease_reap_interval_sec: float = 15.0
    brain_mode: str = "mode_a_interactive"  # "mode_a_interactive" | "api_event_driver"

    @property
    def requires_tailscale_check(self) -> bool:
        if self.network_mode == "tailscale":
            return True
        if self.network_mode in ("lan", "public_https"):
            return False
        return not self.allow_loopback_dev

    @property
    def db_path(self) -> Path:
        return self.data_dir / "broker.db"

    @property
    def bare_repos_dir(self) -> Path:
        return self.data_dir / "repos"

    @property
    def remote_clones_dir(self) -> Path:
        return self.data_dir / "clones"

    @property
    def artifacts_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @classmethod
    def from_file(cls, path: Path) -> "BrokerConfig":
        raw = _load_config_dict(path)
        data = raw.get("broker", raw)
        return cls(
            host=str(data.get("host", "127.0.0.1")),
            port=int(data.get("port", 8443)),
            data_dir=Path(data["data_dir"]).resolve() if data.get("data_dir") else cls().data_dir,
            worker_token_ref=str(data.get("worker_token_ref", "env:MA_WORKER_TOKEN")),
            hmac_secret_ref=str(data.get("hmac_secret_ref", "env:MA_HMAC_SECRET")),
            dashboard_token_ref=str(data.get("dashboard_token_ref", "env:MA_DASHBOARD_TOKEN")),
            require_hmac=bool(data.get("require_hmac", True)),
            allow_loopback_dev=bool(data.get("allow_loopback_dev", True)),
            network_mode=str(data.get("network_mode", "local")),
            public_url=data.get("public_url"),
            peer_tailscale_ip=data.get("peer_tailscale_ip"),
            lease_reap_interval_sec=float(data.get("lease_reap_interval_sec", 15.0)),
            brain_mode=str(data.get("brain_mode", "mode_a_interactive")),
        )


@dataclass
class WorkerConfig:
    node_id: str = "win-local-01"
    broker_url: str = "http://127.0.0.1:8443"
    local_root: Path = field(default_factory=default_local_root)
    worker_token_ref: str = "env:MA_WORKER_TOKEN"
    hmac_secret_ref: str = "env:MA_HMAC_SECRET"
    network_mode: str = "local"  # "local" | "lan" | "tailscale" | "public_https"
    tailscale_ip: str | None = None
    peer_tailscale_ip: str | None = None
    allow_loopback_dev: bool = True
    heartbeat_interval_sec: float = 20.0
    poll_interval_sec: float = 3.0
    max_artifact_bytes: int = 5 * 1024 * 1024
    enabled_executors: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"agent_id": "local-mock-1", "executor_type": "mock", "max_concurrency": 2}
        ]
    )

    @property
    def requires_tailscale_check(self) -> bool:
        if self.network_mode == "tailscale":
            return True
        if self.network_mode in ("lan", "public_https"):
            return False
        return not self.allow_loopback_dev

    @property
    def credentials_path(self) -> Path:
        return self.local_root / "node_credentials.json"

    @property
    def repos_dir(self) -> Path:
        return self.local_root / "repos"

    @property
    def worktrees_dir(self) -> Path:
        return self.local_root / "wt"

    @property
    def artifacts_dir(self) -> Path:
        return self.local_root / "artifacts"

    @property
    def spool_dir(self) -> Path:
        return self.local_root / "spool"

    @classmethod
    def from_file(cls, path: Path) -> "WorkerConfig":
        raw = _load_config_dict(path)
        data = raw.get("worker", raw)
        return cls(
            node_id=str(data.get("node_id", os.environ.get("COMPUTERNAME", "win-local-01").lower())),
            broker_url=str(data.get("broker_url", "http://127.0.0.1:8443")).rstrip("/"),
            local_root=Path(data["local_root"]).resolve() if data.get("local_root") else default_local_root(),
            worker_token_ref=str(data.get("worker_token_ref", "env:MA_WORKER_TOKEN")),
            hmac_secret_ref=str(data.get("hmac_secret_ref", "env:MA_HMAC_SECRET")),
            tailscale_ip=data.get("tailscale_ip"),
            peer_tailscale_ip=data.get("peer_tailscale_ip"),
            network_mode=str(data.get("network_mode", "local")),
            allow_loopback_dev=bool(data.get("allow_loopback_dev", True)),
            heartbeat_interval_sec=float(data.get("heartbeat_interval_sec", 20.0)),
            poll_interval_sec=float(data.get("poll_interval_sec", 3.0)),
            max_artifact_bytes=int(data.get("max_artifact_bytes", 5 * 1024 * 1024)),
            enabled_executors=list(data.get("enabled_executors", cls().enabled_executors)),
        )


def protect_paired_credentials(cred_path: Path) -> None:
    if os.name != "nt":
        return
    # Older versions used a fixed temporary filename that could survive an interrupted write.
    for path in (cred_path, cred_path.with_suffix(".tmp")):
        if path.is_file():
            protect_secret_acl(path)


def load_paired_credentials(local_root: Path) -> dict[str, Any] | None:
    """Load persisted zero-config node credentials saved by `ma-worker --join`."""
    cred_path = local_root / "node_credentials.json"
    protect_paired_credentials(cred_path)
    if not cred_path.is_file():
        return None
    try:
        data = json.loads(cred_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("worker_token") and data.get("hmac_secret"):
            return data
    except (OSError, json.JSONDecodeError):
        return None
    return None


def save_paired_credentials(local_root: Path, data: dict[str, Any]) -> Path:
    """Atomically persist paired node credentials inside local_root."""
    local_root.mkdir(parents=True, exist_ok=True)
    cred_path = local_root / "node_credentials.json"
    encoded = json.dumps(data, ensure_ascii=False, indent=2)
    if os.name == "nt":
        protect_paired_credentials(cred_path)
        fd, name = tempfile.mkstemp(dir=local_root, prefix=f"{cred_path.stem}-", suffix=".tmp")
        tmp_path = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                protect_secret_acl(tmp_path, warning_path=cred_path)
                handle.write(encoded)
            tmp_path.replace(cred_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        return cred_path

    tmp_path = cred_path.with_suffix(".tmp")
    tmp_path.unlink(missing_ok=True)  # a file left by an older version may be readable by everyone
    with open_secret_file(tmp_path, flags=os.O_EXCL) as handle:
        handle.write(encoded)
    tmp_path.replace(cred_path)
    return cred_path


def _load_config_dict(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".toml":
        return tomllib.loads(text)
    return json.loads(text)


def self_url(cfg: "BrokerConfig") -> str:
    """B50: the URL this process reaches its own server at. Loopback unless bound to one specific address
    (e.g. a Tailscale IP), where nothing listens on 127.0.0.1."""
    host = (cfg.host or "127.0.0.1").strip("[]")
    if host in ("0.0.0.0", "::", "127.0.0.1", "localhost", "::1"):
        return f"http://127.0.0.1:{cfg.port}"
    return f"http://[{host}]:{cfg.port}" if ":" in host else f"http://{host}:{cfg.port}"
