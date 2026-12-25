"""B183: the child processes behind `exec_on_env`, and how a command's processes on the Env end with its call.

Ending the local `ssh` leaves what it started running on the Env. So a command on an SSH, Docker or WSL Env runs under
a small `sh` script (`_SCRIPT`) that puts it into its own session and process group and watches the connection's
standard input, which this process holds open for as long as the call runs. End of input means the call is over (it
timed out, the task was cancelled, `ma-env` was killed): the script sends TERM to that group, and KILL to what is left
of it a few seconds later. When the command ends by itself while the connection is there, the watcher goes at once, so
what the command left in the background on purpose is never touched.

The Env's shell is only asked to run `sh`; the script arrives on standard input. No login shell (fish, csh, cmd.exe)
ever parses the command as part of the wrapper, and a script cut off half-way is a syntax error, not half a command.

The script announces itself with a random mark before it starts the command. The command is run a second time, directly,
only when the mark proves that it was not started; a lost connection or a timeout is never followed by another try.
"""

from __future__ import annotations

import re
import secrets
import shlex
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass

from ma_worker.win_job import NO_WINDOW

TERM_GRACE_SEC = 5
KILL_WAIT_SEC = 2
# After closing the connection's input: the Env's own TERM, grace and KILL, and the way back.
REPORT_WAIT_SEC = TERM_GRACE_SEC + KILL_WAIT_SEC + 3
# The longest a call that ran out of time lasts beyond its timeout. Whoever waits for its result adds this.
OVERRUN_SEC = REPORT_WAIT_SEC + 5

# A command relayed through the Broker to the computer that connects to the Env (`ma_broker/scheduling/env_calls.py`).
RELAY_MAX_COMMAND_SEC = 180
RELAY_PICKUP_SEC = 30  # a Worker takes it within this, or it is withdrawn and never run
RELAY_START_SEC = 10  # a Worker that has it later than this after asking for work does not start it
RELAY_REPORT_SEC = 10  # the result's way back
ENV_CHECK_SEC = 20  # a check of an Env takes up to 18 s when its login is slow


def relay_command_sec(timeout_sec: object) -> int:
    return max(3, min(int(timeout_sec or 30), RELAY_MAX_COMMAND_SEC))  # type: ignore[call-overload]


def relay_run_sec(command_sec: int) -> int:
    """How long after a Worker took it a relayed command is certainly over and its result had time to arrive."""
    return RELAY_START_SEC + command_sec + OVERRUN_SEC + RELAY_REPORT_SEC


def relay_call_sec(command_sec: int) -> int:
    """How long `ma-env` waits for the Broker's answer: longer than the Broker takes at most."""
    return RELAY_PICKUP_SEC + relay_run_sec(command_sec) + 10


# Exit codes that, without the mark, say "there is no `sh` here" (9009 is cmd.exe's). 255 is ssh's own failure.
_NO_SH_CODES = (*range(1, 255), 9009)

UNGUARDED = (
    "This Env cannot end a command's processes when a call times out or the task is cancelled (it has no `sh` or no "
    "`setsid`, or it is a Windows host): what such a call started may keep running there, so check for leftovers."
)

# File descriptors: 3 = the connection's input, 4 and 6 = the real stdout and stderr, 5 = the pipe to the second half.
# The command runs in the foreground of the first half: a background job of a shell without job control would ignore
# SIGINT. The second half learns its process group from the pipe (anything but a plain number above 1 is never
# signalled), starts the watcher and later stands it down.
#
# A lost connection closes input, output and errors one after the other, so it can end the command (SIGPIPE) before the
# watcher sees the end of input. Hence `exited` is written to both outputs first: only when both still take it did the
# command end by itself, and the watcher goes. Otherwise the watcher stays and ends the rest of the group. The last word
# (`ended`, `stopped` or `alive`) comes when the watcher is gone, so nothing is signalled after it.
_SCRIPT = r"""{
exec 3<&0 </dev/null
ma_mark=@MARK@
ma_say() { printf '%s %s\n' "$ma_mark" "$1"; }
case $(uname -s 2>/dev/null) in
'' | MINGW* | MSYS* | CYGWIN* | Windows*) ma_say refused; exit 0 ;;
esac
@INTERPRETER@
setsid sh -c 'exit 7' >/dev/null 2>&1
if [ $? -ne 7 ]; then
  ma_say plain; ma_say plain >&2
  unset SHLVL
  exec "$@" 3<&-
fi
ma_say guarded; ma_say guarded >&2
exec 4>&1 6>&2 2>/dev/null
{
  setsid sh -c 'echo "pid $$" >&5; unset SHLVL; exec "$@" 2>&6 5>&- 6>&-' sh "$@" 5>&1 >&4 3<&- 4>&-
  echo "code $?"
} | {
  read -r ma_key ma_group
  if [ "$ma_key" = code ]; then
    ma_say "ended $ma_group" >&4
    exit "$ma_group"
  fi
  case $ma_group in
  '' | *[!0-9]* | 0* | 1)
    ma_say plain >&4
    read -r ma_key ma_code
    exit "${ma_code:-1}"
    ;;
  esac
  (
    exec <&3 3<&- 4>&- 6>&- >/dev/null
    while read -r ma_line; do :; done
    trap '' TERM
    export LC_ALL=C
    ma_alive() {
      ma_error=$(kill -0 "-$ma_group" 2>&1) && return 0
      case $ma_error in *'o such process'*) return 1 ;; esac
      return 0
    }
    ma_gone_within() {
      ma_ticks=0
      while ma_alive; do
        [ "$ma_ticks" -ge "$1" ] && return 1
        if sleep 0.2; then ma_ticks=$((ma_ticks + 1)); else sleep 1; ma_ticks=$((ma_ticks + 5)); fi
      done
      return 0
    }
    kill -TERM "-$ma_group"
    ma_gone_within @TERM_TICKS@ && exit 0
    kill -KILL "-$ma_group"
    ma_gone_within @KILL_TICKS@ && exit 0
    exit 1
  ) &
  ma_watcher=$!
  exec 3<&-
  read -r ma_key ma_code
  trap '' PIPE
  if ma_say "exited $ma_code" >&4 && ma_say "exited $ma_code" >&6; then
    kill -TERM "$ma_watcher"
  fi
  wait "$ma_watcher"
  case $? in
  0) ma_say stopped >&4 ;;
  1) ma_say alive >&4 ;;
  *) ma_say "ended $ma_code" >&4 ;;
  esac
  exit "$ma_code"
}
exit $?
}
"""

# What sshd does itself: the account's shell with `-c`, under its short name. Without SHLVL (unset right before, since
# some `sh` count it up) bash reads ~/.bashrc as it does for sshd. Shells that would show the extra argument to the
# command do not get it.
_LOGIN_SHELL = """[ -x "$SHELL" ] || { ma_say refused; exit 0; }
set -- "$SHELL" -c @COMMAND@
case ${SHELL##*/} in
sh | bash | dash | ash | ksh* | mksh | zsh) set -- "$@" "${SHELL##*/}" ;;
esac"""


@dataclass
class Outcome:
    returncode: int | None  # None: it ran out of time or was stopped, whatever the killed process returned
    stdout: str
    stderr: str
    duration_ms: int
    error: str = ""  # why there is no result of the command to report
    note: str = ""
    processes_ended: bool | None = None  # on the Env, after a call that was cut short; None: nothing to say


class ShuttingDownError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("ma-env is shutting down; the command was not run")


class _Child:
    """One child process: its input is held open, its output collected on threads, and it can be stopped early."""

    def __init__(self, argv: Sequence[str] | str, *, shell: bool = False, script: bytes | None = None) -> None:
        self.started = time.perf_counter()
        self.stopped = False
        self.finished = False  # it ended by itself, in time
        self.ended = threading.Event()  # the process is gone and its output was read to the end
        self._wake = threading.Event()
        # Never this process's own standard input: that is the MCP connection to the CLI.
        self.proc = subprocess.Popen(
            argv, shell=shell, stdin=subprocess.DEVNULL if script is None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, creationflags=NO_WINDOW,
        )
        self.out, self.err = bytearray(), bytearray()
        self._readers = [
            threading.Thread(target=self._read, args=pair, daemon=True)
            for pair in ((self.proc.stdout, self.out), (self.proc.stderr, self.err))
        ]
        for reader in self._readers:
            reader.start()
        threading.Thread(target=self._watch, args=(script,), daemon=True).start()

    @staticmethod
    def _read(stream, buffer: bytearray) -> None:
        while chunk := stream.read(65536):
            buffer.extend(chunk)

    def _watch(self, script: bytes | None) -> None:
        if script is not None:
            rest = memoryview(script)
            try:
                while rest:
                    rest = rest[self.proc.stdin.write(rest):]
            except (OSError, ValueError):
                pass  # it ended, or was ended, without reading the script
        for reader in self._readers:
            reader.join()
        self.proc.wait()
        self.ended.set()
        self._wake.set()

    def stop(self) -> None:
        self.stopped = True
        self._wake.set()

    def wait(self, deadline: float) -> bool:
        """True when it ended by itself; False at the deadline (`time.monotonic()`) or when it was stopped."""
        self._wake.wait(max(0.0, deadline - time.monotonic()))
        self.finished = self.ended.is_set()
        return self.finished

    def hang_up(self, mark: str) -> None:
        """Close the connection's input and wait for the Env to say what became of the command's processes."""
        self.proc.stdin.close()
        last_word = re.compile(re.escape(mark.encode()) + b" (?:ended|stopped|alive)")
        limit = time.monotonic() + REPORT_WAIT_SEC
        while not self.ended.wait(0.1) and time.monotonic() < limit:
            if last_word.search(self.out):
                self.ended.wait(1)
                return

    def close(self) -> None:
        """End the process if it still runs, and release the pipes. Bounded, whoever else holds them."""
        if not self.ended.is_set():
            self.proc.kill()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            self.ended.wait(0.5)
        # A program left in the background can keep an output pipe open: that reader is left to end with it.
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr) if self.ended.is_set() else (self.proc.stdin,):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def outcome(self, stdout: str, stderr: str, **fields) -> Outcome:
        return Outcome(
            self.proc.returncode if self.finished else None, stdout, stderr,
            int((time.perf_counter() - self.started) * 1000), **fields,
        )


_lock = threading.Lock()
_running: set[_Child] = set()
_closing = False


def _start(argv: Sequence[str] | str, **kwargs) -> _Child:
    with _lock:
        if _closing:
            raise ShuttingDownError
        child = _Child(argv, **kwargs)
        _running.add(child)
        return child


def _finish(child: _Child) -> None:
    child.close()
    with _lock:
        _running.discard(child)


def stop_all() -> None:
    """End every command in progress as if its time were up, and start no more. For a process about to exit."""
    global _closing
    with _lock:
        _closing = True
        for child in _running:
            child.stop()


def any_running() -> bool:
    return bool(_running)


def _text(data: bytes | bytearray) -> str:
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _cut_short(child: _Child, timeout: int) -> str:
    return "Command stopped: ma-env is shutting down." if child.stopped else f"Command timed out after {timeout}s"


def run_direct(argv: Sequence[str] | str, *, timeout: int, shell: bool = False, deadline: float | None = None) -> Outcome:
    """Run the command as it is; when its time is up, only the local process ends."""
    child = _start(argv, shell=shell)
    try:
        ended = child.wait(time.monotonic() + timeout if deadline is None else deadline)
        error = "" if ended else _cut_short(child, timeout)
    finally:
        _finish(child)
    return child.outcome(_text(child.out), _text(child.err), error=error)


def _script(command: str, interpreter: Sequence[str] | None, mark: str) -> bytes:
    if "\0" in command:
        raise ValueError("embedded null byte")
    half = len(mark) // 2
    fill = {
        "@MARK@": f"'{mark[:half]}''{mark[half:]}'",  # never whole in the text, so echoing the script is no proof
        "@TERM_TICKS@": str(TERM_GRACE_SEC * 5),
        "@KILL_TICKS@": str(KILL_WAIT_SEC * 5),
        "@INTERPRETER@": _LOGIN_SHELL if interpreter is None else f"set -- {shlex.join(interpreter)} @COMMAND@",
        "@COMMAND@": shlex.quote(command),  # last: the command may contain any text
    }
    text = _SCRIPT
    for name, value in fill.items():
        text = text.replace(name, value)
    return text.encode("utf-8", errors="surrogateescape")


def _take_marks(data: bytes | bytearray, mark: str) -> tuple[str, list[str]]:
    """The output without the script's own lines, and what those lines said."""
    pattern = re.compile(re.escape(mark) + r" ([^\n]*)\n?")
    text = _text(data)
    first = pattern.search(text)
    if first is None:
        return text, []
    before, rest = text[: first.start()], pattern.sub("", text[first.end():])
    # The login shell started twice, for `sh` and for the command: what its startup files print is shown once, as
    # without the script. Messages of the ssh client itself stay.
    lines = [line for line in before.splitlines(keepends=True) if not line.startswith("sh: ")]
    for index in range(len(lines)):
        if rest.startswith("".join(lines[index:])):
            lines = lines[:index]
            break
    return "".join(lines) + rest, pattern.findall(text)


def run_on_env(
    connect: Sequence[str], direct: Sequence[str], command: str, *, timeout: int, interpreter: Sequence[str] | None = None,
) -> Outcome:
    """Run `command` on an Env so that its processes end there when the call is cut short.

    `connect` + `sh` starts a shell on the Env; `direct` runs the command there without the script. `interpreter` is
    the argv the command is handed to (None: the login shell, as sshd does).
    """
    deadline = time.monotonic() + timeout
    mark = secrets.token_hex(16)
    child = _start([*connect, "sh"], script=_script(command, interpreter, mark))
    try:
        ended = child.wait(deadline)
        said = _take_marks(child.out, mark)[1]
        if not ended and said and said[-1].startswith(("guarded", "exited")):  # the watcher may still be there
            child.hang_up(mark)
    finally:
        _finish(child)
    stdout, said = _take_marks(child.out, mark)
    stderr, _ = _take_marks(child.err, mark)
    code = child.proc.returncode
    last = said[-1] if said else ""

    if ended and (last == "refused" or (not said and code in _NO_SH_CODES)):
        # Proven not started: `sh` is missing, or it is one that must not run the command.
        outcome = run_direct(direct, timeout=timeout, deadline=deadline)
        outcome.note = UNGUARDED
        if outcome.error:
            outcome.processes_ended = False
        return outcome

    if not ended:
        error = _cut_short(child, timeout)
        if last == "stopped":
            return child.outcome(
                stdout, stderr, error=error, processes_ended=True,
                note="The processes the command started on the Env were ended (confirmed by the Env).",
            )
        if last.startswith("ended"):
            return child.outcome(
                stdout, stderr, error=error,
                note=f"The command itself had ended (exit code {last.split()[-1]}); a program it left in the background "
                "still held its output, and was left running.",
            )
        note = {
            "plain": UNGUARDED,
            "alive": "Some processes the command started on the Env could not be ended and are still there (for example "
                     "ones that run as another user): check the Env.",
            "": "The Env had not reported that the command started. If it did start, its processes end once the Env "
                "notices that the connection is gone; this was not confirmed.",
        }.get(last, "The Env did not confirm that the command's processes ended. They end once it notices that the "
                    "connection is gone; check for leftovers.")
        return child.outcome(stdout, stderr, error=error, note=note, processes_ended=False)

    if last == "plain":
        return child.outcome(stdout, stderr, note=UNGUARDED)
    if last.startswith(("guarded", "exited", "stopped", "alive")):
        confirmed = last == "stopped"
        return child.outcome(
            stdout, stderr, processes_ended=confirmed,
            note="The connection ended before the command did. The Env ends the command's processes when it notices"
            + (" (confirmed)." if confirmed else "; this was not confirmed, so check for leftovers."),
        )
    if not said and code == 0:
        return child.outcome(
            stdout, stderr,
            error="The Env did not confirm that the command ran (a forced command, or an SSH setting that closes the "
            "standard input). It was not tried again.",
        )
    return child.outcome(stdout, stderr)
