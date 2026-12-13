import { notFound } from "next/navigation";
import { api, ApiError, when } from "@/lib/api";
import type { Report } from "@/lib/types";
import { Shell } from "../../nav";

export const dynamic = "force-dynamic";

export default async function ReportPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  if (!/^[0-9a-f-]{36}$/i.test(id)) notFound();
  let r: Report;
  try {
    r = await api<Report>(`/v1/reports/${id}`);
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) notFound();
    throw e;
  }
  return (
    <Shell title={r.title}>
      <p className="muted">{when(r.period_end)}</p>
      <div className="card"><pre className="report">{r.content_md}</pre></div>
    </Shell>
  );
}
