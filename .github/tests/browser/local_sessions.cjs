// Run only on a fresh disposable test installation. The sign-in deadlines
// are independently checked by the PostgreSQL API tests.
const assert = require('node:assert/strict');
const { chromium } = require('playwright-core');
const dockerProxy = require('./docker_proxy.cjs');

const password = process.env.ARKHAM_TEST_OWNER_PASSWORD;
assert.ok(password, 'Expected the disposable account password');

async function check(browser, origin) {
  const context = await browser.newContext({ viewport: { width: 1450, height: 900 } });
  const errors = [];
  context.on('page', page => page.on('pageerror', e => errors.push(e.message)));
  await context.route(/^https?:/, route => {
    if (new URL(route.request().url()).origin !== origin) {
      errors.push('Unexpected external browser request');
      return route.abort();
    }
    return route.continue();
  });

  const page = await context.newPage();
  // Establish one clock before either tab starts its session timers.
  const start = Date.now();
  await page.clock.setFixedTime(new Date(start));
  const button = name => page.getByRole('button', { name, exact: true });
  const login = async () => {
    await page.goto(origin + '/projects');
    await page.getByLabel('Email', { exact: true }).fill('release-admin@example.org');
    await page.getByLabel('Password', { exact: true }).fill(password);
    await button('Sign In').click();
    await button('New Project').waitFor();
  };
  const closed = async tab => {
    await tab.getByRole('button', { name: 'Sign In', exact: true }).waitFor();
    assert.equal(await tab.locator('.user-menu').count(), 0);
    assert.equal(await tab.getByRole('button', { name: 'New Project' }).count(), 0);
  };
  const action = async (path, press) => {
    const [response] = await Promise.all([
      page.waitForResponse(r => new URL(r.url()).pathname === '/api/auth/' + path),
      press(),
    ]);
    assert.equal(response.status(), 204, path);
  };

  await login();
  const second = await context.newPage();
  await second.goto(origin + '/projects');
  await second.getByRole('button', { name: 'New Project' }).waitFor();
  await page.bringToFront();
  await page.locator('.user-menu-trigger').click();
  await action('jwt/logout', () => button('Sign Out').click());
  await closed(page);
  await second.bringToFront();
  await closed(second);
  await second.close();

  await login();
  await page.locator('.user-menu-trigger').click();
  await button('Change password').click();
  // Use the disposable password again so subsequent smoke checks can log in.
  for (const field of ['Current password', 'New password', 'Confirm new password']) {
    await page.getByLabel(field, { exact: true }).fill(password);
  }
  await button('Save password and sign out').click();
  await closed(page);
  await page.getByText('Password updated.', { exact: false }).waitFor();
  await login();
  // Advance the browser clock only. The server remains on real time.
  assert.equal(await page.evaluate(() => Date.now()), start);
  await page.clock.setFixedTime(new Date(start + 14 * 60000));
  await page.getByText(/Save your work now/).waitFor();
  await action('session/activity', () => button('Keep working').click());
  await button('Keep working').waitFor({ state: 'detached' });
  await action('jwt/logout', () => page.clock.setFixedTime(new Date(start + 30 * 60000)));
  await closed(page);
  await page.reload();
  await closed(page);
  assert.deepEqual(errors, []);
  console.log('Password change, two-tab sign-out, idle warning, activity and automatic lock passed.');
}

async function main() {
  const arg = process.argv[2] || 'http://127.0.0.1:8100';
  const server = /^http:\/\/127\.0\.0\.1:\d+$/.test(arg) ? null : dockerProxy(arg);
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH, headless: true });
  try {
    if (server) await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    await check(browser, server ? 'http://127.0.0.1:' + server.address().port : arg);
  } finally {
    await browser.close();
    if (server) server.close();
  }
}

main().catch(error => {
  console.error(error.stack);
  process.exitCode = 1;
});
