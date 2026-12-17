"""Per-agent execution isolation with Docker.

Each agent gets one long-lived container created from deploy/sandbox/agent.Dockerfile:
non-root user, read-only root filesystem, a private writable workspace volume, all Linux
capabilities dropped, no-new-privileges, CPU/memory/PID limits, no Docker socket, and network
access only through that agent's egress proxy (domain allowlist). No secrets are passed in.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

PROXY_TEMPLATE = Path(__file__).resolve().parents[3] / "deploy" / "proxy" / "squid.conf.tmpl"


@dataclass(frozen=True)
class SandboxLimits:
    cpus: str = "0.5"
    memory: str = "512m"
    pids: int = 128
    tmpfs_size: str = "64m"


@dataclass
class SandboxSpec:
    agent_code: str
    image: str = "apc-agent-sandbox:latest"
    limits: SandboxLimits = field(default_factory=SandboxLimits)
    allowed_domains: tuple[str, ...] = ()

    @property
    def container(self) -> str:
        return f"apc-agent-{self.agent_code.lower()}"

    @property
    def network(self) -> str:
        return f"apc-net-{self.agent_code.lower()}"          # internal network shared only with its proxy

    @property
    def proxy_url(self) -> str:
        return f"http://apc-proxy-{self.agent_code.lower()}:3128"

    @property
    def volume(self) -> str:
        return f"apc-ws-{self.agent_code.lower()}"


def docker_run_args(spec: SandboxSpec) -> list[str]:
    """`docker run` arguments for an agent sandbox. Kept pure for unit tests."""
    lim = spec.limits
    return [
        "docker", "run", "-d", "--name", spec.container,
        "--user", "10001:10001",
        "--read-only",
        "--tmpfs", f"/tmp:rw,noexec,nosuid,size={lim.tmpfs_size}",
        "--mount", f"type=volume,src={spec.volume},dst=/workspace",
        "--workdir", "/workspace",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--cpus", lim.cpus, "--memory", lim.memory, "--memory-swap", lim.memory,
        "--pids-limit", str(lim.pids),
        "--network", spec.network,                     # created with --internal: no direct route out
        "--env", f"HTTP_PROXY={spec.proxy_url}", "--env", f"HTTPS_PROXY={spec.proxy_url}",
        "--env", "NO_PROXY=",
        "--restart", "unless-stopped",
        "--label", f"apc.agent={spec.agent_code}",
        spec.image, "sleep", "infinity",
    ]


def proxy_config(spec: SandboxSpec) -> str:
    # A leading dot makes squid match the domain and all of its subdomains.
    domains = " ".join(sorted({"." + d.lstrip(".").lower() for d in spec.allowed_domains})) or ".none.invalid"
    return PROXY_TEMPLATE.read_text().replace("{{ALLOWED_DOMAINS}}", domains).replace("{{AGENT}}", spec.agent_code)


class DockerSandbox:
    """Executes commands in the agent's container via `docker exec` (no shell interpolation)."""

    def __init__(self, spec: SandboxSpec):
        self.spec = spec

    def exec(self, command: list[str], *, timeout_s: int) -> dict:
        args = ["docker", "exec", "--user", "10001:10001", self.spec.container, "timeout", "--kill-after=5",
                str(timeout_s), *command]
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=timeout_s + 15, check=False)
        except subprocess.TimeoutExpired:
            return {"exit_code": 124, "stdout": "", "stderr": "timeout"}
        return {"exit_code": p.returncode, "stdout": p.stdout[-20000:], "stderr": p.stderr[-5000:]}

    def read_file(self, path: str, *, max_bytes: int) -> bytes:
        """Raw bytes of a file under /workspace (for publishing products). The caller validates
        that path is relative; head -c caps what is read, and a larger file is refused."""
        args = ["docker", "exec", "--user", "10001:10001", self.spec.container, "head", "-c", str(max_bytes + 1),
                "--", f"/workspace/{path}"]
        p = subprocess.run(args, capture_output=True, timeout=120, check=False)
        if p.returncode != 0:
            raise FileNotFoundError(p.stderr.decode(errors="replace")[-300:] or path)
        if len(p.stdout) > max_bytes:
            raise ValueError(f"{path} is larger than {max_bytes} bytes")
        return p.stdout
