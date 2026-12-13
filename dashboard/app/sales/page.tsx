import { api, usd, when } from "@/lib/api";
import type { Sale } from "@/lib/types";
import { rejectSale, verifySale } from "../actions";
import { Shell } from "../nav";

export const dynamic = "force-dynamic";

export default async function SalesPage({ searchParams }: { searchParams: Promise<{ error?: string }> }) {
  const { error } = await searchParams;
  const sales = await api<Sale[]>("/v1/sales/unverified");
  return (
    <Shell title="مبيعات بانتظار الاعتماد">
      <p className="muted">لا تُحتسب أي عملية بيع في الأرباح أو النقاط قبل أن تتأكد منها في لوحة مزود الدفع وتعتمدها هنا.</p>
      {error && <p className="error">{error}</p>}
      {sales.length === 0 && <p className="muted">لا توجد مبيعات بانتظار الاعتماد.</p>}
      {sales.map((s) => (
        <div className="card" key={s.id}>
          <h2 style={{ marginTop: 0 }}>{s.agent_code} · {s.description}</h2>
          <dl>
            <dt>المبلغ</dt><dd>{usd(s.gross_amount_usd)} (رسوم {usd(s.fee_amount_usd)}){s.is_recurring && " · متكرر"}</dd>
            <dt>المبلغ الأصلي</dt><dd dir="ltr">{s.amount_original} {s.currency}</dd>
            <dt>مزود الدفع</dt><dd dir="ltr">{s.payment_provider ?? "—"} · {s.provider_payment_id ?? "—"}</dd>
            <dt>تاريخ التحصيل</dt><dd>{when(s.collected_at)}</dd>
          </dl>
          <form action={verifySale} className="actions">
            <input type="hidden" name="id" value={s.id} />
            <input type="text" name="reference" placeholder="مرجع التحقق من لوحة المزود" required minLength={3} />
            <button className="primary">اعتماد</button>
          </form>
          <form action={rejectSale} className="actions">
            <input type="hidden" name="id" value={s.id} />
            <input type="text" name="reason" placeholder="سبب الرفض" required minLength={5} />
            <button className="danger">رفض</button>
          </form>
        </div>
      ))}
    </Shell>
  );
}
