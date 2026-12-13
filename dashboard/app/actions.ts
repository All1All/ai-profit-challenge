"use server";
import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";
import { api, ApiError } from "@/lib/api";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function fail(page: string, e: unknown): never {
  const msg = e instanceof ApiError ? e.message : "تعذر تنفيذ الطلب";
  redirect(`${page}?error=${encodeURIComponent(msg.slice(0, 200))}`);
}

export async function decideApproval(form: FormData) {
  const id = String(form.get("id"));
  const decision = String(form.get("decision"));
  const note = String(form.get("note") ?? "").trim() || null;
  if (!UUID.test(id) || !["approved", "rejected", "needs_info"].includes(decision)) fail("/approvals", null);
  try {
    await api(`/v1/approvals/${id}/decision`, { method: "POST", body: { decision, note } });
  } catch (e) {
    fail("/approvals", e);
  }
  revalidatePath("/approvals");
  revalidatePath("/");
}

export async function verifySale(form: FormData) {
  const id = String(form.get("id"));
  const reference = String(form.get("reference") ?? "").trim();
  if (!UUID.test(id) || reference.length < 3) fail("/sales", new ApiError(400, "اكتب مرجع التحقق من لوحة مزود الدفع"));
  try {
    await api(`/v1/sales/${id}/verify`, {
      method: "POST",
      body: { evidence: { checked_in_provider_dashboard: true, reference, channel: "dashboard" } },
    });
  } catch (e) {
    fail("/sales", e);
  }
  revalidatePath("/sales");
  revalidatePath("/");
}

export async function rejectSale(form: FormData) {
  const id = String(form.get("id"));
  const reason = String(form.get("reason") ?? "").trim();
  if (!UUID.test(id) || reason.length < 5) fail("/sales", new ApiError(400, "سبب الرفض مطلوب (5 أحرف على الأقل)"));
  try {
    await api(`/v1/sales/${id}/reject`, { method: "POST", body: { reason } });
  } catch (e) {
    fail("/sales", e);
  }
  revalidatePath("/sales");
}
