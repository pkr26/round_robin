import type { Metadata } from "next";
import "./globals.css";
import FrameBoundary from "./frame-boundary";

export const metadata: Metadata = {
  title: "Round Robin — A clearer next move",
  description:
    "An offline, fictional walkthrough of an evidence-led project comparison.",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body><FrameBoundary>{children}</FrameBoundary></body>
    </html>
  );
}
