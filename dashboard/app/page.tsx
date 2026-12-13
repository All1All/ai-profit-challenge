import { api, usd, when, ApiError } from "@/lib/api";
import type { Me, Overview } from "@/lib/types";
import { Shell } from "./nav";

export const dynamic = "force-dynamic";

export default async function OverviewPage() {
  let me: Me, ov: Overview;
  try {
    [me, ov] = await Promise.all([api<Me>("/v1/me"), api<Overview>("/v1/overview")]);
  } catch (e) {
    const msg = e instanceof ApiError && e.status === 401
      ? "حسابك غير مربوط بعد بصلاحية في المنصة. اطلب ربطه ثم أعد المحاولة."
      : "تعذر الوصول إلى واجهة التحكم.";
    return <Shell title="نظرة عامة"><p className="error">{msg}</p></Shell>;
  }
  const scores = new Map(ov.latest_scores.map((s) => [s.agent_id, s]));
  const total = (k: keyof Overview["agents"][number]) => ov.agents.reduce((a, r) => a + Number(r[k] ?? 0), 0);

  return (
    <Shell title="نظرة عامة">
      <p className="muted">مرحباً {me.display_name} ({me.roles.join("، ")})</p>
      <div className="tiles">
        <div className="tile"><div className="label">صافي الربح الموثق (المجموع)</div><div className="value">{usd(total("net_profit_usd"))}</div></div>
        <div className="tile"><div className="label">الإيراد المحصل</div><div className="value">{usd(total("collected_revenue_usd"))}</div></div>
        <div className="tile"><div className="label">الرصيد المتاح للوكلاء</div><div className="value">{usd(total("budget_available_usd"))}</div></div>
        <div className="tile"><div className="label">موافقات بانتظارك</div><div className="value">{ov.pending_approvals}</div></div>
      </div>

      <h2>الوكلاء</h2>
      <table>
        <thead>
          <tr>
            <th>الوكيل</th><th>الحالة</th><th>الترتيب</th><th>النقاط</th><th>صافي الربح</th><th>الإيراد</th>
            <th>تكلفة النماذج</th><th>الإيراد الشهري المتكرر</th><th>العملاء</th><th>الرصيد المتاح</th>
          </tr>
        </thead>
        <tbody>
          {ov.agents.map((a) => {
            const s = scores.get(a.agent_id);
            const net = Number(a.net_profit_usd);
            return (
              <tr key={a.agent_id}>
                <td>{a.code} · {a.name}</td>
                <td><span className="pill">{a.status}</span></td>
                <td className="num">{s?.rank ?? "—"}</td>
                <td className="num">{s ? Number(s.total_points).toFixed(1) : "—"}</td>
                <td className={`num ${net < 0 ? "neg" : net > 0 ? "pos" : ""}`}>{usd(a.net_profit_usd)}</td>
                <td className="num">{usd(a.collected_revenue_usd)}</td>
                <td className="num">{usd(a.model_usage_usd)}</td>
                <td className="num">{usd(a.mrr_usd)}</td>
                <td className="num">{a.paying_customers}</td>
                <td className="num">{usd(a.budget_available_usd)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {ov.latest_scores[0] && <p className="muted">آخر تقييم: {when(ov.latest_scores[0].period_end)}</p>}
    </Shell>
  );
}
