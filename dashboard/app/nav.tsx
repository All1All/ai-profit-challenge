import Link from "next/link";

export function Shell({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <>
      <header>
        <strong>تحدي الربح</strong>
        <nav>
          <Link href="/">نظرة عامة</Link>
          <Link href="/approvals">الموافقات</Link>
          <Link href="/sales">اعتماد المبيعات</Link>
          <Link href="/reports">التقارير</Link>
        </nav>
        <form action="/auth/signout" method="post" style={{ marginInlineStart: "auto" }}>
          <button type="submit">خروج</button>
        </form>
      </header>
      <main>
        <h1>{title}</h1>
        {children}
      </main>
    </>
  );
}
