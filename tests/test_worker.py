"""The long-running worker: fairness, stale-task recovery, periodic jobs, sandbox failures, stop."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from apc.llm.fake import text_reply
from apc.worker import Worker
from helpers import add_task, make_runtime, scalar

NOW = datetime.now(timezone.utc)  # seeded challenges start at now(); a fixed date would expire


def worker(database, replies=10, sandboxes=None):
    fake, _, _, runner = make_runtime(database, [text_reply("done") for _ in range(replies)])
    return fake, Worker(database, runner, runner.queue, sandboxes=sandboxes)


def test_each_agent_gets_one_task_per_cycle(database, seeded):
    for _ in range(3):
        add_task(database, seeded, "A")
    add_task(database, seeded, "B")
    _, w = worker(database)
    w._last_periodic = NOW   # no scheduled daily tasks here: this test is about fairness only
    first = w.cycle(NOW)
    assert first.ran == [("A", "done"), ("B", "done")]           # A's backlog does not starve B
    assert w.cycle(NOW).ran == [("A", "done")]
    assert w.cycle(NOW).ran == [("A", "done")]
    assert w.cycle(NOW).ran == []


def test_nothing_runs_unless_challenge_is_running(database, seeded):
    add_task(database, seeded, "A")
    with database.admin() as c:
        c.execute("update challenges set status='draft'")
    fake, w = worker(database)
    out = w.cycle(NOW)
    assert out.ran == [] and out.periodic is not None and fake.requests == []


def test_periodic_jobs_run_every_five_minutes(database, seeded):
    _, w = worker(database)
    assert w.cycle(NOW).periodic is not None
    assert w.cycle(NOW + timedelta(minutes=2)).periodic is None
    assert w.cycle(NOW + timedelta(minutes=5)).periodic is not None


def test_stale_running_task_is_recovered(database, seeded):
    t = add_task(database, seeded, "A")
    with database.admin() as c:
        c.execute("update tasks set status='running', attempts=1, locked_by='dead-worker', "
                  "locked_at=now()-interval '2 hours' where id=%s", (t,))
    _, w = worker(database)
    w._last_periodic = NOW   # recovery only, no scheduled daily tasks
    out = w.cycle(NOW)
    assert out.recovered == 1 and out.ran == [("A", "done")]
    assert scalar(database, "select status from tasks where id=%s", t) == "done"


def test_out_of_attempts_stale_task_fails(database, seeded):
    t = add_task(database, seeded, "A")
    with database.admin() as c:
        c.execute("update tasks set status='running', attempts=max_attempts, locked_at=now()-interval '2 hours' "
                  "where id=%s", (t,))
    _, w = worker(database)
    assert w.cycle(NOW).recovered == 1
    assert scalar(database, "select status from tasks where id=%s", t) == "failed"


class BrokenForA:
    def __init__(self):
        self.calls = []

    def ensure(self, agent_id, code):
        self.calls.append(code)
        if code == "A":
            raise RuntimeError("docker unavailable")
        return object()


def test_one_broken_sandbox_does_not_stop_other_agents(database, seeded):
    add_task(database, seeded, "A")
    add_task(database, seeded, "B")
    sb = BrokenForA()
    _, w = worker(database, sandboxes=sb)
    out = w.cycle(NOW)
    assert sb.calls == ["A", "B", "C"]                            # manager gets no sandbox
    assert out.sandbox_errors == {"A": "docker unavailable"}
    assert ("B", "done") in out.ran and ("A", "done") in out.ran  # A still works, without sandbox_exec
    assert str(seeded.agents["A"]) not in w.runner.sandbox_for


def test_stop_ends_the_loop(database, seeded):
    add_task(database, seeded, "A")
    add_task(database, seeded, "B")
    _, w = worker(database)
    w.stop.set()
    assert w.cycle(NOW).ran == []


def test_nothing_runs_after_the_challenge_window(database, seeded):
    add_task(database, seeded, "A")
    with database.admin() as c:
        c.execute("update challenges set starts_at=%s, ends_at=%s", (NOW - timedelta(days=2), NOW - timedelta(hours=1)))
    fake, w = worker(database)
    assert w.cycle(NOW).ran == [] and fake.requests == []
