// Proposed destination: tests/e2e/security_5_frame_headers.spec.ts.
// The native coverage fixture requires hydrated JS counters; this separate
// transport-only witness intentionally uses Playwright's JS-disabled fixture.
import { expect, test } from "@playwright/test";
import { startFramingAttacker } from "./framing-attacker";

test.use({ javaScriptEnabled: false });

function expectFramingHeaders(headers: Record<string, string>) {
  expect(headers["x-frame-options"]?.trim().toLowerCase()).toBe("deny");
  const policies = (headers["content-security-policy"] ?? "").split(",");
  expect(policies.some(policy => {
    const directive = policy.split(";").map(value => value.trim().toLowerCase().split(/\s+/))
      .find(value => value[0] === "frame-ancestors");
    // The first instance of a duplicated directive is the effective one.
    return directive?.join(" ") === "frame-ancestors 'none'";
  })).toBe(true);
}

for (const path of ["/", "/live", "/design"]) {
  test(`${path} denies an actual cross-origin frame without JavaScript`, async ({ page, request, baseURL }) => {
    expect(baseURL, "Run once against next dev and once against the managed export server").toBeTruthy();
    const target = new URL(path, baseURL).href;
    const uiOrigin = new URL(target).origin;
    // Both ordinary browser navigation and HEAD must carry both protections.
    const direct = await request.get(target);
    expect(direct.status()).toBe(200);
    expectFramingHeaders(direct.headers());
    const head = await request.head(target);
    expectFramingHeaders(head.headers());
    expect(await head.body()).toHaveLength(0);

    const attacker = await startFramingAttacker(uiOrigin);
    try {
      expect(attacker.origin).not.toBe(uiOrigin);
      const framedResponse = page.waitForResponse(response =>
        response.request().isNavigationRequest() && response.url() === target,
      );
      await page.goto(attacker.url(target));
      const response = await framedResponse;
      // A real 200 response rules out a dead UI or an LNA navigation failure.
      expect(response.status()).toBe(200);
      expectFramingHeaders(await response.allHeaders());
      await expect(page.getByRole("heading", { name: "Untrusted parent", exact: true })).toBeVisible();
      const frame = page.frameLocator('iframe[name="workspace"]');
      const workspace = path === "/design"
        ? frame.getByRole("heading", { name: "Keep the pixels, the critique and the choice together.", exact: true })
        : frame.getByRole("button", { name: path === "/" ? "Edit brief" : "New comparison", exact: true });
      await expect(workspace).toHaveCount(0);
      expect(new URL(page.url()).origin).toBe(attacker.origin);
    } finally { await attacker.close(); }
  });
}
