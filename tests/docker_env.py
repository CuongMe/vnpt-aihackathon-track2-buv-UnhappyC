"""Môi trường đề dựng thẳng bằng docker compose, cùng giao diện với environment của Harbor.

Không đi qua track2, không gọi model nên không tốn token. Dùng thử tay: python tests/docker_env.py up|down|sh <đề> [lệnh]
"""
import asyncio, os, re, sys, tempfile
from pathlib import Path
from types import SimpleNamespace

KIT = Path(__file__).resolve().parents[1]
MAIN = "services:\n  main:\n    build: {context: '${CONTEXT_DIR}'}\n    command: ['sh', '-c', 'sleep infinity']\n"


def find_task(name: str) -> Path:
    """Tìm thư mục đề theo tên, ở cả examples lẫn public."""
    return next(p for p in KIT.glob("tasks/*/*") if p.name == name)


class DockerEnv:
    def __init__(self, task: str):
        self.dir, self.project = find_task(task) / "environment", "hx-" + re.sub(r"[^a-z0-9]+", "-", task.lower())
        self.base = Path(tempfile.gettempdir()) / "hx-compose-main.yaml"
        self.base.write_text(MAIN, encoding="utf-8")
        extra = next(iter(self.dir.glob("docker-compose.y*ml")), None)
        self.compose = ["docker", "compose", "-p", self.project, "--project-directory", str(self.dir), "-f", str(self.base), *(["-f", str(extra)] if extra else [])]

    async def _run(self, *args: str, timeout: float | None = None) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env={**os.environ, "CONTEXT_DIR": str(self.dir)})
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError:
            proc.kill()
            raise RuntimeError(f"Command timed out after {timeout} seconds") from None  # đúng kiểu lỗi của Harbor
        return SimpleNamespace(return_code=proc.returncode, stdout=out.decode("utf-8", "replace"), stderr=None)

    async def start(self):
        done = await self._run(*self.compose, "up", "-d", "--build", "--wait", timeout=300)
        if done.return_code: raise RuntimeError(done.stdout[-2000:])
        return self

    async def stop(self): await self._run(*self.compose, "down", "-v", "--remove-orphans", "-t", "1", timeout=120)
    async def __aenter__(self): return await self.start()
    async def __aexit__(self, *_): await self.stop()

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None, service="main"):
        opts = [*(["-w", cwd] if cwd else []), *[x for k, v in (env or {}).items() for x in ("-e", f"{k}={v}")], *(["-u", str(user)] if user else [])]
        return await self._run(*self.compose, "exec", "-T", *opts, service, "bash" if service == "main" else "sh", "-c", command, timeout=timeout_sec)

    async def _copy(self, source, target):
        done = await self._run(*self.compose, "cp", str(source), str(target))
        if done.return_code: raise RuntimeError(done.stdout)

    async def upload_file(self, source_path, target_path): await self._copy(source_path, f"main:{target_path}")
    async def upload_dir(self, source_dir, target_dir): await self.exec(f"mkdir -p {target_dir}"); await self._copy(f"{source_dir}/.", f"main:{target_dir}")
    async def download_file(self, source_path, target_path): await self._copy(f"main:{source_path}", target_path)
    async def download_dir(self, source_dir, target_dir): Path(target_dir).mkdir(parents=True, exist_ok=True); await self._copy(f"main:{source_dir}/.", target_dir)


async def main(action: str, task: str, command: str = ""):
    env = DockerEnv(task)
    if action == "up": await env.start()
    if action == "down": await env.stop()
    if action == "sh": print((await env.exec(command, timeout_sec=120)).stdout)

if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:]))
