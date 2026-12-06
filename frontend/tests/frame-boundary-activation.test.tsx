import { useEffect } from "react";
import { render, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import FrameBoundary from "../app/frame-boundary";

function WorkspaceProbe({ onMount }: { onMount: () => void }) {
  useEffect(() => { onMount(); }, [onMount]);
  return <button type="button">Private workspace command</button>;
}

test("a top-level workspace can mount and activate its children", () => {
  const onMount = vi.fn();
  render(<FrameBoundary><WorkspaceProbe onMount={onMount} /></FrameBoundary>);
  expect(screen.getByRole("button", { name: "Private workspace command" })).toBeVisible();
  expect(onMount).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

test.each(["framed", "unreadable"] as const)("a %s context never mounts workspace children", context => {
  const browserWindow = window;
  vi.stubGlobal("window", new Proxy(browserWindow, {
    get(target, key) {
      if (key === "top") {
        if (context === "unreadable") throw new Error("Ancestor window is unavailable");
        return {};
      }
      return Reflect.get(target, key, target);
    },
  }));
  const onMount = vi.fn();
  render(<FrameBoundary><WorkspaceProbe onMount={onMount} /></FrameBoundary>);
  expect(screen.getByRole("status")).toHaveTextContent("Open this workspace in its own tab to continue.");
  expect(screen.queryByRole("button", { name: "Private workspace command" })).not.toBeInTheDocument();
  expect(onMount).not.toHaveBeenCalled();
  expect(fetch).not.toHaveBeenCalled();
});
