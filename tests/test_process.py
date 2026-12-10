"""`Process` and `TemporaryDirectory`: the resources a browser is made of."""

import asyncio
import logging
import os
import re
import signal
import sys

import psutil
import pytest

from dnetcrawl.browsers import process as process_module
from dnetcrawl.browsers.directory import TemporaryDirectory
from dnetcrawl.browsers.process import Process, ProcessError, describe_exit
from dnetcrawl.log.context import log_context
from dnetcrawl.log.formatting import record_fields

# Starts two more processes in its group that run until killed, then waits
# for them.
GROUP = "tail -f /dev/null & tail -f /dev/null & echo started; wait"
STARTED = re.compile("started")


async def members(process: Process) -> list[psutil.Process]:
    """The command and its two children."""
    assert process.pid
    parent = psutil.Process(process.pid)
    # Off the event loop: listing children scans every process.
    children = await asyncio.to_thread(parent.children)
    assert len(children) == 2
    return [parent, *children]


def has_exited(process: psutil.Process) -> bool:
    try:
        return process.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


async def wait_exited(group: list[psutil.Process]) -> None:
    """Returns once all of `group` exited. Unlike `psutil.wait_procs`, it
    doesn't reap them, which is up to `Process`."""
    while not all(map(has_exited, group)):  # noqa: ASYNC110 (no event for other processes)
        await asyncio.sleep(0)


async def test_command_leads_its_own_group() -> None:
    async with Process(["tail", "-f", "/dev/null"], "tail") as process:
        assert process.pid is not None
        assert os.getpgid(process.pid) == process.pid
        assert os.getpgid(process.pid) != os.getpgid(0)


async def test_stop_ends_the_whole_group() -> None:
    async with Process(
        ["sh", "-c", GROUP], "group", ready_line=STARTED
    ) as process:
        group = await members(process)

    await wait_exited(group)
    assert not process.is_running


async def test_stop_kills_a_group_that_ignores_sigterm(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # It ignores SIGTERM, so it doesn't need to wait for it.
    monkeypatch.setattr(process_module, "STOP_GRACE", 0)
    command = ["sh", "-c", f"trap '' TERM; {GROUP}"]

    async with Process(command, "stubborn", ready_line=STARTED) as process:
        group = await members(process)

    await wait_exited(group)
    [record] = [
        r
        for r in caplog.records
        if r.getMessage() == "Process still running after signal"
    ]
    assert record_fields(record) == {
        "process_label": "stubborn",
        "signal": "SIGTERM",
    }


async def test_kill_ends_the_whole_group() -> None:
    async with Process(
        ["sh", "-c", GROUP], "group", ready_line=STARTED
    ) as process:
        group = await members(process)

        process.kill()

        await wait_exited(group)


async def wait_returncode(process: Process) -> int:
    while (code := process.returncode) is None:  # noqa: ASYNC110 (no event for another process)
        await asyncio.sleep(0)
    return code


@pytest.mark.parametrize(
    ("script", "code"),
    [("exit 3", 3), ("kill -KILL $$", -signal.SIGKILL)],
)
async def test_returncode_says_how_the_command_exited(
    script: str, code: int
) -> None:
    async with Process(["sh", "-c", script], "quitter") as process:
        assert await wait_returncode(process) == code


async def test_returncode_is_none_while_running() -> None:
    async with Process(["tail", "-f", "/dev/null"], "tail") as process:
        assert process.returncode is None
        assert process.is_running

    assert process.returncode == -signal.SIGTERM  # By stopping.
    assert not process.is_running


@pytest.mark.parametrize(
    ("code", "description"),
    [
        (3, "exited with code 3"),
        (-signal.SIGKILL, "was killed by SIGKILL"),
        (-40, "was killed by signal 40"),  # No name.
    ],
)
def test_describe_exit(code: int, description: str) -> None:
    assert describe_exit(code) == description


async def test_output_is_logged_with_label(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")

    hello = re.compile("hello")
    async with Process(
        ["sh", "-c", "echo hello"], "greeter", ready_line=hello
    ) as process:
        [record] = output_records(caplog)

    assert record.getMessage() == "hello"
    assert record_fields(record) == {
        "process_label": "greeter",
        "pid": process.pid,
    }


async def test_output_lines_carry_the_log_context(
    context_caplog: pytest.LogCaptureFixture,
) -> None:
    hello = re.compile("hello")
    with log_context(command_id="abc"):
        async with Process(
            ["sh", "-c", "echo hello"], "greeter", ready_line=hello
        ):
            pass

    [record] = output_records(context_caplog)
    assert vars(record)["command_id"] == "abc"


async def test_unexpected_exit_logs_the_last_output_lines(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(process_module, "OUTPUT_TAIL_LINES", 2)
    # Also with the output logger off.
    caplog.set_level("INFO")
    command = ["sh", "-c", "echo a; echo b; echo c; exit 3"]

    async with Process(command, "crasher"):
        while not (records := exit_records(caplog)):  # noqa: ASYNC110 (logged from the output thread)
            await asyncio.sleep(0.01)

    [record] = records
    assert record.levelname == "WARNING"
    assert record_fields(record)["output_tail"] == ["b", "c"]
    assert output_records(caplog) == []


def output_records(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.name == process_module.output_log.name
    ]


def exit_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.getMessage() == "Process exited unexpectedly"
    ]


async def test_missing_command_fails_to_start() -> None:
    with pytest.raises(FileNotFoundError):
        async with Process(["dnetcrawl-no-such-command"], "missing"):
            pytest.fail("body never runs")


async def test_start_waits_until_output_matches_ready() -> None:
    command = [
        "sh",
        "-c",
        "echo starting; echo 'port 42'; tail -f /dev/null",
    ]
    ready = re.compile(r"port (\d+)")

    async with Process(command, "server", ready_line=ready) as process:
        assert process.ready_match[1] == "42"


async def test_output_that_is_not_utf8_is_logged_too() -> None:
    command = ["sh", "-c", r"printf 'bad \377 byte\n'; echo ready"]

    # Hangs if logging stops.
    async with Process(command, "bad", ready_line=re.compile("ready")):
        pass


async def test_kill_after_stop_signals_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[int] = []
    killpg = os.killpg

    def record(pgid: int, sig: int) -> None:
        signals.append(sig)
        killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", record)
    async with Process(["tail", "-f", "/dev/null"], "tail") as process:
        pass
    signals.clear()

    # Its group id may already belong to another group.
    process.kill()

    assert signals == []


async def talk(
    fds: dict[int, int], code: str, to_command: int, from_command: int
) -> str:
    """Sends a line to Python `code` and returns its answer."""
    # Python, not `sh`: dash only takes fd numbers below 10.
    command = [sys.executable, "-c", f"import os; {code}"]
    try:
        async with Process(command, "talker", fds=fds):
            # Our own fds stay open.
            for fd in fds.values():
                os.fstat(fd)
            # Only the command has them now: once it exits, reading ends.
            for fd in fds.values():
                os.close(fd)
            os.write(to_command, b"hello\n")
            answer = await asyncio.to_thread(os.read, from_command, 100)
    finally:
        os.close(to_command)
        os.close(from_command)
    return answer.decode()


async def test_fds_are_given_to_the_command() -> None:
    command_reads, to_command = os.pipe()
    from_command, command_writes = os.pipe()
    fds = {3: command_reads, 4: command_writes}

    code = 'os.write(4, b"got " + os.read(3, 100))'
    answer = await talk(fds, code, to_command, from_command)

    assert answer == "got hello\n"


async def test_fds_may_take_each_others_numbers() -> None:
    command_reads, to_command = os.pipe()
    from_command, command_writes = os.pipe()
    # Each one goes to the number of the other.
    fds = {command_writes: command_reads, command_reads: command_writes}

    code = (
        f'os.write({command_reads}, b"got " + os.read({command_writes}, 100))'
    )
    answer = await talk(fds, code, to_command, from_command)

    assert answer == "got hello\n"


@pytest.mark.parametrize("sig", [signal.SIGPIPE, signal.SIGXFSZ])
async def test_signals_python_ignores_are_not_ignored_by_the_command(
    sig: signal.Signals,
) -> None:
    # A signal ignored when the shell started would stay ignored, and it
    # would exit 0 instead.
    script = f"kill -{sig.name.removeprefix('SIG')} $$"

    async with Process(["sh", "-c", script], "signalled") as process:
        assert await wait_returncode(process) == -sig


def test_fds_0_to_2_are_taken() -> None:
    with pytest.raises(ValueError, match="already given"):
        Process(["true"], "taken", fds={1: 5})


async def test_exiting_before_ready_fails_to_start() -> None:
    ready = re.compile("never printed")

    with pytest.raises(
        ProcessError, match="'quitter' exited before it was ready"
    ):
        async with Process(
            ["sh", "-c", "echo bye"], "quitter", ready_line=ready
        ):
            pytest.fail("body never runs")


async def test_temporary_directory_is_removed_with_its_content() -> None:
    async with TemporaryDirectory(prefix="dnetcrawl-test-") as directory:
        os.makedirs(os.path.join(directory.path, "a", "b"))

    assert not os.path.exists(directory.path)
