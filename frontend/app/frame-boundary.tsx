"use client";

import { useEffect, useState, type ReactNode } from "react";

export default function FrameBoundary({ children }: Readonly<{ children: ReactNode }>) {
  const [context, setContext] = useState<"opening" | "allowed" | "blocked">("opening");

  useEffect(() => {
    try {
      setContext(window.top === window.self ? "allowed" : "blocked");
    } catch {
      setContext("blocked");
    }
  }, []);

  if (context === "allowed") return children;

  return (
    <main>
      <p role="status">
        {context === "opening"
          ? "Opening workspace…"
          : "Open this workspace in its own tab to continue."}
      </p>
    </main>
  );
}
