import { expect, test } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import RootLayout from "../app/layout";

test("workspace controls wait for the browser to establish an unframed context", () => {
  const markup = renderToStaticMarkup(
    <RootLayout><main><button type="button">Private workspace command</button></main></RootLayout>,
  );
  expect(markup).toContain('<html lang="en">');
  expect(markup).not.toContain("Private workspace command");
});
