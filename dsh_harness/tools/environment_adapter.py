"""Strictly sandboxed async adapter over Harbor's BaseEnvironment (README line 78).

Uses ONLY `environment.exec(...)`, `environment.upload_file(...)`, and `environment.download_file(...)`.
Never calls `docker` or reads host files outside temporary download buffers.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False

    def combined_output(self) -> str:
        parts: list[str] = []
        if self.stdout:
            parts.append(self.stdout)
        if self.stderr:
            parts.append(f"[stderr]\n{self.stderr}")
        if self.timed_out:
            parts.append("[command timed out]")
        if not parts:
            return f"(no output, exit_code={self.exit_code})"
        return "\n".join(parts)


def _normalize_exec_result(raw: Any) -> CommandResult:
    if isinstance(raw, CommandResult):
        return raw
    code = getattr(raw, "return_code", None)
    if code is None:
        code = getattr(raw, "exit_code", None)
    if code is None:
        code = getattr(raw, "returncode", 0)
    stdout = getattr(raw, "stdout", None)
    if stdout is None:
        stdout = getattr(raw, "output", "")
    stderr = getattr(raw, "stderr", "")
    return CommandResult(
        exit_code=int(code or 0),
        stdout=stdout.decode("utf-8", errors="replace") if isinstance(stdout, bytes) else str(stdout or ""),
        stderr=stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else str(stderr or ""),
        timed_out=bool(getattr(raw, "timed_out", False)),
    )


class EnvironmentAdapter:
    """Async wrapper around Harbor `BaseEnvironment`."""

    def __init__(self, environment: Any, *, default_cwd: str = "/app") -> None:
        if environment is None:
            raise ValueError("Harbor BaseEnvironment is required.")
        self.environment = environment
        self.default_cwd = default_cwd

    async def exec_shell(
        self,
        command: str,
        *,
        timeout_sec: float = 60.0,
        cwd: str | None = None,
    ) -> CommandResult:
        """Run shell command via `environment.exec(command, timeout_sec=int(...))`."""
        timeout_int = max(5, int(round(timeout_sec)))
        fn = self.environment.exec
        sig = None
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            sig = None

        kwargs: dict[str, Any] = {}
        if sig is not None:
            if "timeout_sec" in sig.parameters:
                kwargs["timeout_sec"] = timeout_int
            elif "timeout" in sig.parameters:
                kwargs["timeout"] = timeout_int
            if cwd and "cwd" in sig.parameters:
                kwargs["cwd"] = cwd

        try:
            if inspect.iscoroutinefunction(fn):
                raw = await asyncio.wait_for(fn(command, **kwargs), timeout=timeout_int + 10.0)
            else:
                raw = await asyncio.wait_for(asyncio.to_thread(fn, command, **kwargs), timeout=timeout_int + 10.0)
            return _normalize_exec_result(raw)
        except asyncio.TimeoutError:
            return CommandResult(exit_code=124, stdout="", stderr="Command timed out.", timed_out=True)

    async def read_bytes(self, container_path: str, *, timeout_sec: float = 30.0) -> bytes:
        """Read bytes from container via `environment.download_file` with `exec` base64 fallback."""
        download_fn = getattr(self.environment, "download_file", None)
        if callable(download_fn):
            with tempfile.TemporaryDirectory(prefix="t2_dl_") as tmpdir:
                local_tmp = Path(tmpdir) / "blob"
                try:
                    if inspect.iscoroutinefunction(download_fn):
                        await asyncio.wait_for(
                            download_fn(container_path, local_tmp),
                            timeout=timeout_sec,
                        )
                    else:
                        await asyncio.wait_for(
                            asyncio.to_thread(download_fn, container_path, local_tmp),
                            timeout=timeout_sec,
                        )
                    if local_tmp.is_file():
                        return local_tmp.read_bytes()
                except Exception:
                    pass

        quoted = shlex.quote(container_path)
        cmd = (
            f"python3 -c 'import base64,sys; "
            f"sys.stdout.write(base64.b64encode(open(sys.argv[1], \"rb\").read()).decode())' {quoted} "
            f"|| base64 {quoted} | tr -d '\\n'"
        )
        res = await self.exec_shell(cmd, timeout_sec=timeout_sec)
        if res.exit_code != 0:
            raise FileNotFoundError(f"Cannot read {container_path}: {res.stderr or res.stdout}")
        return base64.b64decode(res.stdout.strip())

    async def write_bytes(self, container_path: str, data: bytes, *, timeout_sec: float = 30.0) -> None:
        """Write bytes into container via `environment.upload_file` with `exec` base64 fallback."""
        parent = str(Path(container_path).parent)
        if parent and parent != ".":
            await self.exec_shell(f"mkdir -p {shlex.quote(parent)}", timeout_sec=10.0)

        upload_fn = getattr(self.environment, "upload_file", None)
        if callable(upload_fn):
            with tempfile.TemporaryDirectory(prefix="t2_ul_") as tmpdir:
                local_tmp = Path(tmpdir) / "blob"
                local_tmp.write_bytes(data)
                try:
                    if inspect.iscoroutinefunction(upload_fn):
                        await asyncio.wait_for(
                            upload_fn(local_tmp, container_path),
                            timeout=timeout_sec,
                        )
                    else:
                        await asyncio.wait_for(
                            asyncio.to_thread(upload_fn, local_tmp, container_path),
                            timeout=timeout_sec,
                        )
                    return
                except Exception:
                    pass

        b64 = base64.b64encode(data).decode("ascii")
        cmd = (
            f"python3 -c 'import base64,os,sys; p=sys.argv[1]; "
            f"os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True); "
            f"open(p, \"wb\").write(base64.b64decode(sys.argv[2]))' "
            f"{shlex.quote(container_path)} {shlex.quote(b64)}"
        )
        res = await self.exec_shell(cmd, timeout_sec=timeout_sec)
        if res.exit_code != 0:
            raise OSError(f"Cannot write {container_path}: {res.stderr or res.stdout}")
