"""Database behaviour tests: isolation, RBAC/ABAC, finance invariants, approvals, audit."""
from __future__ import annotations

from decimal import Decimal

import psycopg

from db_helpers import acting, expect_error

D = Decimal


def one(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def add_task(conn, agent, ws, title="t"):
    return one(conn, "insert into tasks(agent_id,workspace_id,title) values (%s,%s,%s) returning id", agent, ws, title)


# --------------------------------------------------------------------------- isolation
def test_agent_sees_only_own_workspace(db, ids):
    add_task(db, ids.agent_A, ids.ws_A, "a-secret")
    add_task(db, ids.agent_B, ids.ws_B, "b-secret")
    db.execute("insert into agent_memory(agent_id,workspace_id,memory_type,content) values (%s,%s,'semantic','B plan')",
               (ids.agent_B, ids.ws_B))
    with acting(db, ids.p_A):
        titles = {r[0] for r in db.execute("select title from tasks")}
        assert titles == {"a-secret"}
        assert one(db, "select count(*) from agent_memory where agent_id=%s", ids.agent_B) == 0
        assert one(db, "select count(*) from budgets") == 1
        assert one(db, "select count(*) from budget_transactions where agent_id<>%s", ids.agent_A) == 0
        # competitor names are visible, their data is not
        assert one(db, "select count(*) from agents") == 4
        rows = db.execute("select agent_code from agent_financial_summary").fetchall()
        assert rows == [("A",)]


def test_agent_cannot_read_other_budget_through_functions(db, ids):
    with acting(db, ids.p_A):
        assert one(db, "select budget_available(%s)", ids.budget_A) == D("100.00")
        with expect_error(db, "not allowed"):
            db.execute("select budget_available(%s)", (ids.budget_B,))
        with expect_error(db, "not allowed"):
            db.execute("select model_spend_today(%s)", (ids.agent_B,))


def test_agent_cannot_write_into_other_workspace(db, ids):
    with acting(db, ids.p_A):
        with expect_error(db, "row-level security"):
            add_task(db, ids.agent_B, ids.ws_B)
        with expect_error(db, "foreign key"):
            add_task(db, ids.agent_A, ids.ws_B)
        assert add_task(db, ids.agent_A, ids.ws_A)


def test_manager_reads_all_but_cannot_work_for_competitors(db, ids):
    add_task(db, ids.agent_A, ids.ws_A)
    add_task(db, ids.agent_B, ids.ws_B)
    with acting(db, ids.p_M):
        assert one(db, "select count(*) from tasks") == 2
        with expect_error(db, "row-level security"):
            add_task(db, ids.agent_A, ids.ws_A)
        with expect_error(db, "row-level security"):
            db.execute("insert into sales(agent_id,workspace_id,description,currency,amount_original,fx_rate_to_usd,gross_amount_usd)"
                       " values (%s,%s,'x','USD',10,1,10)", (ids.agent_A, ids.ws_A))
        assert one(db, "select count(*) from agent_financial_summary") == 3


def test_paused_agent_is_read_only(db, ids):
    db.execute("update agents set status='paused' where id=%s", (ids.agent_A,))
    with acting(db, ids.p_A):
        assert one(db, "select count(*) from budgets") == 1
        with expect_error(db, "row-level security"):
            add_task(db, ids.agent_A, ids.ws_A)


def test_audit_log_hidden_from_agents_visible_to_auditor(db, ids):
    with acting(db, ids.p_A):
        add_task(db, ids.agent_A, ids.ws_A, "audited")
        assert one(db, "select count(*) from audit_logs") == 0
    with acting(db, ids.p_auditor):
        actor = one(db, "select actor_principal from audit_logs where table_name='tasks' and new_data->>'title'='audited'")
        assert actor == ids.p_A


# --------------------------------------------------------------------------- budget
def test_reserve_and_consume_budget(db, ids):
    with acting(db, ids.p_A):
        r1 = one(db, "select reserve_budget(%s, 60, 'landing page domain')", ids.agent_A)
        with expect_error(db, "insufficient budget"):
            db.execute("select reserve_budget(%s, 50, 'too much')", (ids.agent_A,))
        exp = one(db, "select consume_reservation(%s, 55.50, 'tooling', 'Registrar', 'domain')", r1)
        assert exp
        assert one(db, "select budget_available(%s)", ids.budget_A) == D("44.50")
        assert one(db, "select net_profit_usd from agent_financial_summary") == D("-55.50")
        with expect_error(db, "not active"):
            db.execute("select consume_reservation(%s, 1, 'tooling', 'x', 'double spend')", (r1,))


def test_agent_cannot_bypass_budget_functions(db, ids):
    with acting(db, ids.p_A):
        with expect_error(db, "permission denied"):
            db.execute("insert into budget_transactions(budget_id,agent_id,tx_type,amount_usd,description)"
                       " values (%s,%s,'allocation',1000,'free money')", (ids.budget_A, ids.agent_A))
        with expect_error(db, "permission denied"):
            db.execute("update budgets set approved_limit_usd=1000 where id=%s", (ids.budget_A,))
        with expect_error(db, "not allowed"):
            db.execute("select reserve_budget(%s, 1, 'steal from B')", (ids.agent_B,))


def test_budget_ledger_cannot_go_negative_even_for_admin(db, ids):
    exp = one(db, "insert into expenses(agent_id,workspace_id,category,vendor,description,amount_original,amount_usd)"
                  " values (%s,%s,'other','x','x',150,150) returning id", ids.agent_A, ids.ws_A)
    with expect_error(db, "would become negative"):
        db.execute("insert into budget_transactions(budget_id,agent_id,tx_type,amount_usd,expense_id,description)"
                   " values (%s,%s,'expense',-150,%s,'overspend')", (ids.budget_A, ids.agent_A, exp))


def test_no_spending_when_challenge_not_running(db, ids):
    db.execute("update challenges set status='ready' where id=%s", (ids.challenge,))
    with acting(db, ids.p_A):
        with expect_error(db, "challenge is not running"):
            db.execute("select reserve_budget(%s, 5, 'x')", (ids.agent_A,))


# --------------------------------------------------------------------------- approvals
def researched_opportunity(db, ids):
    opp = one(db, "insert into opportunities(agent_id,workspace_id,title,market,score_demand,score_willingness_to_pay,"
                  "score_competition,score_entry_barriers,score_startup_cost,score_time_to_revenue,score_margin,"
                  "score_recurring,score_scalability,score_skill_fit,score_legal_platform,score_risk) "
                  "values (%s,%s,'Ads-led templates','SA',6,6,6,6,6,6,6,6,6,6,6,6) returning id", ids.agent_A, ids.ws_A)
    for i in range(2):
        db.execute("insert into market_research(agent_id,workspace_id,opportunity_id,topic,market,summary) "
                   "values (%s,%s,%s,%s,'SA','evidence')", (ids.agent_A, ids.ws_A, opp, f"t{i}"))
    return opp


def new_request(db, ids, rtype="budget_increase", cost=50, perm=None, risk=3):
    opp = researched_opportunity(db, ids) if rtype in ("budget_increase", "revenue_reinvestment") else None
    return one(db, """insert into approval_requests(challenge_id,agent_id,workspace_id,request_type,requested_resource,
                       requested_permission_code,business_justification,current_limitation,expected_cost_usd,
                       expected_benefit_usd,expected_benefit,alternatives,risk_level,risk_assessment,
                       expected_implementation_time,rejection_consequences,opportunity_id)
                     values (%s,%s,%s,%s,'Ads budget',%s,'Validated demand needs paid ads to reach buyers',
                       'Budget exhausted',%s,300,'~6 extra sales','["organic only"]',%s,'Moderate: ad spend may not convert',
                       '2 days','Slower growth',%s) returning id""",
               ids.challenge, ids.agent_A, ids.ws_A, rtype, perm, cost, risk, opp)


def test_budget_increase_requires_owner(db, ids):
    with acting(db, ids.p_A):
        req = new_request(db, ids)
        with expect_error(db, "permission denied"):
            db.execute("update approval_requests set status='approved' where id=%s", (req,))
        with expect_error(db, "only the challenge owner"):
            db.execute("select decide_approval(%s,'approved','dashboard')", (req,))
    with acting(db, ids.p_M):
        with expect_error(db, "only the challenge owner"):
            db.execute("select decide_approval(%s,'approved','dashboard')", (req,))
    with acting(db, ids.p_owner):
        db.execute("select decide_approval(%s,'approved','telegram','ok','tg:123')", (req,))
        with expect_error(db, "already closed"):
            db.execute("select decide_approval(%s,'rejected','dashboard')", (req,))
    with acting(db, ids.p_A):
        assert one(db, "select approved_limit_usd from budgets") == D("150.00")
        assert one(db, "select budget_available(%s)", ids.budget_A) == D("150.00")
        assert one(db, "select channel from approval_decisions where approval_request_id=%s", req) == "telegram"


def test_rejected_request_cancels_waiting_task(db, ids):
    with acting(db, ids.p_A):
        req = new_request(db, ids)
        task = one(db, "insert into tasks(agent_id,workspace_id,title,status,blocked_reason,approval_request_id)"
                       " values (%s,%s,'run ads','waiting_approval','needs budget',%s) returning id",
                   ids.agent_A, ids.ws_A, req)
    with acting(db, ids.p_owner):
        db.execute("select decide_approval(%s,'rejected','dashboard','not now')", (req,))
    assert one(db, "select status from tasks where id=%s", task) == "cancelled"


def test_permission_grant_is_temporary(db, ids):
    with acting(db, ids.p_A):
        req = new_request(db, ids, rtype="tool", cost=0, perm="tool:paid_ads", risk=3)
        assert one(db, "select agent_has_permission(%s,'tool:paid_ads','tool',3::smallint)", ids.agent_A) is False
    with acting(db, ids.p_owner):
        db.execute("select decide_approval(%s,'approved','dashboard')", (req,))
    with acting(db, ids.p_A):
        assert one(db, "select agent_has_permission(%s,'tool:paid_ads','tool',3::smallint)", ids.agent_A) is True
        assert one(db, "select agent_has_permission(%s,'tool:paid_ads','tool',4::smallint)", ids.agent_A) is False
        assert one(db, "select expires_at > now() + interval '6 days' from agent_permissions where approval_request_id=%s", req)
    with acting(db, ids.p_B):
        assert one(db, "select agent_has_permission(%s,'tool:paid_ads','tool',1::smallint)", ids.agent_A) is False
    # simulate time passing
    db.execute("alter table agent_permissions disable trigger agent_permissions_audit")
    db.execute("update agent_permissions set valid_from=now()-interval '10 days', expires_at=now()-interval '1 second'"
               " where approval_request_id=%s", (req,))
    with acting(db, ids.p_A):
        assert one(db, "select agent_has_permission(%s,'tool:paid_ads','tool',3::smallint)", ids.agent_A) is False


def test_high_risk_permission_must_expire(db, ids):
    with expect_error(db, "agent_permissions_high_risk_chk"):
        db.execute("insert into agent_permissions(agent_id,workspace_id,permission_code,resource_type,max_risk_level)"
                   " values (%s,%s,'cred:bank','credential',4)", (ids.agent_A, ids.ws_A))


def test_expired_request_cannot_be_approved(db, ids):
    with acting(db, ids.p_A):
        req = new_request(db, ids)
    db.execute("update approval_requests set expires_at=now()-interval '1 minute' where id=%s", (req,))
    with acting(db, ids.p_owner):
        with expect_error(db, "expired"):
            db.execute("select decide_approval(%s,'approved','dashboard')", (req,))


# --------------------------------------------------------------------------- revenue
def make_sale(db, ids, amount=100, internal=False):
    with acting(db, ids.p_A):
        cust = one(db, "insert into customers(agent_id,workspace_id,display_name,is_internal) values (%s,%s,'Acme',%s) returning id",
                   ids.agent_A, ids.ws_A, internal)
        sale = one(db, "insert into sales(agent_id,workspace_id,customer_id,description,currency,amount_original,fx_rate_to_usd,gross_amount_usd)"
                       " values (%s,%s,%s,'Power BI dashboard','SAR',%s,0.266667,%s) returning id",
                   ids.agent_A, ids.ws_A, cust, amount * D("3.75"), amount)
    return sale


def test_sale_counts_only_after_collection_and_verification(db, ids):
    sale = make_sale(db, ids)
    with acting(db, ids.p_A):
        assert one(db, "select collected_revenue_usd from agent_financial_summary") == 0
        with expect_error(db, "financial controller"):
            db.execute("update sales set verification_status='verified' where id=%s", (sale,))
        with expect_error(db, "financial controller"):
            db.execute("update sales set status='collected' where id=%s", (sale,))
        with expect_error(db, "only the payment webhook"):
            db.execute("select record_payment_collection(%s,'stripe','pi_1',100,3.20)", (sale,))
    with acting(db, ids.p_fc):
        with expect_error(db, "not collected"):
            db.execute("select verify_sale(%s, '{\"provider\":\"stripe\"}')", (sale,))
    with acting(db, ids.p_system):
        db.execute("select record_payment_collection(%s,'stripe','pi_1',100,3.20)", (sale,))
    with acting(db, ids.p_fc):
        db.execute("select verify_sale(%s, '{\"provider\":\"stripe\",\"charge\":\"pi_1\"}')", (sale,))
    with acting(db, ids.p_A):
        row = db.execute("select collected_revenue_usd, net_profit_usd, paying_customers from agent_financial_summary").fetchone()
        assert row == (D("100.00"), D("96.80"), 1)


def test_internal_transfer_is_not_revenue(db, ids):
    sale = make_sale(db, ids, internal=True)
    with acting(db, ids.p_system):
        db.execute("select record_payment_collection(%s,'stripe','pi_int',100,0)", (sale,))
    with acting(db, ids.p_fc):
        with expect_error(db, "internal transfers"):
            db.execute("select verify_sale(%s, '{\"x\":1}')", (sale,))


def test_agent_cannot_insert_verified_sale(db, ids):
    with acting(db, ids.p_A):
        with expect_error(db, "only record pending"):
            db.execute("insert into sales(agent_id,workspace_id,description,currency,amount_original,fx_rate_to_usd,"
                       "gross_amount_usd,status) values (%s,%s,'fake','USD',500,1,500,'collected')", (ids.agent_A, ids.ws_A))


def test_refund_reduces_profit_and_cannot_exceed_sale(db, ids):
    sale = make_sale(db, ids)
    with acting(db, ids.p_system):
        db.execute("select record_payment_collection(%s,'stripe','pi_2',100,0)", (sale,))
        db.execute("select verify_sale(%s, '{\"ok\":true}')", (sale,))
        db.execute("select record_refund(%s, 40, 'partial', 're_1')", (sale,))
        with expect_error(db, "exceeds sale"):
            db.execute("select record_refund(%s, 70, 'too much', 're_2')", (sale,))
    with acting(db, ids.p_A):
        assert db.execute("select refunds_usd, net_profit_usd from agent_financial_summary").fetchone() == (D("40.00"), D("60.00"))
        assert one(db, "select status from sales where id=%s", sale) == "partially_refunded"


def test_full_net_profit_formula(db, ids):
    sale = make_sale(db, ids, amount=200)
    cost = one(db, "insert into infrastructure_costs(challenge_id,vendor,description,period_start,period_end,amount_usd)"
                   " values (%s,'VPS','server','2026-12-01','2026-12-31',10.00) returning id", ids.challenge)
    with acting(db, ids.p_system):
        db.execute("select record_payment_collection(%s,'stripe','pi_3',200,6)", (sale,))
        db.execute("select verify_sale(%s, '{\"ok\":true}')", (sale,))
        r = one(db, "select reserve_budget(%s, 20, 'ads')", ids.agent_A)
        db.execute("select consume_reservation(%s, 20, 'acquisition', 'Meta', 'ads')", (r,))
        db.execute("select allocate_infrastructure_cost(%s)", (cost,))
        with expect_error(db, "already allocated"):
            db.execute("select allocate_infrastructure_cost(%s)", (cost,))
        db.execute("insert into model_usage(agent_id,route,provider,model_id,cost_usd,outcome,created_at)"
                   " values (%s,'worker','anthropic','claude-sonnet-5-5',1.234,'success', now() - interval '1 day')", (ids.agent_A,))
        day = one(db, "select (now() at time zone 'UTC')::date - 1")  # only completed UTC days are posted
        assert one(db, "select post_model_usage_to_ledger(%s, %s)", ids.agent_A, day) == D("1.23")
        db.execute("select post_model_usage_to_ledger(%s, %s)", (ids.agent_A, day))  # idempotent
    allocs = sorted(r[0] for r in db.execute("select amount_usd from infrastructure_cost_allocations"))
    assert allocs == [D("3.33"), D("3.33"), D("3.34")] and sum(allocs) == D("10.00")
    with acting(db, ids.p_A):
        s = db.execute("select collected_revenue_usd, operating_expenses_usd, acquisition_costs_usd,"
                       " infrastructure_allocation_usd, model_usage_usd, net_profit_usd from agent_financial_summary").fetchone()
        # 200 - 6 fee - 20 ads - 3.33 infra (agent A sorts first) - 1.23 model = 169.44
        assert s == (D("200.00"), D("6.00"), D("20.00"), D("3.33"), D("1.23"), D("169.44"))


def test_ledgers_are_append_only(db, ids):
    sale = make_sale(db, ids)
    with acting(db, ids.p_system):
        db.execute("select record_payment_collection(%s,'stripe','pi_4',100,0)", (sale,))
        db.execute("select verify_sale(%s, '{\"ok\":true}')", (sale,))
    for stmt in ["update profit_ledger set amount_usd=1000", "delete from profit_ledger",
                 "update budget_transactions set amount_usd=1000", "delete from audit_logs"]:
        with expect_error(db, "append-only"):
            db.execute(stmt)


# --------------------------------------------------------------------------- skills & knowledge
def test_skills_need_platform_verification(db, ids):
    skill = one(db, "insert into skills(code,name,category) values ('test.dax-basic','DAX basics','power_bi') returning id")
    with acting(db, ids.p_A):
        with expect_error(db, "capability evaluator"):
            db.execute("insert into skill_acquisitions(agent_id,workspace_id,skill_id,status,test_passed)"
                       " values (%s,%s,%s,'verified',true)", (ids.agent_A, ids.ws_A, skill))
        acq = one(db, "insert into skill_acquisitions(agent_id,workspace_id,skill_id,status) values (%s,%s,%s,'testing') returning id",
                  ids.agent_A, ids.ws_A, skill)
        with expect_error(db, "capability evaluator"):
            db.execute("update skill_acquisitions set test_passed=true where id=%s", (acq,))
        with expect_error(db, "capability evaluator"):
            db.execute("select record_skill_test(%s, true, 90, '{}')", (acq,))
    with acting(db, ids.p_system):
        db.execute("select record_skill_test(%s, true, 88, '{\"suite\":\"dax-basic\",\"passed\":9,\"total\":10}')", (acq,))
    assert one(db, "select status from skill_acquisitions where id=%s", acq) == "verified"


def test_shared_knowledge_governance(db, ids):
    with acting(db, ids.p_A):
        sk = one(db, "insert into shared_knowledge(challenge_id,contributed_by_agent,category,title,content)"
                     " values (%s,%s,'how_to','Gumroad payouts','How payouts work') returning id", ids.challenge, ids.agent_A)
        db.execute("update shared_knowledge set status='approved' where id=%s", (sk,))  # silently filtered by RLS
    assert one(db, "select status from shared_knowledge where id=%s", sk) == "proposed"
    with acting(db, ids.p_B):
        assert one(db, "select count(*) from shared_knowledge") == 0
    with acting(db, ids.p_M):
        db.execute("update shared_knowledge set status='approved', reviewed_by=%s, reviewed_at=now() where id=%s", (ids.p_M, sk))
    with acting(db, ids.p_B):
        assert one(db, "select count(*) from shared_knowledge") == 1


def test_opportunity_score_is_weighted(db, ids):
    with acting(db, ids.p_A):
        score = one(db, """insert into opportunities(agent_id,workspace_id,title,market,score_demand,score_willingness_to_pay,
                 score_competition,score_entry_barriers,score_startup_cost,score_time_to_revenue,score_margin,score_recurring,
                 score_scalability,score_skill_fit,score_legal_platform,score_risk)
                 values (%s,%s,'Excel templates','BOTH',10,10,10,10,10,10,10,10,10,10,10,10) returning total_score""",
                    ids.agent_A, ids.ws_A)
        assert score == D("100.0")
        with expect_error(db, "check constraint"):
            db.execute("""insert into opportunities(agent_id,workspace_id,title,market,score_demand,score_willingness_to_pay,
                 score_competition,score_entry_barriers,score_startup_cost,score_time_to_revenue,score_margin,score_recurring,
                 score_scalability,score_skill_fit,score_legal_platform,score_risk)
                 values (%s,%s,'bad','SA',11,0,0,0,0,0,0,0,0,0,0,0)""", (ids.agent_A, ids.ws_A))


def test_rls_enabled_on_every_table(db, ids):
    missing = [r[0] for r in db.execute(
        "select tablename from pg_tables where schemaname='public' and not rowsecurity")]
    assert missing == []


def test_unauthenticated_app_role_sees_nothing(db, ids):
    add_task(db, ids.agent_A, ids.ws_A)
    db.execute("set local role apc_app")
    assert one(db, "select count(*) from tasks") == 0
    assert one(db, "select count(*) from challenges") == 0
    db.execute("reset role")
    assert isinstance(psycopg.__version__, str)
