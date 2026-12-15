import json

from apc.llm.fake import text_reply, tool_call
from apc.llm.types import LLMResponse, Usage
from helpers import add_task, make_runtime, scalar


def test_tool_loop_completes_task(database, seeded):
    add_task(database, seeded)
    fake, _, _, runner = make_runtime(database, [
        tool_call("remember", {"memory_type": "semantic", "content": "Saudi SMEs need Power BI", "importance": 4, "key": None}),
        text_reply("Recorded the insight. Next: validate demand."),
    ])
    out = runner.run_next(seeded.agents["A"])
    assert out.status == "done" and out.steps == 2
    assert scalar(database, "select count(*) from agent_memory where agent_id=%s", seeded.agents["A"]) == 1
    second = fake.requests[1].messages
    assert second[1]["role"] == "assistant" and second[1]["content"][0]["type"] == "tool_use"
    assert second[2] == {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                                       "content": second[2]["content"][0]["content"]}]}
    # system prompt is stable and identifies the agent; research route = worker (Sonnet)
    assert "Agent A" in fake.requests[0].system and fake.requests[0].model == "claude-sonnet-5-5"
    assert {t["name"] for t in fake.requests[0].server_tools} == {"web_search", "web_fetch"}
    assert scalar(database, "select status from tasks") == "done"


def test_parallel_tool_results_go_in_one_message(database, seeded):
    add_task(database, seeded)
    two = LLMResponse(model="", stop_reason="tool_use", usage=Usage(10, 10), content=[
        {"type": "tool_use", "id": "t1", "name": "recall", "input": {"query": None, "limit": 3}},
        {"type": "tool_use", "id": "t2", "name": "nope", "input": {}}])
    fake, *_, runner = make_runtime(database, [two, text_reply("done")])
    runner.run_next(seeded.agents["A"])
    results = fake.requests[1].messages[-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]
    assert results[1]["is_error"] is True


def test_build_tasks_use_coding_route(database, seeded):
    add_task(database, seeded, task_type="build", title="Build landing page")
    fake, *_, runner = make_runtime(database, [text_reply("built")])
    runner.run_next(seeded.agents["A"])
    assert fake.requests[0].model == "claude-sonnet-5-5"


def test_approval_pauses_and_owner_decision_requeues(database, seeded):
    task = add_task(database, seeded)
    fake, *_, runner = make_runtime(database, [tool_call("request_approval", {
        "request_type": "paid_subscription", "requested_resource": "Canva Pro for product mockups",
        "requested_permission_code": "integration:canva", "duration_days": 30,
        "business_justification": "Mockups increase template conversion on product pages.",
        "current_limitation": "No design tool", "expected_cost_usd": 15, "expected_benefit_usd": 60,
        "expected_benefit": "Higher conversion", "alternatives": ["free tools"], "risk_level": 2,
        "risk_assessment": "Low", "expected_implementation_time": "1 day",
        "rejection_consequences": "Lower-quality mockups", "block_current_task": True, "opportunity_id": None})])
    out = runner.run_next(seeded.agents["A"])
    assert out.status == "waiting_approval"
    assert runner.run_next(seeded.agents["A"]) is None          # nothing else queued; the task stays paused
    req = scalar(database, "select approval_request_id from tasks where id=%s", task)
    with database.session(seeded.owner_principal) as c:
        c.execute("select decide_approval(%s,'approved','telegram')", (req,))
    assert scalar(database, "select status from tasks where id=%s", task) == "queued"
    assert scalar(database, "select count(*) from agent_permissions where permission_code='integration:canva'") == 1


def test_refusal_fails_task(database, seeded):
    add_task(database, seeded)
    refusal = LLMResponse(model="", stop_reason="refusal", content=[], usage=Usage(5, 0), refusal_category="cyber")
    *_, runner = make_runtime(database, [refusal])
    assert runner.run_next(seeded.agents["A"]).status == "failed"


def test_step_limit_blocks_runaway_loops(database, seeded):
    add_task(database, seeded)
    loop = [tool_call("recall", {"query": None, "limit": 1}, call_id=f"t{i}") for i in range(3)]
    *_, runner = make_runtime(database, loop, max_steps=3)
    out = runner.run_next(seeded.agents["A"])
    assert out.status == "blocked"
    assert scalar(database, "select blocked_reason from tasks") == "step limit reached"


def test_budget_block_requeues_task_for_later(database, seeded):
    add_task(database, seeded)
    with database.admin() as c:
        c.execute("insert into model_usage(agent_id,route,provider,model_id,cost_usd,outcome) "
                  "values (%s,'worker','anthropic','claude-sonnet-5-5',5,'success')", (seeded.agents["A"],))
    fake, *_, runner = make_runtime(database, [])
    out = runner.run_next(seeded.agents["A"])
    assert out.status == "queued" and fake.requests == []
    assert scalar(database, "select run_after > now() + interval '5 hours' from tasks") is True


def test_agents_never_see_each_others_context(database, seeded):
    with database.admin() as c:
        b = c.execute("select id, workspace_id from agents where code='B'").fetchone()
        c.execute("insert into agent_memory(agent_id,workspace_id,memory_type,content,importance) "
                  "values (%s,%s,'semantic','B SECRET STRATEGY',5)", (b["id"], b["workspace_id"]))
    add_task(database, seeded, "A")
    fake, *_, runner = make_runtime(database, [text_reply("ok")])
    runner.run_next(seeded.agents["A"])
    assert "B SECRET STRATEGY" not in json.dumps(fake.requests[0].messages)
