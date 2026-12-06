// Proposed destination: tests/e2e/security_5_framing_guard.spec.ts.
import { expect, test, type Page } from "./fixtures";
import { startFramingAttacker } from "./framing-attacker";
import rawSample from "../../contracts/sample.json";

const API = process.env.ROUND_ROBIN_E2E_API_URL ?? "http://127.0.0.1:8000";
test.setTimeout(90_000);

test.beforeEach(async ({ page, request }) => {
  expect((await request.get(`${API}/health`)).ok(), "Use the existing owned, simulated API fixture").toBe(true);
  await page.route("**/*", route => {
    const host = new URL(route.request().url()).hostname;
    if (!["127.0.0.1", "localhost"].includes(host)) throw new Error("Framing check attempted an external request");
    return route.continue();
  });
});

async function topLevelSample(page: Page) {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Choose a workshop label system" })).toBeVisible();
  await page.getByRole("button", { name: "Inspect Option A · lower upfront cost calculation", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("1600.00");
  await page.keyboard.press("Escape");
}

test("top-level sample, saved comparison and disabled visual workspace remain usable", async ({ page, request }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await topLevelSample(page);
  const title = `Framing regression top-level ${crypto.randomUUID()}`;
  const created = await request.post(`${API}/api/meetings`, {
    data: { command_id: crypto.randomUUID(), brief: { ...rawSample.brief, title } },
  });
  expect(created.ok(), await created.text()).toBe(true);
  const saved = await created.json();
  try {
    await page.goto("/live");
    await expect(page.getByText(/^(Local service|Workspace) connected$/)).toBeVisible();
    await page.getByRole("button").filter({ hasText: title }).click();
    await expect(page.getByLabel("Comparison title", { exact: true })).toHaveValue(title);
    await page.getByLabel("Comparison title", { exact: true }).fill(`${title} edited`);
    await page.getByRole("button", { name: "Save draft", exact: true }).click();
    await expect(page.getByText("Saved revision 2", { exact: true })).toBeVisible();
    const persisted = await (await request.get(`${API}/api/meetings/${saved.id}`)).json();
    expect(persisted.title).toBe(`${title} edited`);

    await page.goto("/design");
    await expect(page.getByRole("heading", { name: "Keep the pixels, the critique and the choice together.", exact: true })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Visual work is disabled in this deployment.", exact: true })).toBeVisible();
    await page.getByRole("link", { name: "Open saved comparisons", exact: true }).click();
    await expect(page.getByText(/^(Local service|Workspace) connected$/)).toBeVisible();
    expect(errors).toEqual([]);
  } finally {
    await request.delete(`${API}/api/meetings/${saved.id}`, { data: { command_id: crypto.randomUUID() } });
  }
});

for (const path of ["/", "/live", "/design"]) {
  test(`unmanaged ${path} refuses a frame before workspace authority is requested`, async ({ page, baseURL }) => {
    expect(baseURL).toBeTruthy();
    // This also proves that the exact browser/build can hydrate a real workspace
    // before the negative check, so a broken or missing build cannot pass it.
    await topLevelSample(page);
    const target = new URL(path, baseURL).href;
    const uiOrigin = new URL(target).origin;
    const calls: string[] = [];
    page.on("request", request => {
      // Every API-origin request counts, including /auth/session and /health.
      if (new URL(request.url()).origin === new URL(API).origin) calls.push(`${request.method()} ${new URL(request.url()).pathname}`);
    });
    let transportedDocument = false;
    await page.route(`${uiOrigin}/**`, async route => {
      if (route.request().resourceType() !== "document") return route.continue();
      const response = await route.fetch();
      expect(response.status()).toBe(200);
      const headers = { ...response.headers() };
      delete headers["content-security-policy"];
      delete headers["x-frame-options"];
      transportedDocument = true;
      // The real document and its shipped bundles are retained. Only response
      // framing headers are omitted, as on an unmanaged static host.
      return route.fulfill({ response, headers });
    });
    const attacker = await startFramingAttacker(uiOrigin);
    try {
      await page.goto(attacker.url(target));
      await page.waitForLoadState("networkidle");
      expect(transportedDocument).toBe(true);
      await expect(page.getByRole("heading", { name: "Untrusted parent", exact: true })).toBeVisible();
      expect(new URL(page.url()).origin, "The child must fail closed within its frame").toBe(attacker.origin);
      const frame = page.frameLocator('iframe[name="workspace"]');
      await expect(frame.getByRole("status").filter({ hasText: "Open this workspace in its own tab to continue." })).toBeVisible();
      const workspace = path === "/design"
        ? frame.getByRole("heading", { name: "Keep the pixels, the critique and the choice together.", exact: true })
        : frame.getByRole("button", { name: path === "/" ? "Edit brief" : "New comparison", exact: true });
      await expect(workspace).toHaveCount(0);
      expect(calls, "A framed workspace must not mount auth, service reads or commands").toEqual([]);
    } finally { await attacker.close(); }
  });
}
