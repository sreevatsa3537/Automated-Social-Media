"""Cooperative cancellation primitives and cancellable shell-free subprocess execution."""

from __future__ import annotations

import contextlib
import subprocess
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import IO

from media_platform.core.errors import PlatformError, SecurityViolationError, ValidationGateError


class ProductionCancelledError(PlatformError):
    """Non-retryable signal raised when operator cancellation or lease loss interrupts production."""

    retryable = False


class CancellationToken:
    """Thread-safe cooperative cancellation token shared between heartbeat loop and pipeline."""

    def __init__(self, event: threading.Event | None = None) -> None:
        self._event = event if event is not None else threading.Event()
        self._reason_lock = threading.Lock()
        self._reason: str = "Production cancelled."

    @property
    def reason(self) -> str:
        with self._reason_lock:
            return self._reason

    def cancel(self, reason: str = "Production cancelled.") -> None:
        with self._reason_lock:
            if not self._event.is_set():
                self._reason = reason
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self, stage: str) -> None:
        if self._event.is_set():
            msg = f"Production aborted at stage '{stage}': {self.reason}"
            raise ProductionCancelledError(msg, context={"stage": stage, "reason": self.reason})


def _drain_stream(stream: IO[str] | None, target: list[str]) -> None:
    if stream is None:
        return
    with contextlib.suppress(OSError, ValueError):
        target.append(stream.read())
    with contextlib.suppress(OSError):
        stream.close()


def _terminate_process_safely(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2.0)


def run_cancellable_subprocess(
    cmd: Sequence[str],
    *,
    timeout_sec: float,
    cwd: Path | None = None,
    input_text: str | None = None,
    cancellation_token: CancellationToken | None = None,
    stage: str = "subprocess",
    poll_interval_sec: float = 0.05,
) -> subprocess.CompletedProcess[str]:
    """Execute a shell-free subprocess while polling for cooperative cancellation and timeout.

    - Strictly enforces `shell=False` and rejects NUL bytes in arguments.
    - When `cancellation_token` is provided, uses `Popen` with threaded stdout/stderr draining
      so active child processes can be terminated promptly on Windows and Linux.
    - When `cancellation_token` is None, delegates to `subprocess.run(..., shell=False)`.
    """
    if not cmd:
        msg = "Subprocess command must be non-empty."
        raise ValidationGateError(msg)
    if timeout_sec <= 0.0:
        msg = f"timeout_sec must be > 0, got {timeout_sec}."
        raise ValueError(msg)

    cmd_list: list[str] = []
    for arg in cmd:
        if not isinstance(arg, str) or "\x00" in arg:
            msg = "Subprocess arguments must be strings without NUL bytes."
            raise SecurityViolationError(msg)
        cmd_list.append(arg)

    resolved_cwd = str(cwd.resolve()) if cwd is not None else None

    if cancellation_token is None:
        try:
            return subprocess.run(
                cmd_list,
                cwd=resolved_cwd,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                shell=False,
                check=False,
            )
        except FileNotFoundError as exc:
            msg = f"Required executable not found: '{cmd_list[0]}'."
            raise ValidationGateError(msg, context={"executable": cmd_list[0]}) from exc
        except subprocess.TimeoutExpired as exc:
            msg = f"Subprocess '{cmd_list[0]}' timed out after {timeout_sec}s at stage '{stage}'."
            raise ValidationGateError(
                msg,
                context={"executable": cmd_list[0], "stage": stage, "timeout_sec": timeout_sec},
            ) from exc

    cancellation_token.raise_if_cancelled(stage)

    try:
        proc = subprocess.Popen(
            cmd_list,
            cwd=resolved_cwd,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
        )
    except FileNotFoundError as exc:
        msg = f"Required executable not found: '{cmd_list[0]}'."
        raise ValidationGateError(msg, context={"executable": cmd_list[0]}) from exc

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    if input_text is not None and proc.stdin is not None:
        with contextlib.suppress(BrokenPipeError, OSError):
            proc.stdin.write(input_text)
        with contextlib.suppress(OSError):
            proc.stdin.close()

    deadline = time.monotonic() + timeout_sec
    try:
        while True:
            ret = proc.poll()
            if ret is not None:
                break
            if cancellation_token.is_cancelled():
                _terminate_process_safely(proc)
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
                cancellation_token.raise_if_cancelled(stage)
            if time.monotonic() >= deadline:
                _terminate_process_safely(proc)
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
                msg = (
                    f"Subprocess '{cmd_list[0]}' timed out after {timeout_sec}s at stage '{stage}'."
                )
                raise ValidationGateError(
                    msg,
                    context={"executable": cmd_list[0], "stage": stage, "timeout_sec": timeout_sec},
                )
            time.sleep(poll_interval_sec)
    except BaseException:
        _terminate_process_safely(proc)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        raise

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    return subprocess.CompletedProcess(
        args=cmd_list,
        returncode=proc.returncode,
        stdout="".join(stdout_chunks),
        stderr="".join(stderr_chunks),
    )
