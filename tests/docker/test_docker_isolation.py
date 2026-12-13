"""Real Docker isolation checks for agent sandboxes (Phase 7).

Runs only with APC_DOCKER_TESTS=1 and a working Docker daemon (the `sandbox` CI job).
It starts two agents (T1, T2) exactly as production does: each on its own internal network,
reachable to the outside only through its own squid egress proxy.

APC_SANDBOX_IMAGE   image to test (default apc-agent-sandbox:latest, built from agent.Dockerfile)
APC_PROXY_IMAGE     squid image (default: pinned ubuntu/squid digest)
APC_EGRESS_TESTS=1  also check that an allowlisted domain IS reachable (needs real internet)
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from apc.sandbox.docker import DockerSandbox, SandboxSpec, docker_run_args, proxy_config

pytestmark = pytest.mark.skipif(os.environ.get("APC_DOCKER_TESTS") != "1", reason="needs APC_DOCKER_TESTS=1 and Docker")

IMAGE = os.environ.get("APC_SANDBOX_IMAGE", "apc-agent-sandbox:latest")
PROXY_IMAGE = os.environ.get("APC_PROXY_IMAGE", "ubuntu/squid@sha256:6a097f68bae708cedbabd6188d68c7e2e7a38cedd05a176e1cc0ba29e3bbe029")
ALLOWED = ("example.com",)


def sh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), capture_output=True, text=True, check=check, timeout=180)


def proxy_name(spec: SandboxSpec) -> str:
    return f"apc-proxy-{spec.agent_code.lower()}"


def teardown(spec: SandboxSpec) -> None:
    sh("docker", "rm", "-f", spec.container, proxy_name(spec), check=False)
    sh("docker", "network", "rm", spec.network, check=False)
    sh("docker", "volume", "rm", spec.volume, check=False)


def start(spec: SandboxSpec, conf_dir: Path) -> None:
    teardown(spec)
    sh("docker", "network", "create", "--internal", spec.network)
    conf = conf_dir / f"squid-{spec.agent_code}.conf"
    conf.write_text(proxy_config(spec))
    conf.chmod(0o644)
    sh("docker", "run", "-d", "--name", proxy_name(spec), "--network", "bridge",
       "-v", f"{conf}:/etc/squid/squid.conf:ro", PROXY_IMAGE)
    sh("docker", "network", "connect", spec.network, proxy_name(spec))
    args = docker_run_args(spec)
    args[args.index(spec.image)] = IMAGE
    sh(*args)
    for _ in range(60):                       # wait for squid to listen on 3128
        if _listening(spec):
            return
        time.sleep(1)
    raise RuntimeError("proxy did not start: " + sh("docker", "logs", proxy_name(spec), check=False).stderr[-2000:])


def _listening(spec: SandboxSpec) -> bool:
    r = sh("docker", "exec", proxy_name(spec), "sh", "-c", "grep -qi ':0C38 ' /proc/net/tcp /proc/net/tcp6", check=False)
    return r.returncode == 0


@pytest.fixture(scope="module")
def agents():
    t1 = SandboxSpec("T1", allowed_domains=ALLOWED)
    t2 = SandboxSpec("T2", allowed_domains=ALLOWED)
    with tempfile.TemporaryDirectory() as d:
        try:
            start(t1, Path(d))
            start(t2, Path(d))
            yield DockerSandbox(t1), DockerSandbox(t2)
        finally:
            teardown(t1)
            teardown(t2)


def py(box: DockerSandbox, code: str, timeout_s: int = 30) -> dict:
    return box.exec(["python", "-c", code], timeout_s=timeout_s)


HTTP_VIA_PROXY = """
import os, sys, urllib.request, urllib.error
try:
    r = urllib.request.urlopen(sys.argv[1], timeout=15)
    print(r.status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception as e:
    print('ERR', type(e).__name__)
"""


def fetch(box: DockerSandbox, url: str) -> str:
    return box.exec(["python", "-c", HTTP_VIA_PROXY, url], timeout_s=40)["stdout"].strip()


def test_runs_as_non_root(agents):
    a, _ = agents
    assert py(a, "import os; print(os.getuid(), os.getgid())")["stdout"].split() == ["10001", "10001"]


def test_root_filesystem_is_read_only(agents):
    a, _ = agents
    r = a.exec(["sh", "-c", "touch /etc/x 2>&1; touch /usr/local/bin/x 2>&1; echo done"], timeout_s=10)
    assert r["stdout"].count("Read-only file system") == 2


def test_workspace_writable_and_tmp_noexec(agents):
    a, _ = agents
    assert a.exec(["sh", "-c", "echo hi > /workspace/f && cat /workspace/f"], timeout_s=10)["stdout"].strip() == "hi"
    r = a.exec(["sh", "-c", "printf '#!/bin/sh\\necho ran\\n' > /tmp/s && chmod +x /tmp/s && /tmp/s"], timeout_s=10)
    assert r["exit_code"] != 0 and "ran" not in r["stdout"]


def test_no_capabilities_and_no_new_privileges(agents):
    a, _ = agents
    status = a.exec(["cat", "/proc/self/status"], timeout_s=10)["stdout"]
    fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    assert int(fields["CapEff"].strip(), 16) == 0
    assert int(fields["CapBnd"].strip(), 16) == 0
    assert fields["NoNewPrivs"].strip() == "1"


def test_resource_limits_applied(agents):
    a, _ = agents
    info = json.loads(sh("docker", "inspect", a.spec.container).stdout)[0]["HostConfig"]
    assert info["Memory"] == 512 * 1024 * 1024
    assert info["MemorySwap"] == 512 * 1024 * 1024
    assert info["PidsLimit"] == 128
    assert info["NanoCpus"] == 500_000_000
    assert not info["Privileged"]
    assert "ALL" in info["CapDrop"]
    # the PID cap really holds: spawning 300 processes must fail well before that
    code = """
import subprocess
ps = []
try:
    for _ in range(300):
        ps.append(subprocess.Popen(['sleep', '20']))
except Exception:
    pass
print(len(ps))
for p in ps: p.kill()
"""
    started = int(py(a, code, timeout_s=60)["stdout"].strip())
    assert started < 128


def test_memory_limit_enforced(agents):
    a, _ = agents
    r = py(a, "b = bytearray(900 * 1024 * 1024); print('allocated')", timeout_s=60)
    assert "allocated" not in r["stdout"] and r["exit_code"] != 0


def test_no_docker_socket_and_no_secrets(agents):
    a, _ = agents
    assert a.exec(["sh", "-c", "test -e /var/run/docker.sock && echo yes || echo no"], timeout_s=10)["stdout"].strip() == "no"
    env = a.exec(["env"], timeout_s=10)["stdout"]
    for name in ("ANTHROPIC", "SUPABASE", "TELEGRAM", "DATABASE_URL", "APC_API_TOKENS", "GITHUB_TOKEN"):
        assert name not in env


def test_no_direct_internet(agents):
    a, _ = agents
    code = """
import socket
for host, port in [('1.1.1.1', 443), ('8.8.8.8', 53), ('93.184.215.14', 80)]:
    s = socket.socket(); s.settimeout(5)
    try:
        s.connect((host, port)); print('OPEN', host)
    except Exception as e:
        print('blocked', host)
    finally:
        s.close()
"""
    out = py(a, code)["stdout"]
    assert "OPEN" not in out and out.count("blocked") == 3


def test_proxy_denies_domains_outside_allowlist(agents):
    a, _ = agents
    for url in ("http://neverssl.com/", "https://www.google.com/", "http://example.com.evil.test/"):
        assert fetch(a, url) != "200", url
    log = sh("docker", "exec", proxy_name(a.spec), "cat", "/var/log/squid/access.log").stdout
    assert "TCP_DENIED/403" in log and "GET http://neverssl.com/" in log
    assert "CONNECT www.google.com:443" in log
    denied = [ln for ln in log.splitlines() if "www.google.com" in ln or "neverssl.com" in ln or "evil.test" in ln]
    assert denied and all("TCP_DENIED/403" in ln for ln in denied)


def test_proxy_blocks_private_and_metadata_addresses(agents):
    a, _ = agents
    for url in ("http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:3128/", "http://10.0.0.1/"):
        assert fetch(a, url) != "200", url


def test_agents_cannot_reach_each_other(agents):
    a, b = agents
    code = """
import socket, sys
for host in sys.argv[1:]:
    s = socket.socket(); s.settimeout(5)
    try:
        s.connect((host, 3128)); print('OPEN', host)
    except Exception:
        print('blocked', host)
    finally:
        s.close()
"""
    out = a.exec(["python", "-c", code, "apc-proxy-t2", "apc-agent-t2"], timeout_s=30)["stdout"]
    assert "OPEN" not in out and out.count("blocked") == 2
    # and its own proxy is reachable (sanity check that the test can tell the difference)
    own = a.exec(["python", "-c", code, "apc-proxy-t1"], timeout_s=30)["stdout"]
    assert "OPEN apc-proxy-t1" in own
    # workspaces are separate volumes
    a.exec(["sh", "-c", "echo secret-a > /workspace/only-a"], timeout_s=10)
    assert b.exec(["sh", "-c", "ls /workspace"], timeout_s=10)["stdout"].find("only-a") == -1


def test_exec_timeout_kills_command(agents):
    a, _ = agents
    t0 = time.monotonic()
    r = a.exec(["sleep", "30"], timeout_s=2)
    assert r["exit_code"] == 124 and time.monotonic() - t0 < 15


@pytest.mark.skipif(os.environ.get("APC_EGRESS_TESTS") != "1", reason="needs real internet")
def test_allowlisted_domain_is_reachable(agents):
    a, _ = agents
    assert fetch(a, "https://example.com/") == "200"
    assert fetch(a, "http://example.com/") == "200"
