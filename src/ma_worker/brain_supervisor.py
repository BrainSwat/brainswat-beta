"""Drive Claude Code background sessions through bounded diagnostic commands."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ma_core.messages import english, msg
from ma_worker.adapters.base import CLI_QUOTA_EXHAUSTED, quota_reset_at
from ma_worker.brain_provision import BRAIN_ID_PATTERN, prepare_managed_claude_config
from ma_worker.win_job import NO_WINDOW


COMMAND_TIMEOUT_SEC = 30
SESSION_DISCOVERY_TIMEOUT_SEC = 15
SESSION_DISCOVERY_INTERVAL_SEC = 1
SESSION_START_TOLERANCE_SEC = 5
RESTART_WINDOW_SEC = 3600
MAX_RESTARTS = 3
_WAIT_PROMPT = (
    "When work is done, call await_events with timeout_sec=3600. If Claude Code moves the wait to the background, "
    "end this turn and let the tool result arrive before starting another wait."
)
WAKE_PROMPT = "Work as the Brain Duties in CLAUDE.local.md say. Call get_project_snapshot first. " + _WAIT_PROMPT
# B65: an operator wake resumes a session whose last turn ended without waiting for events again.
RESUME_WAKE_PROMPT = (
    "You stopped calling await_events and work is waiting for you. Call get_project_snapshot and handle what is "
    "pending. " + _WAIT_PROMPT
)
CLAUDE_BRAIN_PERMISSIONS = (
    "--strict-mcp-config", "--permission-mode", "dontAsk",
    "--allowedTools", "mcp__ma-broker", "Read", "Grep", "Glob", "WebSearch", "Bash(git fetch:*)",
    "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
    "--disallowedTools", "Edit", "Write", "NotebookEdit",
)
SESSION_ID = r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}"
# B65 step 2: how much of the session transcript's end is read to find the last assistant message.
TRANSCRIPT_TAIL_BYTES = 256 * 1024
QUOTA_DETAIL_CHARS = 200
# Claude Code's own limit messages ("You've hit your 5-hour limit · resets 3pm", "5-hour limit reached ∙ resets
# 3:30pm", "Claude AI usage limit reached|1765000000"); the generic provider patterns live in adapters/base.py.
_CLAUDE_LIMIT = re.compile(r"\b(?:hit your (?:[\w-]+ )?limit|limit reached)\b", re.IGNORECASE)
_CLAUDE_RESETS = re.compile(
    r"\bresets\s+(?:at\s+)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ampm>[ap]\.?m\.?)?(?![\w:])", re.IGNORECASE,
)
# A limit that lifts on another day: "resets Dec 20, 6pm (Asia/Shanghai)", "resets Dec 20 at 6:30pm".
_CLAUDE_RESETS_ON = re.compile(
    r"\bresets\s+(?:on\s+)?(?P<month>[A-Z][a-z]{2,8})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<year>\d{4}))?,?\s+"
    r"(?:at\s+)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ampm>[ap]\.?m\.?)?(?![\w:])", re.IGNORECASE,
)
_ZONE = re.compile(r"\((?P<zone>[A-Za-z_]+/[A-Za-z_/+-]+|UTC)\)")
_CLAUDE_RESET_EPOCH = re.compile(r"limit reached\|(?P<epoch>\d{9,11})\b", re.IGNORECASE)


class ClaudeCommandError(Exception):
    pass


def _session_transcript(session_id: str) -> Path | None:
    """Claude Code keeps each session's transcript at `<config dir>/projects/<encoded cwd>/<session id>.jsonl`."""
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser() / "projects"
    try:
        found = [path for path in root.glob(f"*/{session_id}.jsonl") if path.is_file()]
        return max(found, key=lambda path: path.stat().st_mtime) if found else None
    except OSError:
        return None


def _last_assistant_text(transcript: Path) -> tuple[str, bool] | None:
    """The text of the transcript's last assistant message, and whether Claude Code synthesized it (an API error)."""
    try:
        with transcript.open("rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - TRANSCRIPT_TAIL_BYTES))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(
                part["text"] for part in content
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            )
        else:
            text = ""
        return text, bool(entry.get("isApiErrorMessage")) or message.get("model") == "<synthetic>"
    return None


def _claude_reset_at(text: str, now: datetime | None) -> str | None:
    """The reset time of Claude's wording, restated in the form the shared parser reads."""
    now = now or datetime.now().astimezone()
    if zone := _ZONE.search(text):
        try:
            now = now.astimezone(ZoneInfo(zone["zone"]))
        except (ZoneInfoNotFoundError, ValueError):
            pass  # no time zone data on this machine: the CLI prints its local zone, so read it as local time
    dated = _CLAUDE_RESETS_ON.search(text)
    match = dated or _CLAUDE_RESETS.search(text)
    if match is None:
        return quota_reset_at(text, now)
    clock = f"{int(match['h'])}:{match['m'] or '00'} {(match['ampm'] or '').replace('.', '').upper()}".strip()
    if not dated:
        return quota_reset_at(f"try again at {clock}", now)
    year = int(match["year"] or now.year)
    at = quota_reset_at(f"try again at {match['month']} {match['day']}, {year} {clock}", now)
    if at and not match["year"] and datetime.fromisoformat(at.replace("Z", "+00:00")) < now - timedelta(days=1):
        at = quota_reset_at(f"try again at {match['month']} {match['day']}, {year + 1} {clock}", now)  # over New Year
    return at


def quota_from_text(text: str, synthetic: bool = False, now: datetime | None = None) -> dict[str, Any] | None:
    """{"detail", "resets_at"} when a Brain's last message is a provider usage-limit message, else None.

    The reset time comes from the shared provider parser (`quota_reset_at`); Claude's "resets 3pm" wording is
    restated in the form that parser reads. A long normal answer that merely mentions limits is not a quota stop.
    """
    if not text or not (synthetic or len(text) <= 400):
        return None
    if not (CLI_QUOTA_EXHAUSTED.search(text) or _CLAUDE_LIMIT.search(text)):
        return None
    if match := _CLAUDE_RESET_EPOCH.search(text):
        resets_at = datetime.fromtimestamp(int(match["epoch"]), timezone.utc).isoformat().replace("+00:00", "Z")
    else:
        resets_at = _claude_reset_at(text, now)
    return {"detail": " ".join(text.split())[:QUOTA_DETAIL_CHARS], "resets_at": resets_at}


def session_quota(session_id: str, now: datetime | None = None) -> tuple[bool, dict[str, Any] | None]:
    """(transcript found, quota of its last assistant message). Read on the Worker, where the transcript lives."""
    transcript = _session_transcript(session_id)
    last = _last_assistant_text(transcript) if transcript is not None else None
    if last is None:
        return transcript is not None, None
    return True, quota_from_text(*last, now=now)


async def _claude(executable: str, workdir: Path | None, *args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        executable, *args, cwd=workdir, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=COMMAND_TIMEOUT_SEC)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise ClaudeCommandError(f"Claude command timed out after {COMMAND_TIMEOUT_SEC}s") from exc
    output = stdout.decode("utf-8", errors="replace").strip()
    error = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode or "Workspace not trusted" in output or "Workspace not trusted" in error:
        detail = "\n".join(part for part in (error, output) if part)
        if "Workspace not trusted" in detail:
            raise ClaudeCommandError("Workspace not trusted")
        raise ClaudeCommandError(f"Claude exited with code {proc.returncode}: {detail}"[:500])
    return output


async def _agents(executable: str, workdir: Path | None) -> list[dict[str, Any]]:
    agents = json.loads(await _claude(executable, workdir, "agents", "--json"))
    if not isinstance(agents, list) or any(not isinstance(agent, dict) for agent in agents):
        raise ClaudeCommandError("Invalid claude agents --json output")
    return agents


def _identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(SESSION_ID, value) else None


def _same_cwd(agent: dict[str, Any], cwd: Path) -> bool:
    reported = agent.get("cwd")
    if not isinstance(reported, str):
        return False
    path = Path(reported)
    try:
        return path.is_absolute() and path.resolve() == cwd
    except (OSError, RuntimeError, ValueError):
        return False


async def _discover_session(
    executable: str, cwd: Path, name: str, launch_time: float,
) -> tuple[str, str]:
    earliest_start_ms = (launch_time - SESSION_START_TOLERANCE_SEC) * 1000
    try:
        async with asyncio.timeout(SESSION_DISCOVERY_TIMEOUT_SEC):
            while True:
                for agent in await _agents(executable, cwd):
                    started_at = agent.get("startedAt")
                    if (
                        agent.get("name") == name
                        and agent.get("kind") == "background"
                        and "status" in agent
                        and isinstance(started_at, (int, float))
                        and started_at >= earliest_start_ms
                        and _same_cwd(agent, cwd)
                    ):
                        session_id = _identifier(agent.get("sessionId"))
                        short_id = _identifier(agent.get("id")) or _identifier(agent.get("shortId"))
                        if session_id and short_id:
                            return session_id, short_id
                await asyncio.sleep(SESSION_DISCOVERY_INTERVAL_SEC)
    except TimeoutError as exc:
        raise ClaudeCommandError(
            f"Could not identify the launched Claude background session after waiting {SESSION_DISCOVERY_TIMEOUT_SEC:g}s"
        ) from exc


async def supervise_brain(
    payload: dict[str, Any], *, local_root: Path, broker_url: str,
) -> dict[str, Any]:
    action, brain_id = payload["action"], payload["brain_id"]
    session_id = _identifier(payload.get("session_id"))
    short_id = _identifier(payload.get("short_id"))
    now = time.time()
    attempts = [stamp for stamp in payload.get("restart_attempts", []) if stamp > now - RESTART_WINDOW_SEC]

    def result(state: str, detail: str | dict[str, Any]) -> dict[str, Any]:
        outcome = {
            "driver_state": state, "driver_detail": english(detail), "session_id": session_id,
            "short_id": short_id, "restart_attempts": attempts,
        }
        if isinstance(detail, dict):
            outcome["driver_detail_i18n"] = detail  # F39: Studio renders it in its language
        if action != "stop" and session_id:
            # B65 step 2: tell the Broker whether the Brain's last turn ended on a provider usage limit.
            found, quota = session_quota(session_id)
            if found:
                outcome["quota"] = quota
        return outcome

    workdir = Path(payload.get("workdir") or "").expanduser()
    try:
        if not BRAIN_ID_PATTERN.fullmatch(brain_id) or action not in ("start", "stop", "reconcile", "wake"):
            raise ClaudeCommandError("Invalid Brain session diagnostic")
        if action == "wake" and not session_id:
            raise ClaudeCommandError("No recorded Claude session to resume")
        if action != "stop" and (not workdir.is_absolute() or not workdir.is_dir()):
            raise ClaudeCommandError(f"Brain working directory is not an existing absolute directory: {workdir}")
        cwd = workdir.resolve() if workdir.is_absolute() and workdir.is_dir() else None
        executable = shutil.which("claude")
        if not executable:
            raise ClaudeCommandError("Binary 'claude' not found in PATH")

        name = f"ma-brain-{brain_id}"
        legacy_stop = action == "stop" and "migrate_to_turns" not in payload
        if legacy_stop and short_id:
            await _claude(executable, cwd, "stop", short_id)
            return result("STOPPED", msg("brain.session_stopped"))

        agents = await _agents(executable, cwd)
        background = []
        for agent in agents:
            if agent.get("kind", agent.get("type")) != "background":
                continue
            if session_id:
                matches = agent.get("sessionId") == session_id
            else:
                # A first start opens a fresh session. Reconciliation can recover a lost start result.
                matches = agent.get("name") == name and (
                    legacy_stop
                    or (action in ("stop", "reconcile") and cwd is not None and _same_cwd(agent, cwd))
                )
            if matches:
                background.append(agent)
        live = next((agent for agent in background if "status" in agent), None)
        existing = live or (next(iter(background), {}) if session_id or action == "reconcile" else {})
        session_id = _identifier(existing.get("sessionId")) or session_id
        short_id = _identifier(existing.get("shortId", existing.get("id"))) or short_id

        if action == "stop":
            if live is not None:
                if not short_id:
                    raise ClaudeCommandError("Running Claude background session has no short ID")
                await _claude(executable, cwd, "stop", short_id)
            return result("STOPPED", msg("brain.session_stopped"))

        if session_id and any(
            agent.get("sessionId") == session_id and agent.get("kind", agent.get("type")) == "interactive"
            for agent in agents
        ):
            attach = f"claude attach {short_id}" if short_id else "claude attach"
            return result("INTERACTIVE_CONFLICT", msg("brain.session_conflict", attach=attach))
        restarting = bool(session_id) or action == "reconcile"
        if action == "wake":
            # Check the cap before stopping anything, so a refused wake leaves the session as it was.
            if len(attempts) >= MAX_RESTARTS:
                return result("FAILED", msg("brain.restart_cap", limit=MAX_RESTARTS))
            if live is not None:
                if not short_id:
                    raise ClaudeCommandError("Running Claude background session has no short ID")
                await _claude(executable, cwd, "stop", short_id)
        elif live is not None and session_id and short_id:
            return result("RUNNING", msg("brain.session_running"))
        elif live is not None:
            raise ClaudeCommandError("Running Claude background session is missing its identifiers")

        if restarting and len(attempts) >= MAX_RESTARTS:
            return result("FAILED", msg("brain.restart_cap", limit=MAX_RESTARTS))
        assert cwd is not None
        config = prepare_managed_claude_config(
            cwd, local_root=local_root, brain_id=brain_id, broker_url=payload.get("broker_url") or broker_url,
        )
        args = ["--bg"]
        if session_id:
            args += ["--resume", session_id]
        args += [
            "--name", name, "--mcp-config", str(config), *CLAUDE_BRAIN_PERMISSIONS, "--",
            RESUME_WAKE_PROMPT if action == "wake" else WAKE_PROMPT,
        ]
        launch_time = time.time()
        if restarting:
            attempts.append(launch_time)
        await _claude(executable, cwd, *args)
        session_id, short_id = await _discover_session(executable, cwd, name, launch_time)
        return result("RUNNING", msg("brain.session_running"))
    except (ClaudeCommandError, OSError, ValueError) as exc:
        if str(exc) == "Workspace not trusted" and action != "stop":
            return result("NEEDS_TRUST", msg("brain.needs_trust", workdir=str(workdir)))
        return result("FAILED", str(exc))
