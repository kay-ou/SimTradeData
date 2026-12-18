import { test, expect } from '@playwright/test';

const languageSelector = 'Language / Sprache / 语言';

async function mockData(page) {
  await page.route('**/api/recommendation?**', route => {
    const query = new URL(route.request().url()).searchParams;
    return route.fulfill({ json: {
      request: { market: query.get('market') || 'cn', dataset: 'daily', mode: 'auto',
        start_date: '2015-01-01', end_date: '2026-11-20', symbols: [] },
      work_pending: true, scope_start: '2015-01-01', scope_end: '2026-11-20',
      update_summary: { pending_units: 1, quality_issues: 0 },
    } });
  });
  await page.route('**/api/overview?**', route => route.fulfill({ json: {
    calendar_available: true, datasets: [],
  } }));
  await page.route('**/api/jobs', route => route.request().method() === 'GET'
    ? route.fulfill({ json: { jobs: [] } }) : route.fallback());
}

for (const market of ['cn', 'us', 'de', 'tw', 'hk']) {
  test(`selected ${market} market reaches download and export controls`, async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem('simtradedata.language', 'en'));
    await mockData(page);
    let received;
    await page.route('**/api/plans', async route => {
      received = route.request().postDataJSON();
      await route.fulfill({ json: { plan_id: 'market-plan', work_pending: true, request: received } });
    });
    await page.route('**/api/jobs', route => route.request().method() === 'POST'
      ? route.fulfill({ json: { id: 'market-job', status: 'running', request: received, logs: [] } })
      : route.fulfill({ json: { jobs: [] } }));
    await page.goto('/');
    await page.getByLabel('Data market', { exact: true }).selectOption(market);
    await expect(page.getByLabel('Export market', { exact: true })).toHaveValue(market);
    await expect(page.getByRole('button', { name: 'Update backtesting data', exact: true })).toBeEnabled();
    await page.getByRole('button', { name: 'Update backtesting data', exact: true }).click();
    await expect.poll(() => received && (received.market || 'cn')).toBe(market);
    expect(received.dataset).toBe('daily');
  });
}

for (const language of ['zh-TW', 'zh-HK']) {
  test(`${language} switches and persists without losing market`, async ({ page }) => {
    await page.addInitScript(() => {
      if (!localStorage.getItem('simtradedata.language')) localStorage.setItem('simtradedata.language', 'en');
    });
    await mockData(page);
    await page.goto('/');
    await page.getByLabel('Data market', { exact: true }).selectOption('tw');
    await page.getByLabel(languageSelector).selectOption(language);
    await expect(page.locator('html')).toHaveAttribute('lang', language);
    await expect(page.getByRole('heading', { name: '準備回測數據', exact: true })).toBeVisible();
    await expect(page.getByLabel('數據市場', { exact: true })).toHaveValue('tw');
    await expect(page.getByLabel('導出市場', { exact: true })).toHaveValue('tw');
    await page.reload();
    await expect(page.getByLabel(languageSelector)).toHaveValue(language);
    await expect(page).toHaveTitle('SimTradeData · 數據管理');
    await page.setViewportSize({ width: 390, height: 844 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });

  test(`${language} browser locale is detected`, async ({ browser }) => {
    const context = await browser.newContext({ locale: language });
    const page = await context.newPage();
    await mockData(page);
    await page.goto('http://127.0.0.1:18765/');
    await expect(page.getByLabel(languageSelector)).toHaveValue(language);
    await context.close();
  });
}
