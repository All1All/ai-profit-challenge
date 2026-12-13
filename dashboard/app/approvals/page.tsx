import { api, usd, when } from "@/lib/api";
import type { Approval } from "@/lib/types";
import { decideApproval } from "../actions";
import { Shell } from "../nav";

export const dynamic = "force-dynamic";

const TYPES: Record<string, string> = {
  budget_increase: "زيادة ميزانية", paid_subscription: "اشتراك مدفوع", credential_access: "وصول لبيانات اعتماد",
  financial_commitment: "التزام مالي", contract: "عقد", high_risk_action: "إجراء عالي الخطورة",
  production_change: "تغيير في الإنتاج", policy_exception: "استثناء من سياسة", tool: "أداة", skill: "مهارة",
  permission: "صلاحية", revenue_reinvestment: "إعادة استثمار فوق 50%",
};

export default async function ApprovalsPage({ searchParams }: { searchParams: Promise<{ error?: string }> }) {
  const { error } = await searchParams;
  const items = await api<Approval[]>("/v1/approvals?status=pending");
  return (
    <Shell title="الموافقات المعلقة">
      {error && <p className="error">{error}</p>}
      {items.length === 0 && <p className="muted">لا توجد طلبات بانتظارك.</p>}
      {items.map((r) => (
        <div className="card" key={r.id}>
          <h2 style={{ marginTop: 0 }}>{r.agent_code} · {TYPES[r.request_type] ?? r.request_type}: {r.requested_resource}</h2>
          <dl>
            <dt>المبرر</dt><dd>{r.business_justification}</dd>
            <dt>القيد الحالي</dt><dd>{r.current_limitation}</dd>
            <dt>التكلفة المتوقعة</dt><dd>{usd(r.expected_cost_usd)}</dd>
            <dt>الفائدة المتوقعة</dt><dd>{r.expected_benefit}{r.expected_benefit_usd && ` (${usd(r.expected_benefit_usd)})`}</dd>
            {r.expected_roi && <><dt>العائد على الاستثمار</dt><dd>{Math.round(Number(r.expected_roi) * 100)}%</dd></>}
            <dt>البدائل</dt><dd>{(r.alternatives as unknown[]).map(String).join("، ") || "—"}</dd>
            <dt>المخاطرة</dt><dd>{r.risk_level}/5 · {r.risk_assessment}</dd>
            <dt>مدة التنفيذ</dt><dd>{r.expected_implementation_time}</dd>
            <dt>أثر الرفض</dt><dd>{r.rejection_consequences}</dd>
            {r.requested_permission_code && <><dt>الصلاحية</dt><dd dir="ltr">{r.requested_permission_code}{r.requested_duration && ` · ${r.requested_duration}`}</dd></>}
            <dt>ينتهي</dt><dd>{when(r.expires_at)}</dd>
          </dl>
          <form action={decideApproval}>
            <input type="hidden" name="id" value={r.id} />
            <div className="actions">
              <input type="text" name="note" placeholder="ملاحظة (اختيارية)" maxLength={2000} />
              <button className="primary" name="decision" value="approved">موافقة</button>
              <button name="decision" value="needs_info">اطلب معلومات</button>
              <button className="danger" name="decision" value="rejected">رفض</button>
            </div>
          </form>
        </div>
      ))}
    </Shell>
  );
}
