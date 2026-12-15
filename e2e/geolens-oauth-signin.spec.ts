import { request as playwrightRequest } from "@playwright/test";
import { expect, getAuthToken, test } from "./helpers/session";

const BASE_URL = process.env.E2E_BASE_URL ?? "http://localhost:8080";
const PROVIDER_SLUG = `e2e-mock-github-${process.pid}`;
const ORIGINAL_SLUG = "e2e-existing-github";
const LOCAL_AUTHORIZE_URL = "http://localhost:9000/authorize";
const LOCAL_TOKEN_URL = "http://mock-oauth:9000/token";
const LOCAL_USERINFO_URL = "http://mock-oauth:9000/userinfo";
const email = process.env.MOCKATOO_TEST_EMAIL;
const password = process.env.MOCKATOO_TEST_PASSWORD;

test.describe("GitHub OAuth sign-in through a local provider", () => {
  test.use({ storageState: { cookies: [], origins: [] } });

  let providerId: string | undefined;
  let originalProvider: Record<string, unknown> | undefined;
  const headers = () => ({
    Authorization: `Bearer ${getAuthToken()}`,
    "Content-Type": "application/json",
  });

  test.beforeAll(async () => {
    const api = await playwrightRequest.newContext();
    const existing = await api.get(
      `${BASE_URL}/api/settings/oauth-providers/`,
      { headers: headers() },
    );
    expect(existing.ok()).toBeTruthy();
    const providers = (await existing.json()) as Array<
      Record<string, unknown> & { id: string; slug: string }
    >;
    originalProvider = providers.find(
      (provider) => provider.slug === ORIGINAL_SLUG,
    );
    if (!originalProvider) {
      const created = await api.post(
        `${BASE_URL}/api/settings/oauth-providers/`,
        {
          headers: headers(),
          data: {
            slug: ORIGINAL_SLUG,
            display_name: "GitHub",
            provider_type: "github",
            client_id: "preserved-client",
            client_secret: "preserved-secret",
            authorize_url: "https://github.com/login/oauth/authorize",
            token_url: "https://github.com/login/oauth/access_token",
            userinfo_url: "https://api.github.com/user",
            scopes: "read:user user:email",
          },
        },
      );
      expect(created.ok(), await created.text()).toBeTruthy();
      originalProvider = (await created.json()) as Record<string, unknown>;
    }
    const response = await api.post(
      `${BASE_URL}/api/settings/oauth-providers/`,
      {
        headers: headers(),
        data: {
          slug: PROVIDER_SLUG,
          display_name: "GitHub",
          provider_type: "github",
          client_id: process.env.MOCK_OAUTH_CLIENT_ID,
          client_secret: process.env.MOCK_OAUTH_CLIENT_SECRET,
          authorize_url: LOCAL_AUTHORIZE_URL,
          token_url: LOCAL_TOKEN_URL,
          userinfo_url: LOCAL_USERINFO_URL,
          scopes: "read:user user:email",
        },
      },
    );
    expect(response.ok(), await response.text()).toBeTruthy();
    providerId = ((await response.json()) as { id: string }).id;
    await api.dispose();
  });

  test.afterAll(async () => {
    if (!providerId) return;
    const api = await playwrightRequest.newContext();
    const response = await api.delete(
      `${BASE_URL}/api/settings/oauth-providers/${providerId}`,
      { headers: headers() },
    );
    expect(response.ok(), await response.text()).toBeTruthy();
    await api.dispose();
  });

  test("clicking the mock GitHub sign-in reaches the local provider", async ({
    page,
  }) => {
    const externalRequests: string[] = [];
    page.on("request", (request) => {
      const url = new URL(request.url());
      if (
        url.origin !== new URL(BASE_URL).origin &&
        url.origin !== "http://localhost:9000"
      )
        externalRequests.push(request.url());
    });
    await page.goto("/login");
    await page.getByTestId(`oauth-provider-${PROVIDER_SLUG}`).click();
    await expect(page).toHaveURL(/localhost:9000/);
    expect(externalRequests).toEqual([]);
    await expect(page.locator('input[name="email"]')).toBeVisible();
  });

  test("signs in through the test provider without changing an existing GitHub provider", async ({
    page,
  }) => {
    test.skip(
      !email || !password,
      "MOCKATOO_TEST_EMAIL and MOCKATOO_TEST_PASSWORD are not set",
    );
    await page.goto("/login");
    await page.getByTestId(`oauth-provider-${PROVIDER_SLUG}`).click();
    await expect(page).toHaveURL(/localhost:9000/);
    await page.locator('input[name="email"]').fill(email as string);
    await page.locator('input[name="password"]').fill(password as string);
    await page.getByRole("button", { name: "Continue" }).click();
    await page.waitForURL((url) => url.origin === new URL(BASE_URL).origin);
    await expect(page).toHaveURL((url) => url.origin === new URL(BASE_URL).origin);
    const api = await playwrightRequest.newContext();
    const response = await api.get(
      `${BASE_URL}/api/settings/oauth-providers/`,
      { headers: headers() },
    );
    expect(response.ok()).toBeTruthy();
    const preserved = (
      (await response.json()) as Array<Record<string, unknown>>
    ).find((provider) => provider.slug === ORIGINAL_SLUG);
    expect(preserved).toEqual(originalProvider);
    await api.dispose();
  });
});
