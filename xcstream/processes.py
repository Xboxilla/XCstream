"""Owned subprocess lifecycle helpers for XCstream media generations."""

from __future__ import annotations

import os
import signal
import subprocess
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TerminationResult:
    exited: bool
    forced: bool
    returncode: int | None


class ManagedProcess:
    """Terminate one XCstream-owned process generation and its descendants."""

    @staticmethod
    def spawn_group_kwargs() -> dict[str, Any]:
        if os.name == "nt":
            flag = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            return {"creationflags": flag}
        return {"start_new_session": True}

    @staticmethod
    def _signal_posix_group(proc: subprocess.Popen[Any], sig: int) -> bool:
        try:
            pgid = os.getpgid(proc.pid)
            if pgid == os.getpgrp():
                return False
            os.killpg(pgid, sig)
            return True
        except (OSError, ProcessLookupError):
            return False

    @staticmethod
    def _graceful_signal(proc: subprocess.Popen[Any]) -> None:
        if os.name != "nt" and ManagedProcess._signal_posix_group(proc, signal.SIGTERM):
            return
        if os.name == "nt" and hasattr(signal, "CTRL_BREAK_EVENT"):
            try:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
                return
            except (OSError, ValueError):
                pass
        try:
            proc.terminate()
        except OSError:
            pass

    @staticmethod
    def _force_tree(proc: subprocess.Popen[Any]) -> None:
        if os.name != "nt" and ManagedProcess._signal_posix_group(proc, signal.SIGKILL):
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            proc.kill()
        except OSError:
            pass

    @staticmethod
    def close_pipes(proc: subprocess.Popen[Any]) -> None:
        for stream in (proc.stdout, proc.stdin, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except OSError:
                pass

    @staticmethod
    def terminate_tree(
        proc: subprocess.Popen[Any],
        graceful_timeout: float,
        force_timeout: float = 1.0,
        close_pipes: bool = True,
    ) -> TerminationResult:
        if proc.poll() is not None:
            if close_pipes:
                ManagedProcess.close_pipes(proc)
            return TerminationResult(True, False, proc.returncode)

        ManagedProcess._graceful_signal(proc)
        forced = False
        try:
            proc.wait(timeout=max(0.0, graceful_timeout))
        except subprocess.TimeoutExpired:
            forced = True
            ManagedProcess._force_tree(proc)
            try:
                proc.wait(timeout=max(0.0, force_timeout))
            except subprocess.TimeoutExpired:
                pass
        finally:
            if close_pipes:
                ManagedProcess.close_pipes(proc)
        return TerminationResult(proc.poll() is not None, forced, proc.returncode)
