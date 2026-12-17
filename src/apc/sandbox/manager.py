"""Creates and maintains each agent's sandbox: internal network, egress proxy and workspace container.

Egress allowlist = BASE_ALLOWED_DOMAINS + the agent's active `net:<domain>` permissions (granted by the
owner through approvals). When the allowlist changes, the proxy config is rewritten and squid reloaded,
so a granted or expired network permission takes effect without restarting the agent's container.
"""
from __future__ import annotations

import logging
import subprocess
from dataclasses import replace
from pathlib import Path

from apc.sandbox.docker import DockerSandbox, SandboxSpec, docker_run_args, proxy_config

log = logging.getLogger(__name__)

# Package registries only: enough to install libraries, nothing to contact people with.
BASE_ALLOWED_DOMAINS = ("pypi.org", "files.pythonhosted.org", "registry.npmjs.org")
PROXY_IMAGE = "ubuntu/squid@sha256:6a097f68bae708cedbabd6188d68c7e2e7a38cedd05a176e1cc0ba29e3bbe029"


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=120)


def _exists(kind: str, name: str) -> bool:
    return _docker(kind, "inspect", name, check=False).returncode == 0


def _running(name: str) -> bool:
    r = _docker("inspect", "-f", "{{.State.Running}}", name, check=False)
    return r.returncode == 0 and r.stdout.strip() == "true"


class SandboxManager:
    def __init__(self, db, *, conf_dir: Path, image: str = "apc-agent-sandbox:latest", proxy_image: str = PROXY_IMAGE):
        self.db, self.conf_dir, self.image, self.proxy_image = db, Path(conf_dir), image, proxy_image
        self.conf_dir.mkdir(parents=True, exist_ok=True)

    def allowed_domains(self, agent_id: str) -> tuple[str, ...]:
        with self.db.session(self.db.system_principal()) as c:
            rows = c.execute(
                "select substr(permission_code, 5) as d from agent_permissions where agent_id=%s and resource_type='network' "
                "and permission_code like 'net:%%' and revoked_at is null and valid_from <= now() "
                "and (expires_at is null or expires_at > now())", (agent_id,)).fetchall()
        return tuple(sorted({*BASE_ALLOWED_DOMAINS, *(r["d"] for r in rows)}))

    def spec_for(self, agent_id: str, code: str) -> SandboxSpec:
        return SandboxSpec(code, image=self.image, allowed_domains=self.allowed_domains(agent_id))

    def proxy_name(self, spec: SandboxSpec) -> str:
        return f"apc-proxy-{spec.agent_code.lower()}"

    def ensure(self, agent_id: str, code: str) -> DockerSandbox:
        """Idempotent: creates what is missing, reloads the proxy when the allowlist changed."""
        spec = self.spec_for(agent_id, code)
        if not _exists("network", spec.network):
            _docker("network", "create", "--internal", "--label", f"apc.agent={code}", spec.network)
        conf = self.conf_dir / f"squid-{code.lower()}.conf"
        new_conf = proxy_config(spec)
        changed = not conf.exists() or conf.read_text() != new_conf
        if changed:
            conf.write_text(new_conf)
            conf.chmod(0o644)
        proxy = self.proxy_name(spec)
        if not _exists("container", proxy):
            _docker("run", "-d", "--name", proxy, "--restart", "unless-stopped", "--network", "bridge",
                    "--label", f"apc.agent={code}", "-v", f"{conf}:/etc/squid/squid.conf:ro", self.proxy_image)
            _docker("network", "connect", spec.network, proxy)
        elif changed:
            _docker("exec", proxy, "squid", "-k", "reconfigure", check=False)
            log.info("agent %s egress allowlist now: %s", code, ", ".join(spec.allowed_domains))
        if not _running(proxy):
            _docker("start", proxy)
        if not _exists("container", spec.container):
            _docker(*docker_run_args(spec)[1:])
        elif not _running(spec.container):
            _docker("start", spec.container)
        return DockerSandbox(spec)

    def remove(self, code: str) -> None:
        """Remove containers and network (the workspace volume is kept)."""
        spec = replace(SandboxSpec(code), image=self.image)
        _docker("rm", "-f", spec.container, self.proxy_name(spec), check=False)
        _docker("network", "rm", spec.network, check=False)
