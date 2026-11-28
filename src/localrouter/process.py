"""Bounded JSONL subprocess transport; never invoke a shell."""

import asyncio
import errno
import json
import os
import signal
from contextlib import suppress

from .errors import GatewayError


def start_error(exc):
    # E2BIG means one argument (Linux caps each at 128 KiB) or the whole command line was
    # too long: the request's fault, so the account is not cooled down and no other
    # account is tried, since it would fail the same way.
    if exc.errno == errno.E2BIG:
        return GatewayError(
            "request_too_large", "The request is too large to pass to the CLI", 413, cooldown=0
        )
    return GatewayError("cli_unavailable", "Could not start the configured CLI", 503)


async def stop_process(proc):
    # A descendant can outlive an exited parent; always signal the process group.
    for sig, wait in ((signal.SIGINT, 1.0), (signal.SIGTERM, 1.0), (signal.SIGKILL, 1.0)):
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
        try:
            await asyncio.wait_for(proc.wait(), wait)
            if sig != signal.SIGKILL:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            break
        except TimeoutError:
            pass
    await proc.wait()


async def json_lines(argv, *, env, cwd, stdin, timeout):
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=env,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=2_000_000,
        )
    except OSError as exc:
        raise start_error(exc) from exc

    async def drain_stderr():
        # Never retain or forward stderr: it can include prompts and credentials.
        while await proc.stderr.read(8192):
            pass

    async def feed():
        try:
            proc.stdin.write(stdin.encode())
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()

    stderr_task = asyncio.create_task(drain_stderr())
    stdin_task = asyncio.create_task(feed())
    try:
        async with asyncio.timeout(timeout):
            while line := await proc.stdout.readline():
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError("Expected an object")
                except (ValueError, UnicodeDecodeError) as exc:
                    raise GatewayError("invalid_cli_output", "CLI emitted invalid JSONL") from exc
                yield event
            code = await proc.wait()
            if code:
                raise GatewayError("cli_failed", f"CLI exited unsuccessfully ({code})")
    except TimeoutError as exc:
        raise GatewayError("request_timeout", "CLI request timed out", 504) from exc
    except ValueError as exc:
        raise GatewayError("cli_output_too_large", "CLI event exceeded the size limit") from exc
    finally:
        await stop_process(proc)
        for task in (stdin_task, stderr_task):
            task.cancel()
        await asyncio.gather(stdin_task, stderr_task, return_exceptions=True)


async def capture(argv, *, env, cwd, timeout, limit=64_000):
    """Run a short status command and return (exit code, combined output), bounded."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=env,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        raise start_error(exc) from exc
    try:
        async with asyncio.timeout(timeout):
            chunks, size = [], 0
            while chunk := await proc.stdout.read(min(8192, limit + 1 - size)):
                size += len(chunk)
                if size > limit:
                    raise GatewayError("authentication_failed", "CLI output exceeded limit", 503)
                chunks.append(chunk)
            return await proc.wait(), b"".join(chunks).decode(errors="replace")
    except TimeoutError as exc:
        raise GatewayError("authentication_failed", "CLI status check timed out", 503) from exc
    finally:
        with suppress(ProcessLookupError):
            await stop_process(proc)
