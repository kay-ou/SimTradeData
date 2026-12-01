import { test, expect } from '@playwright/test';

test('ETF supplementary stage and results remain visible across languages and mobile', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('simtradedata.language', 'zh'));
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  const job = {
    id: 'etf-supplement', status: 'running', stage: 'etf_research', message: 'ETF补充数据 2/6：513100.SS',
    started_at: '2026-11-28T12:00:00Z', completed: 2, total: 6, logs: [], before: [], after: null,
    request: { dataset: 'daily', mode: 'auto', start_date: '2026-11-18', end_date: '2026-11-20', symbols: [] },
  };
  await page.route('**/api/jobs', route => route.fulfill({ json: { jobs: [job] } }));
  await page.goto('/');
  await expect(page).toHaveTitle('SimTradeData · 数据管理');
  await expect(page.getByRole('heading', { name: '准备回测数据' })).toBeVisible();
  await expect(page.locator('.live-progress')).toContainText('更新ETF补充资料');
  const selector = page.getByLabel('Language / Sprache / 语言');
  await selector.selectOption('en');
  await expect(page.locator('.live-progress')).toContainText('Updating ETF supplementary data');
  await expect(page.locator('.live-progress')).toContainText('ETF supplementary data 2/6: 513100.SS');
  job.message = '汇率公布归档 50/700';
  await expect(page.locator('.live-progress')).toContainText('H10 release archives 50/700');
  job.status = 'failed';
  job.result = { written: 10, failed_units: [{ unit: '513100.SS', detail: 'Source unavailable' }],
    etf_research: { written: 1200, skipped: 5, etfs: 1, failed_units: [{ unit: '513100.SS', detail: 'Source unavailable' }] } };
  await expect(page.getByRole('group', { name: 'ETF supplementary update result' })).toContainText('1,200 records written/refreshed, 5 current units skipped, 1 units failed');
  await selector.selectOption('zh');
  await expect(page.getByLabel('ETF补充资料更新结果')).toContainText('写入 / 刷新 1,200 条');
  await page.getByText('个单元未完成', { exact: false }).last().click();
  await expect(page.locator('.failures')).toContainText('Source unavailable');
  await page.screenshot({ path: '/tmp/simtradedata-etf-review-desktop.png', fullPage: true });
  await selector.selectOption('de');
  await expect(page.getByLabel('Ergebnis der ETF-Zusatzdatenaktualisierung')).toContainText('1.200 Datensätze');
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByLabel('Ergebnis der ETF-Zusatzdatenaktualisierung')).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: '/tmp/simtradedata-etf-review-mobile.png', fullPage: true });
  expect(errors).toEqual([]);
});
