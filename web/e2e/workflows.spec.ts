import { test, expect, Page } from "@playwright/test";
const password = "synthetic browser owner password";

test("a stalled sign-in reports a timeout and permits retry", async ({ page }) => {
  await page.clock.install();
  await page.route("**/api/v1/auth/session", route => route.fulfill({ status: 401 }));
  await page.route("**/api/v1/auth/login", () => {});
  await page.goto("/");
  await page.getByLabel("Username", { exact: true }).fill("owner");
  await page.getByLabel("Password", { exact: true }).fill(password);
  const submit = page.getByRole("button", { name: "Sign in", exact: true });
  await submit.click();
  await expect(page.getByRole("button", { name: "Please wait…" })).toBeDisabled();
  await page.clock.fastForward(9000);
  await expect(page.getByRole("status")).toHaveText("The server is taking longer than usual to sign you in.");
  await page.clock.fastForward(82000);
  await expect(page.getByText("Sign-in took too long. Please try again.")).toBeVisible();
  await expect(submit).toBeEnabled();
});

async function login(page: Page, username = "owner", secret = password) {
  await page.goto("/");
  await page.getByLabel("Username", { exact: true }).fill(username);
  await page.getByLabel("Password", { exact: true }).fill(secret);
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Market Explorer", exact: true }),
  ).toBeVisible();
  const saved = await (await page.request.get("/api/v1/me/preferences")).json();
  if (saved.revision > 0) {
    const session = await (await page.request.get("/api/v1/auth/session")).json();
    const reset = await page.request.post("/api/v1/me/preferences/reset", {headers:{"X-CSRF-Token":session.csrf_token},data:{schema_version:1,expected_revision:saved.revision}});
    expect(reset.status()).toBe(200);
    await page.goto("/");
    await expect(page.getByRole("heading",{name:"Market Explorer",exact:true})).toBeVisible();
  }
}

test("private Explorer, history, listings, Deal Finder and browser reload use real APIs", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  expect((await page.request.get("/api/v1/markets")).status()).toBe(401);
  await login(page);
  await expect(
    page.getByText(
      "Synthetic fixture data · not live Auction House observations.",
    ),
  ).toBeVisible();
  await page.getByLabel("Search items",{exact:true}).fill("arcane");
  await page.getByRole("button",{name:"Search",exact:true}).click();
  await page.getByRole("link",{name:"Research Synthetic Arcane Crystal",exact:true}).click();

  await expect(page.getByRole("heading",{name:"Synthetic Arcane Crystal",exact:true})).toBeVisible();
  await page.locator(".chart-viewport").first().scrollIntoViewIfNeeded();
  await expect(
    page.getByRole("img", { name: "Observed asking-price history" }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Show auction IDs and bids", exact: true })
    .click();
  await expect(
    page.getByRole("cell", { name: "9007199254740993", exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "60D", exact: true }).click();
  await Promise.all([
    page.waitForResponse(
      (response) =>
        response.url().includes("/history?days=365") &&
        response.status() === 200,
    ),
    page.getByRole("button", { name: "1Y", exact: true }).click(),
  ]);
  await page.locator(".chart-viewport").first().scrollIntoViewIfNeeded();
  await expect(
    page.getByRole("img", { name: "Observed asking-price history" }),
  ).toBeVisible();
  await expect(page.getByLabel("Comparison market")).toHaveCount(0);
  await page.getByRole("button", { name: "Deal Finder", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "1 opportunity", exact: true }),
  ).toBeVisible();
  await page.getByLabel("Maximum spend (gold)").fill("0.01");
  await page
    .getByRole("button", { name: "Apply filters", exact: true })
    .click();
  await expect(
    page.getByText("No listings match these filters", { exact: false }),
  ).toBeVisible();
  await page.getByLabel("Maximum spend (gold)").fill("500");
  await page
    .getByRole("button", { name: "Apply filters", exact: true })
    .click();
  await page.getByRole("tab", { name: "Supply changes", exact: true }).click();
  await expect(
    page.getByText("-50%", { exact: true }),
  ).toBeVisible();
  await page.getByRole("tab", { name: "Price changes", exact: true }).click();
  await expect(
    page.getByText("Current ask / unit", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("combobox", { name: "Evidence", exact: true })
    .selectOption("moderate");
  await page
    .getByRole("button", { name: "Apply filters", exact: true })
    .click();
  await expect(
    page.getByText("No changes match these filters", { exact: false }),
  ).toBeVisible();
  await page
    .getByRole("combobox", { name: "Evidence", exact: true })
    .selectOption("limited");
  await page
    .getByRole("button", { name: "Apply filters", exact: true })
    .click();
  await expect(
    page.getByText("Current ask / unit", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("link", { name: "Inspect item ↗", exact: true })
    .click();
  await expect(
    page.getByRole("heading", {
      name: "Synthetic Arcane Crystal",
      exact: true,
    }),
  ).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading",{name:"Synthetic Arcane Crystal",exact:true})).toBeVisible();
  await page
    .getByRole("button", { name: "Administration", exact: true })
    .click();
  await page.getByRole("link",{name:"Invitations",exact:true}).click();
  await page
    .getByRole("button", { name: "Create invitation", exact: true })
    .click();
  await expect(page.getByLabel("New invitation link")).toHaveValue(/invite=/);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  expect(errors).toEqual([]);
});

test("invitation acceptance, member permissions, device sync/revocation and password change", async ({
  page,
}) => {
  await login(page);
  await page
    .getByRole("button", { name: "Administration", exact: true })
    .click();
  await page.getByRole("link",{name:"Invitations",exact:true}).click();
  await page
    .getByRole("button", { name: "Create invitation", exact: true })
    .click();
  const invitation = await page.getByLabel("New invitation link").inputValue();
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await page.goto(invitation);
  await expect(
    page.getByRole("heading", { name: "Join the ledger", exact: true }),
  ).toBeVisible();
  await page.getByLabel("Username", { exact: true }).fill("browser_friend");
  await page
    .getByLabel("Password", { exact: true })
    .fill("synthetic friend password");
  await page
    .getByRole("button", { name: "Create account", exact: true })
    .click();
  await expect(
    page.getByText("Account created. Sign in with your new credentials."),
  ).toBeVisible();
  await page
    .getByLabel("Password", { exact: true })
    .fill("synthetic friend password");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Market Explorer", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Administration", exact: true }),
  ).toHaveCount(0);
  expect((await page.request.get("/api/v1/admin/users")).status()).toBe(403);
  await page
    .getByRole("button", { name: "Account & devices", exact: true })
    .click();
  await page.locator('.legacy-device-access > summary').click();
  await page.getByLabel("Device name").fill("Browser Windows fixture");
  await page
    .getByRole("button", { name: "Create device token", exact: true })
    .click();
  const token = await page
    .getByLabel("New device token", { exact: true })
    .inputValue();
  expect(
    (
      await page.request.get("/api/v1/sync/markets/1", {
        headers: { authorization: `Bearer ${token}` },
      })
    ).status(),
  ).toBe(200);
  await page.getByRole("button", { name: "Revoke", exact: true }).click();
  await expect(
    page.getByRole("cell", { name: "Revoked", exact: true }),
  ).toBeVisible();
  expect(
    (
      await page.request.get("/api/v1/sync/markets/1", {
        headers: { authorization: `Bearer ${token}` },
      })
    ).status(),
  ).toBe(401);
  await page.locator('#account-security > summary').click();
  await page
    .getByLabel("Current password", { exact: true })
    .fill("synthetic friend password");
  await page
    .getByLabel("New password", { exact: true })
    .fill("synthetic changed password");
  await page
    .getByRole("button", { name: "Change password and sign out", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Welcome back", exact: true }),
  ).toBeVisible();
  await login(page, "browser_friend", "synthetic changed password");
});

test("administrator roles, disabled mappings, schedules, storage and security events", async ({
  page,
}) => {
  await login(page);
  await page
    .getByRole("button", { name: "Administration", exact: true })
    .click();
  await page
    .getByRole("link", { name: "Members", exact: true })
    .click();
  await page
    .getByLabel("Role for member_fixture", { exact: true })
    .selectOption("admin");
  await expect(
    page.getByText("Member role updated.", { exact: true }),
  ).toBeVisible();
  await page
    .getByLabel("Role for member_fixture", { exact: true })
    .selectOption("member");
  await expect(
    page.getByLabel("Role for member_fixture", { exact: true }),
  ).toHaveValue("member");
  await page
    .getByRole("link", { name: "Markets & schedules", exact: true })
    .click();
  await page.getByText("Add a market",{exact:true}).click();
  await expect(page.getByLabel("Region", { exact: true })).toHaveValue("us");
  await expect(page.getByLabel("Ruleset", { exact: true })).toHaveValue(
    "Normal",
  );
  await expect(
    page.getByLabel("Faction / auction house", { exact: true }),
  ).toHaveValue("Horde");
  await expect(
    page.getByRole("button", { name: "Add disabled market", exact: true }),
  ).toBeDisabled();
  await expect(
    page.getByText("This market still needs identity verification before it can be added.", {
      exact: false,
    }),
  ).toBeVisible();
  const marketTable = page.getByRole("table", { name: "market schedules", exact: true });
  await marketTable.getByRole("row").filter({hasText:"Synthetic Alliance"}).getByRole("button",{name:/Show details/}).click();
  await marketTable.getByText("Edit collection schedule",{exact:true}).click();
  const schedule = marketTable.locator("form.schedule");
  await expect(schedule.getByRole("checkbox")).toBeDisabled();
  await schedule.getByLabel("Interval (minutes)", { exact: true }).fill("60");
  await Promise.all([
    page.waitForResponse(
      (r) =>
        r.url().includes("/schedule") &&
        r.request().method() === "PATCH" &&
        r.status() === 200,
    ),
    schedule
      .getByRole("button", { name: "Save schedule", exact: true })
      .click(),
  ]);
  await page
    .getByRole("link", { name: "Storage & Backups", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Storage & Backups", exact: true }),
  ).toBeVisible();
  const growth=page.getByRole('region',{name:'Database Growth',exact:true});
  await expect(growth.getByText('Selected period change',{exact:true}).locator('..')).toContainText('+1.0 MiB');
  await expect(growth.getByRole('combobox',{name:'Measurement range'})).toContainText('All available (1.0 days)');
  await page.getByRole('navigation',{name:'Storage & Backups pages'}).getByRole('link',{name:'Maintenance',exact:true}).click();
  await page.getByText('Advanced database & legacy diagnostics',{exact:true}).click();
  await page.getByText('Recorded storage measurements',{exact:true}).click();
  await expect(
    page.getByRole("cell", { name: "11.0 MiB", exact: true }),
  ).toBeVisible();
  await page.getByRole('button',{name:'Edit Retention Policy',exact:true}).click();
  const retention=page.getByRole('dialog',{name:'Edit Retention Policy',exact:true});
  await expect(retention.getByRole('heading',{name:'Historical retention policy',exact:true})).toBeVisible();
  await retention
    .getByRole("button", { name: "Preview retention impact", exact: true })
    .click();
  await expect(
    retention.getByRole("table", { name: "retention preview", exact: true }),
  ).toBeVisible();
  await expect(
    retention.getByRole("button", { name: "Apply confirmed batch", exact: true }),
  ).toBeDisabled();
  await retention.getByRole('button',{name:'Close retention policy',exact:true}).click();
  await page.getByRole("link", { name: "Security events", exact: true }).click();
  await expect(
    page
      .getByRole("cell", { name: "market schedule updated", exact: true })
      .first(),
  ).toBeVisible();
});
