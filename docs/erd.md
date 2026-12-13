# مخطط الكيانات والعلاقات (ERD)

مبسّط للقراءة؛ التعريف الكامل في `db/migrations/`. كل جدول خاص بوكيل يحمل `(agent_id, workspace_id)` بمفتاح أجنبي مركب إلى `agents`.

```mermaid
erDiagram
  challenges ||--o{ workspaces : has
  challenges ||--o{ agents : has
  workspaces ||--|| agents : isolates
  agents ||--|| agent_profiles : has
  agents ||--o| principals : "acts as"
  principals ||--o{ principal_roles : has
  roles ||--o{ principal_roles : grants
  agents ||--o{ agent_permissions : holds
  approval_requests ||--o{ agent_permissions : grants
  agents ||--o{ approval_requests : submits
  approval_requests ||--o{ approval_decisions : records

  agents ||--o{ opportunities : discovers
  opportunities ||--o{ market_research : "evidenced by"
  opportunities ||--o{ projects : becomes
  projects ||--o{ tasks : contains
  projects ||--o{ experiments : runs
  agents ||--o{ agent_memory : remembers
  skills ||--o{ skill_acquisitions : "acquired via"
  agents ||--o{ skill_acquisitions : learns
  tools ||--o{ tool_requests : requested
  challenges ||--o{ shared_knowledge : governs

  agents ||--|| budgets : owns
  budgets ||--o{ budget_transactions : ledger
  budgets ||--o{ budget_reservations : holds
  budget_reservations ||--o| expenses : "consumed into"
  agents ||--o{ customers : serves
  customers ||--o{ sales : buys
  sales ||--o{ refunds : may_have
  infrastructure_costs ||--o{ infrastructure_cost_allocations : split
  agents ||--o{ profit_ledger : "verified P&L"
  agents ||--o{ model_usage : consumes
  agents ||--o{ evaluations : scored
  challenges ||--o{ reports : produces
  audit_logs }o--|| principals : "actor"
```

## مجموعات الجداول (35)
- **الهوية والوصول:** challenges, workspaces, agents, agent_profiles, principals, roles, principal_roles, agent_permissions
- **الموافقات:** approval_requests, approval_decisions
- **العمل والذكاء:** opportunities, market_research, projects, tasks, experiments, skills, skill_acquisitions, tools, tool_requests, agent_memory, shared_knowledge
- **المالية:** budgets, budget_transactions, budget_reservations, customers, sales, refunds, expenses, infrastructure_costs, infrastructure_cost_allocations, profit_ledger, model_usage
- **الحوكمة:** evaluations, reports, audit_logs
- **عرض:** agent_financial_summary (security_invoker)
