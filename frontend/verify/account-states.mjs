export const ACCOUNT_STATES = { "people-passwords": ["refused", "unreadable"], "account-form": ["none"], "account-form-saved": ["saved"], "account-form-refused": ["refused"], "browser-refused": ["refused"] };
const FORMS = { "account-form": "button:text-is('Add account')", "account-form-saved": "button[aria-label^='Edit avery.photos']", "account-form-refused": "button[aria-label^='Edit avery.photos']" };

export const withPasswords = (accounts, states) => accounts.map((account, index) => ({ ...account, google_password: states[index] ?? "none" }));

export async function prepareAccounts(ctx, base, states) {
  await ctx.route(`${base}/api/accounts`, async (route) => {
    const seeded = await (await ctx.request.get(`${base}/api/accounts`)).json();
    await route.fulfill({ json: { accounts: withPasswords(seeded.accounts, states) } });
  });
}

export const opensForm = (name) => name in FORMS;

export async function openForm(page, name, timeout = 10_000) {
  if (!opensForm(name)) return;
  await page.locator(FORMS[name]).first().click({ timeout });
  await page.locator("dialog[open], [role=dialog]").first().waitFor({ timeout });
}
