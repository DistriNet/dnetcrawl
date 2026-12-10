import asyncio
import collections
import contextlib
import contextvars
import fcntl
import logging
import os
import re
import signal
import threading
from collections.abc import Callable, Mapping
from typing import IO

import psutil

from dnetcrawl.resource import Resource
from dnetcrawl.utils.promise import Promise

log = logging.getLogger(__name__)
# Each output line; a separate logger, so it can be turned off.
output_log = logging.getLogger(f"{__name__}.output")

# How many of the last output lines an unexpected exit logs.
OUTPUT_TAIL_LINES = 20
# How long the process group gets to exit after SIGTERM.
STOP_GRACE = 5.0
# How long it gets after SIGKILL, which it can't ignore.
KILL_GRACE = 5.0


class ProcessError(Exception):
    pass


class Process(Resource):
    """A command in its own process group, with its output logged.

    Stopping and killing reach the whole group, so also every process the
    command starts. With `ready_line`, starting only finishes once an output
    line matches it. `fds` maps extra fd numbers of the command to ours, which
    stay the caller's to close.
    """

    __pid: int | None = None
    # Like `Popen.returncode`: negative for a signal. Set once reaped.
    __returncode: int | None = None
    # Set once the whole group is gone; its id may then belong to another group.
    __group_gone = False
    __ready_match: re.Match[str] | None = None

    def __init__(
        self,
        argv: list[str],
        label: str,
        ready_line: re.Pattern[str] | None = None,
        fds: Mapping[int, int] | None = None,
    ) -> None:
        if fds and min(fds) < 3:
            raise ValueError("fds 0, 1 and 2 are already given")
        self.__argv = argv
        self.__label = label
        self.__ready_line = ready_line
        self.__fds = dict(fds or {})

    @property
    def pid(self) -> int | None:
        return self.__pid

    @property
    def returncode(self) -> int | None:
        """How the command exited, like `Popen.returncode`; `None` while it
        runs or before it starts. Reaps it."""
        if self.__pid is not None and self.__returncode is None:
            pid, status = os.waitpid(self.__pid, os.WNOHANG)
            if pid:
                self.__returncode = os.waitstatus_to_exitcode(status)
        return self.__returncode

    @property
    def is_running(self) -> bool:
        return self.__pid is not None and self.returncode is None

    @property
    def ready_match(self) -> re.Match[str]:
        """The output line that matched `ready_line`."""
        if self.__ready_match is None:
            raise RuntimeError(f"'{self.__label}' is not ready")
        return self.__ready_match

    async def _start(self) -> None:
        output, child_output = os.pipe()
        try:
            fds = {1: child_output, 2: child_output} | self.__fds
            self.__pid = _spawn(self.__argv, fds)
        except BaseException:
            os.close(output)
            raise
        finally:
            os.close(child_output)
        log.debug(
            "Running process",
            extra={
                "process_label": self.__label,
                "pid": self.__pid,
                "argv": self.__argv,
            },
        )
        ready = Promise[re.Match[str] | None]()
        # The output lines get the log context of the start.
        context = contextvars.copy_context()
        threading.Thread(
            target=context.run,
            args=(
                self.__log_output,
                # A line that isn't UTF-8 must not stop the logging, or the
                # process blocks once the pipe is full.
                open(output, encoding="utf-8", errors="replace"),  # noqa: ASYNC230, SIM115 (wraps a pipe; closed by `__log_output`)
                ready.resolve_threadsafe,
            ),
            daemon=True,
        ).start()
        if self.__ready_line is not None:
            match = await ready
            if match is None:
                raise ProcessError(
                    f"'{self.__label}' exited before it was ready"
                )
            self.__ready_match = match

    async def _stop(self) -> None:
        if self.__pid is None:
            return  # Never started.
        for sig, grace in (
            (signal.SIGTERM, STOP_GRACE),
            (signal.SIGKILL, KILL_GRACE),
        ):
            _signal_group(self.__pid, sig)
            try:
                async with asyncio.timeout(grace):
                    await self.__wait_group_exited(self.__pid)
                self.__group_gone = True
                return
            except TimeoutError:
                log.warning(
                    "Process still running after signal",
                    extra={"process_label": self.__label, "signal": sig.name},
                )
        raise ProcessError(f"'{self.__label}' survived SIGKILL")

    def _kill(self) -> None:
        pid = self.__pid
        if pid is not None and not self.__group_gone:
            _signal_group(pid, signal.SIGKILL)

    async def __wait_group_exited(self, pgid: int) -> None:
        """Returns once the whole group has exited."""
        # The command is reaped here; its children are reaped by init.
        while self.is_running or await asyncio.to_thread(  # noqa: ASYNC110 (no event for another process group)
            _group_alive, pgid
        ):
            await asyncio.sleep(0.05)

    def __log_output(
        self, output: IO[str], notify: Callable[[re.Match[str] | None], None]
    ) -> None:
        """Logs `output` and notifies the first match of `ready_line`, or
        `None`."""
        pattern = self.__ready_line  # Until it matched.
        fields = {"process_label": self.__label, "pid": self.__pid}
        tail = collections.deque[str](maxlen=OUTPUT_TAIL_LINES)
        # Ends when every process in the group has exited and closed it.
        with output:
            for line in output:
                text = line.rstrip()
                tail.append(text)
                output_log.debug(text, extra=fields)
                if pattern and (match := pattern.search(line)):
                    notify(match)
                    pattern = None
        if pattern:
            notify(None)
        # Neither stopped nor killed. Its last lines tell why, also when the
        # output logger is off.
        if not {"stopping", "killed"} & self.lifecycle.keys():
            log.warning(
                "Process exited unexpectedly",
                extra={**fields, "output_tail": list(tail)},
            )


def _spawn(argv: list[str], fds: Mapping[int, int]) -> int:
    """Starts `argv` in its own process group, with `fds` (its fd: our fd)."""
    # Copies above every fd number the command gets, so placing one never
    # overwrites the source of another (`os.pipe()` itself may return 3).
    lowest = max(fds) + 1
    copies = {
        fd: fcntl.fcntl(source, fcntl.F_DUPFD_CLOEXEC, lowest)
        for fd, source in fds.items()
    }
    # Of our other fds, only those made inheritable on purpose get through:
    # Python opens every fd non-inheritable.
    file_actions = [
        (os.POSIX_SPAWN_DUP2, copy, fd) for fd, copy in copies.items()
    ]
    try:
        # Safe with threads.
        return os.posix_spawnp(
            argv[0],
            argv,
            os.environ,
            file_actions=file_actions,
            # Not `setsid`: some Python builds lack it.
            setpgroup=0,
            # Python ignores these; the command gets the defaults, like `Popen`.
            setsigdef=(signal.SIGPIPE, signal.SIGXFSZ),
        )
    finally:
        for copy in copies.values():
            os.close(copy)


def describe_exit(returncode: int) -> str:
    if returncode >= 0:
        return f"exited with code {returncode}"
    try:
        return f"was killed by {signal.Signals(-returncode).name}"
    except ValueError:  # Real-time signals have no name.
        return f"was killed by signal {-returncode}"


def _signal_group(pgid: int, sig: signal.Signals) -> None:
    # Already gone, or (macOS) only zombies left.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


def _group_alive(pgid: int) -> bool:
    """Whether a process in group `pgid` still runs.

    Zombies don't count: they are already dead, and may never be reaped when
    this process is PID 1.
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # macOS, when only zombies are left.
    for process in psutil.process_iter(["status"]):
        with contextlib.suppress(OSError):  # Exited meanwhile.
            if (
                os.getpgid(process.pid) == pgid
                and process.info["status"] != psutil.STATUS_ZOMBIE
            ):
                return True
    return False
