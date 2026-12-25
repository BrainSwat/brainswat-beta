"""B46: pairing never seeds an Agent ID that another node already uses."""

from __future__ import annotations

import pytest

from ma_broker.scheduler import BrokerScheduler
from ma_broker.storage import BrokerStorage
from ma_core.config import BrokerConfig, utc_now_iso

CODEX_TOOL = {
    "name": "Codex CLI", "executor_type": "codex", "available": True, "binary": "codex",
    "recommended_agent_id": "local-codex-1", "adapter_mode": "cli_exec",
}


@pytest.fixture
def sched(tmp_path):
    storage = BrokerStorage(BrokerConfig(data_dir=tmp_path / "broker").db_path)
    try:
        yield BrokerScheduler(storage, BrokerConfig(data_dir=tmp_path / "broker"))
    finally:
        storage.close()


def pair(sched, node_id, tools=(CODEX_TOOL,)):
    token = sched.create_pairing_token()["pairing_token"]
    paired = sched.pair_worker_node(pairing_token=token, node_id=node_id, discovered_tools=list(tools))
    return sorted(entry["agent_id"] for entry in paired["executors"])


def configured(sched, node_id):
    return sorted(
        row["agent_id"] for row in sched.storage.query_all(
            "SELECT agent_id FROM node_executor_configs WHERE node_id = ?", (node_id,),
        )
    )


def test_second_node_gets_node_suffixed_names(sched):
    assert pair(sched, "desk") == ["local-codex-1", "local-mock-1"]
    assert pair(sched, "laptop") == ["local-codex-1-laptop", "local-mock-1-laptop"]
    assert configured(sched, "laptop") == ["local-codex-1-laptop", "local-mock-1-laptop"]
    assert configured(sched, "desk") == ["local-codex-1", "local-mock-1"]


def test_names_only_registered_by_another_node_count_as_taken(sched):
    # The embedded Worker of `ma serve` registers its mock without any Broker-side config.
    sched.register_worker({
        "schema_version": "1.0", "node_id": "broker-host", "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": "local-mock-1", "executor_type": "mock", "adapter_mode": "mock",
            "health": "READY", "health_detail": "", "capabilities": [], "max_concurrency": 2, "current_load": 0,
        }],
    })
    assert pair(sched, "second") == ["local-codex-1", "local-mock-1-second"]


def test_suffix_respects_the_length_limit_and_avoids_collisions(sched):
    long_node = "n" * 30
    pair(sched, "desk")
    sched.upsert_node_executor("other", {"agent_id": f"local-codex-1-{long_node}"[:32], "executor_type": "codex"})
    names = pair(sched, long_node)
    assert all(len(name) <= 32 for name in names)
    assert len(set(names)) == len(names)
    taken = set(configured(sched, "desk")) | set(configured(sched, "other"))
    assert not taken & set(names)


def test_repairing_a_node_keeps_its_own_names(sched):
    pair(sched, "desk")
    assert pair(sched, "desk") == ["local-codex-1", "local-mock-1"]


def register(sched, node_id, *executors):
    sched.register_worker({
        "schema_version": "1.0", "node_id": node_id, "host_os": "linux", "reported_at": utc_now_iso(),
        "executors": [{
            "agent_id": agent_id, "executor_type": executor_type,
            "adapter_mode": "mock" if executor_type == "mock" else "cli_exec",
            "health": "READY", "health_detail": "", "capabilities": [], "max_concurrency": 2, "current_load": 0,
        } for agent_id, executor_type in executors],
    })


def test_first_managed_executor_keeps_what_the_node_already_runs(sched):
    """U29: enabling the first CLI on the built-in node no longer unloads its mock."""
    register(sched, "broker-host", ("local-mock-1", "mock"), ("legacy", "custom"))
    sched.upsert_node_executor("broker-host", {"agent_id": "my-claude", "executor_type": "claude_code"})
    assert configured(sched, "broker-host") == ["local-mock-1", "my-claude"]
    with sched.storage.transaction() as conn:
        allowed = sched._claimable_executors_in_tx(conn, "broker-host", ["local-mock-1", "my-claude"], 0.0)
    assert allowed == ["local-mock-1", "my-claude"]


def test_adoption_happens_once(sched):
    register(sched, "broker-host", ("local-mock-1", "mock"))
    sched.upsert_node_executor("broker-host", {"agent_id": "my-claude", "executor_type": "claude_code"})
    sched.delete_node_executor("broker-host", "local-mock-1")
    sched.upsert_node_executor("broker-host", {"agent_id": "my-codex", "executor_type": "codex"})
    assert configured(sched, "broker-host") == ["my-claude", "my-codex"]


def test_a_discovered_acp_agent_is_listed_but_off(sched):
    # F43: an ACP agent has no sandbox and uses whatever model provider it is set up with, so the operator enables it.
    opencode = {
        "name": "OpenCode (ACP)", "executor_type": "acp", "available": True, "binary": "opencode",
        "recommended_agent_id": "local-opencode-1", "adapter_mode": "cli_exec", "command": ["opencode", "acp"],
    }
    dsh = {**opencode, "name": "DeepSeek Harness (ACP)", "binary": "dsh", "recommended_agent_id": "local-dsh-1",
           "command": ["dsh", "--profile", "acp"]}
    token = sched.create_pairing_token()["pairing_token"]
    paired = sched.pair_worker_node(pairing_token=token, node_id="desk", discovered_tools=[CODEX_TOOL, opencode, dsh])
    off = {"local-codex-1": True, "local-dsh-1": False, "local-opencode-1": False}
    assert {entry["agent_id"]: entry["enabled"] for entry in paired["executors"] if entry["agent_id"] in off} == off
    # The Worker reads the stored switch, not the pairing answer (B160).
    runtime = sched.get_worker_runtime_config("desk")["executors"]
    assert {entry["agent_id"]: entry["enabled"] for entry in runtime if entry["agent_id"] in off} == off


def test_the_windows_side_of_a_wsl_server_becomes_its_own_node(sched):
    """B142: both sides report one host name; pairing must not take over the built-in Worker's node."""
    register(sched, "my-pc", ("local-mock-1", "mock"))

    def node(host_os):
        token = sched.create_pairing_token()["pairing_token"]
        return sched.pair_worker_node(pairing_token=token, node_id="my-pc", host_os=host_os)["node_id"]

    assert node("windows") == "my-pc-windows"
    assert node("windows") == "my-pc-windows"  # pairing the same machine again does not add a third node
    assert node("linux") == "my-pc-linux"  # the built-in Worker has no credentials of its own, so it is never replaced
    assert configured(sched, "my-pc") == []


@pytest.mark.parametrize("command, given, program", [
    ("aider --yes {prompt_file}", None, "aider"),
    ('"C:\\Program Files\\Tool\\tool.exe" run', None, "C:\\Program Files\\Tool\\tool.exe"),
    ("sh -c 'aider --yes'", "aider", "aider"),
])
def test_a_custom_agent_without_a_program_name_is_looked_for_by_its_command(sched, command, given, program):
    """The Worker reports an agent offline when it does not find this program."""
    pair(sched, "broker-host", tools=())
    entry = {"agent_id": "helper", "executor_type": "custom", "command_template": command, **({"binary": given} if given else {})}
    assert sched.upsert_node_executor("broker-host", entry)["executor"]["binary"] == program
