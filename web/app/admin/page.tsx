import type { Metadata } from "next";
import AdminConsole from "@/components/admin/AdminConsole";

export const metadata: Metadata = { title: "维护后台 · 中国行政区划", robots: { index: false, follow: false } };

export default function AdminPage() {
  return <AdminConsole />;
}
