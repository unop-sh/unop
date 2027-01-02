"""Executor for 'unop run --isolate': one Docker or Podman container for each command."""

import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from unop.contracts import Box

IMAGE = "unop-worker"
SETUP = "printf 'FROM python:3.12-slim\\nRUN pip install \"pydantic>=2\"\\n' | {program} build -t {image} -"
INSIDE = "/opt/unop"


class ContainerExecutor:
    """program: docker or podman. Default: the first one on PATH. options: more arguments for 'run', which can weaken the isolation."""

    def __init__(self, program: str | None = None, image: str = IMAGE, memory: str = "512m", cpus: float = 1, pids: int = 128,
                 tmp: str = "64m", options: Sequence[str] = ()) -> None:
        self.program, self.image, self.memory, self.cpus, self.pids, self.tmp = program, image, memory, cpus, pids, tmp
        self.options = options

    def _program(self) -> str:
        program = self.program or shutil.which("docker") or shutil.which("podman")
        if program is None:
            raise RuntimeError("docker and podman are not on PATH")
        return program

    def start(self, box: Box) -> Sequence[str]:
        program = self._program()
        found = subprocess.run([program, "image", "inspect", self.image], capture_output=True, encoding="utf-8", timeout=60)
        if found.returncode:
            if "such image" in found.stderr.lower() or "not known" in found.stderr.lower():
                raise RuntimeError(f"no image {self.image}. To make it, run this command:\n  {SETUP.format(program=Path(program).name, image=self.image)}")
            raise RuntimeError(found.stderr.strip()[-500:])
        podman = "podman" in Path(program).name
        user = ["--userns", "keep-id"] if podman and os.getuid() else []
        command = [program, "run", "--rm", "--interactive", "--name", box.name, "--pull", "never", "--network", "none", "--read-only",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges", *user, "--user", f"{os.getuid()}:{os.getgid()}",
                   "--memory", self.memory, "--memory-swap", self.memory, "--cpus", str(self.cpus), "--pids-limit", str(self.pids),
                   "--log-driver", "none", "--tmpfs", f"/tmp:rw,nosuid,nodev,noexec,size={self.tmp}",
                   "--env", "HOME=/tmp", "--env", f"PYTHONPATH={INSIDE}", "--env", "PYTHONDONTWRITEBYTECODE=1", "--workdir", "/tmp"]
        if Path("/sys/fs/selinux/enforce").exists():  # else SELinux refuses each file of the user. The alternative changes the labels of these files
            command += ["--security-opt", "label=disable"]
        empty = "ro,size=4k" + (",notmpcopyup" if podman else "")  # podman copies the content of the hidden directory without this
        for path in box.visible:
            command += _bind(path, path, read_only=True)
        for path in box.hidden:
            command += ["--tmpfs", f"{path}:{empty}"] if path.is_dir() and not path.is_symlink() else _bind(Path(os.devnull), path, read_only=True)
        command += _bind(box.outputs, box.outputs, read_only=False)
        command += _bind(box.package, Path(INSIDE, "unop"), read_only=True)
        return [*command, *self.options, "--entrypoint", "python", self.image, *box.arguments]

    def stop(self, box: Box) -> Sequence[str]:
        return [self._program(), "rm", "--force", box.name]


def _bind(source: Path, inside: Path, *, read_only: bool) -> list[str]:
    if any(character in f"{source}{inside}" for character in ',"\n'):
        raise ValueError(f"a path with a comma, a quote, or a line break cannot go into a container: {source}")
    return ["--mount", f"type=bind,source={source},target={inside}" + (",readonly" if read_only else "")]
