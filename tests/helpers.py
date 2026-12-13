from __future__ import annotations

from apc.config import load_config
from apc.llm.fake import FakeProvider
from apc.llm.router import ModelRouter
from apc.runtime.queue import TaskQueue
from apc.runtime.runner import AgentRunner
from apc.tools.base import ToolContext
from apc.tools.builtin import builtin_tools
from apc.tools.gateway import ToolGateway, ToolRegistry


def agent_ctx(db, seeded, code="A", task_id=None):
    agent_id = seeded.agents[code]
    with db.admin() as c:
        a = c.execute("select * from agents where id=%s", (agent_id,)).fetchone()
    return ToolContext(agent_id=a["id"], principal_id=db.principal_for_agent(agent_id), workspace_id=a["workspace_id"],
                       challenge_id=a["challenge_id"], db=db, task_id=task_id)


def make_runtime(db, steps, *, specs=None, max_steps=20):
    fake = FakeProvider(steps)
    router = ModelRouter(load_config(), db, {"anthropic": fake})
    gateway = ToolGateway(ToolRegistry(specs or builtin_tools()))
    runner = AgentRunner(db, router, gateway, TaskQueue(db, "test-worker"), max_steps=max_steps)
    return fake, router, gateway, runner


def add_task(db, seeded, code="A", title="Find a first opportunity", task_type="research"):
    with db.admin() as c:
        a = c.execute("select id, workspace_id from agents where code=%s", (code,)).fetchone()
        return c.execute("insert into tasks(agent_id,workspace_id,title,task_type) values (%s,%s,%s,%s) returning id",
                         (a["id"], a["workspace_id"], title, task_type)).fetchone()["id"]


def scalar(db, sql, *args):
    with db.admin() as c:
        row = c.execute(sql, args).fetchone()
        return None if row is None else next(iter(row.values()))
