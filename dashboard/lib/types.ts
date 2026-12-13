export type Me = { id: string; display_name: string; roles: string[] };

export type AgentRow = {
  agent_id: string; code: string; name: string; status: string;
  gross_revenue_usd: string; collected_revenue_usd: string; refunds_usd: string;
  operating_expenses_usd: string; acquisition_costs_usd: string; infrastructure_allocation_usd: string;
  model_usage_usd: string; net_profit_usd: string; mrr_usd: string; budget_available_usd: string;
  paying_customers: number;
};
export type Score = { agent_id: string; rank: number | null; total_points: string; period_end: string };
export type Overview = { agents: AgentRow[]; latest_scores: Score[]; pending_approvals: number };

export type Approval = {
  id: string; agent_code: string; request_type: string; requested_resource: string;
  requested_permission_code: string | null; requested_duration: string | null;
  business_justification: string; current_limitation: string;
  expected_cost_usd: string; expected_benefit_usd: string | null; expected_benefit: string; expected_roi: string | null;
  alternatives: unknown[]; risk_level: number; risk_assessment: string;
  expected_implementation_time: string; rejection_consequences: string;
  status: string; decision_note: string | null; created_at: string; expires_at: string;
};

export type Sale = {
  id: string; agent_code: string; description: string; currency: string; amount_original: string;
  gross_amount_usd: string; fee_amount_usd: string; payment_provider: string | null;
  provider_payment_id: string | null; is_recurring: boolean; collected_at: string | null;
};

export type ReportItem = { id: string; report_type: string; title: string; period_end: string; created_at: string };
export type Report = ReportItem & { content_md: string };
