import Link from "next/link";
import { api, when } from "@/lib/api";
import type { ReportItem } from "@/lib/types";
import { Shell } from "../nav";

export const dynamic = "force-dynamic";

export default async function ReportsPage() {
  const reports = await api<ReportItem[]>("/v1/reports");
  return (
    <Shell title="التقارير">
      {reports.length === 0 && <p className="muted">لا توجد تقارير بعد. التقرير اليومي يصدر 8 مساءً بتوقيت الرياض بعد بدء التحدي.</p>}
      {reports.length > 0 && (
        <table>
          <thead><tr><th>التقرير</th><th>النوع</th><th>الفترة حتى</th></tr></thead>
          <tbody>
            {reports.map((r) => (
              <tr key={r.id}>
                <td><Link href={`/reports/${r.id}`}>{r.title}</Link></td>
                <td>{r.report_type}</td>
                <td>{when(r.period_end)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Shell>
  );
}
