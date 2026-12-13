import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = { title: "لوحة تحدي الربح بالذكاء الاصطناعي", robots: { index: false } };

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="ar" dir="rtl">
      <body>{children}</body>
    </html>
  );
}
