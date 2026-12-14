"""SandboxManager against a real Docker daemon (gated like the isolation tests)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from apc.sandbox.manager import SandboxManager

pytestmark = pytest.mark.skipif(os.environ.get("APC_DOCKER_TESTS") != "1", reason="needs APC_DOCKER_TESTS=1 and Docker")

IMAGE = os.environ.get("APC_SANDBOX_IMAGE", "apc-agent-sandbox:latest")
CODE = "M9"


class FixedAllowlist(SandboxManager):
    """Skips the database: the allowlist is set by the test."""

    domains: tuple[str, ...] = ("pypi.org",)

    def allowed_domains(self, agent_id: str) -> tuple[str, ...]:
        return self.domains


def inspect(fmt: str, name: str) -> str:
    r = subprocess.run(["docker", "inspect", "-f", fmt, name], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


@pytest.fixture
def manager(tmp_path: Path):
    m = FixedAllowlist(None, conf_dir=tmp_path, image=IMAGE)
    m.remove(CODE)
    yield m
    m.remove(CODE)


def test_ensure_creates_isolated_sandbox_and_is_idempotent(manager, tmp_path):
    manager.ensure("agent-id", CODE)
    assert inspect("{{.Internal}}", "apc-net-m9") == "true"
    assert inspect("{{.State.Running}}", "apc-agent-m9") == "true"
    assert inspect("{{.State.Running}}", "apc-proxy-m9") == "true"
    assert inspect("{{.HostConfig.RestartPolicy.Name}}", "apc-proxy-m9") == "unless-stopped"
    first_id = inspect("{{.Id}}", "apc-agent-m9")

    manager.ensure("agent-id", CODE)  # second call changes nothing
    assert inspect("{{.Id}}", "apc-agent-m9") == first_id

    # the agent has no route out except its proxy
    r = subprocess.run(["docker", "exec", "apc-agent-m9", "python3", "-c",
                        "import socket;s=socket.socket();s.settimeout(5);s.connect(('1.1.1.1',443))"],
                       capture_output=True, text=True)
    assert r.returncode != 0


def test_allowlist_change_rewrites_proxy_config(manager, tmp_path):
    manager.ensure("agent-id", CODE)
    conf = tmp_path / "squid-m9.conf"
    assert "example.org" not in conf.read_text()
    manager.domains = ("pypi.org", "example.org")
    manager.ensure("agent-id", CODE)
    assert "example.org" in conf.read_text()
    assert inspect("{{.State.Running}}", "apc-proxy-m9") == "true"


def test_remove_cleans_up(manager):
    manager.ensure("agent-id", CODE)
    manager.remove(CODE)
    assert inspect("{{.Id}}", "apc-agent-m9") == ""
    assert inspect("{{.Id}}", "apc-proxy-m9") == ""
    assert inspect("{{.Id}}", "apc-net-m9") == ""
