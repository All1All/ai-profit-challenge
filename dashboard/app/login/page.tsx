"use client";
import { useState } from "react";
import { createClient } from "@/lib/supabase/client";

export default function LoginPage() {
  const [email, setEmail] = useState("");
  const [state, setState] = useState<"idle" | "sending" | "sent" | "error">("idle");

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setState("sending");
    const { error } = await createClient().auth.signInWithOtp({
      email,
      // Only accounts the owner created in Supabase can sign in; no self sign-up.
      options: { shouldCreateUser: false, emailRedirectTo: `${window.location.origin}/auth/confirm` },
    });
    setState(error ? "error" : "sent");
  }

  return (
    <main className="login card">
      <h1>تسجيل الدخول</h1>
      {state === "sent" ? (
        <p>أرسلنا رابط الدخول إلى بريدك. افتحه من هذا الجهاز.</p>
      ) : (
        <form onSubmit={submit}>
          <label htmlFor="email">البريد الإلكتروني</label>
          <input id="email" type="email" required dir="ltr" value={email} onChange={(e) => setEmail(e.target.value)} />
          <div className="actions">
            <button className="primary" disabled={state === "sending"}>أرسل رابط الدخول</button>
          </div>
          {state === "error" && <p className="error">تعذر الإرسال. تأكد أن البريد مسجل في المشروع.</p>}
        </form>
      )}
    </main>
  );
}
