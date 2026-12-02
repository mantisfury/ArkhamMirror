// Use only with a fresh, local, disposable installation. Activation is permanent.
const assert = require('node:assert/strict');
const { chromium } = require('playwright-core');
const dockerProxy = require('./docker_proxy.cjs');

let origin;
const password = process.env.ARKHAM_TEST_PASSWORD;
assert.ok(password, 'The disposable account password is required');
const errors = [];
const button = (page, name) => page.getByRole('button', { name, exact: true });
const heading = (page, name) => page.getByRole('heading', { name, exact: true });
const label = (page, name) => page.getByLabel(name, { exact: true });

async function signIn(browser, role, landing, start) {
  // Each account gets a separate browser context and independent storage.
  const page = await browser.newPage({ viewport: { width: 1420, height: 940 } });
  page.setDefaultTimeout(30000);
  page.on('pageerror', e => errors.push(e.message));
  page.on('response', response => {
    if (response.status() >= 400) {
      errors.push(`${role} HTTP ${response.status()} ${new URL(response.url()).pathname}`);
    }
  });
  await page.route(/^https?:/, route => {
    const { origin: target, pathname } = new URL(route.request().url());
    if (target !== origin) {
      errors.push('Unexpected external request');
      return route.abort();
    }
    if (role !== 'owner' && pathname.startsWith('/api/') &&
        !pathname.startsWith('/api/auth/') && !pathname.startsWith('/api/team/')) {
      errors.push(`Unexpected request from team workspace to ${pathname}`);
      return route.abort();
    }
    return route.continue();
  });
  // Install the analyst's clock before the app starts its session timers.
  if (start !== undefined) await page.clock.setFixedTime(new Date(start));
  await page.goto(origin + landing);
  await label(page, 'Email').fill(`${role}@example.org`);
  await label(page, 'Password').fill(password);
  await button(page, 'Sign In').click();
  if (role !== 'owner') {
    await page.waitForURL(origin + '/team');
    await heading(page, 'Project casework').waitFor();
  }
  return page;
}

async function chooseUser(page, role) {
  const list = label(page, role);
  const option = list.locator('option').filter({ hasText: role.toLowerCase() + '@example.org' });
  await list.selectOption(await option.getAttribute('value'));
}

async function chooseCase(page, name) {
  await label(page, 'Open project').selectOption({ label: name });
  await heading(page, name).waitFor();
}

// Only advance this account's browser clock. The real service must still
// acknowledge activity and revoke the sign-in at the team's idle lock.
async function checkIdleLock(page, start) {
  assert.equal(await page.evaluate(() => Date.now()), start);
  await page.clock.setFixedTime(new Date(start + 14 * 60000));
  const keep = button(page, 'Keep working');
  await keep.waitFor();
  const [activity] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/auth/session/activity'),
    keep.click(),
  ]);
  assert.equal(activity.status(), 204);
  await keep.waitFor({ state: 'detached' });
  const [closed] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === '/api/auth/jwt/logout'),
    page.clock.setFixedTime(new Date(start + 30 * 60000)),
  ]);
  assert.equal(closed.status(), 204);
  await button(page, 'Sign In').waitFor();
  assert.equal(await button(page, 'Manage access').count(), 0);
}

async function exercise(browser) {
  const owner = await signIn(browser, 'owner', '/projects');
  await owner.getByRole('link', { name: 'Project teams' }).click();
  const enable = button(owner, 'Enable project teams');
  await enable.waitFor();
  assert.ok(await enable.isDisabled());
  const current = label(owner, 'Current password');
  assert.equal(await current.evaluate(input => input.required), true);
  await current.fill(password);
  assert.ok(await enable.isDisabled(), 'A password alone cannot authorize activation');
  await owner.getByRole('checkbox').check();
  await enable.click();
  await heading(owner, 'Project casework').waitFor();
  await owner.getByRole('link', { name: 'Owner workspace' }).click();
  await button(owner, 'New Project').waitFor();
  await owner.close();

  const admin = await signIn(browser, 'admin', '/templates');
  assert.equal(await label(admin, 'Open project').inputValue(), '');
  await button(admin, 'Manage access').click();
  await chooseUser(admin, 'Analyst');
  const assignment = name => admin.locator('section').filter({ has: heading(admin, 'Assigned projects') })
    .getByRole('listitem').filter({ hasText: name });
  for (const name of ['Case A', 'Case B']) {
    await label(admin, 'Project').selectOption({ label: name });
    await button(admin, 'Assign project').click();
    await assignment(name).waitFor();
  }
  await chooseUser(admin, 'Viewer');
  await button(admin, 'Assign viewer').click();
  await admin.getByRole('listitem').filter({ hasText: 'viewer@example.org' }).waitFor();

  const analyst = await signIn(browser, 'analyst', '/documents');
  assert.equal(await label(analyst, 'Open project').inputValue(), '');
  await chooseCase(analyst, 'Case A');
  await button(analyst, 'Upload').click();
  await label(analyst, 'File to upload').setInputFiles({
    name: 'team-note.txt', mimeType: 'text/plain',
    buffer: Buffer.from('The surveyors recorded a marigold delivery in the afternoon. ' +
      'The receiving team counted five crates and signed the receipt.'),
  });
  await button(analyst, 'Upload to project').click();
  await button(analyst, 'Open uploaded document').click({ timeout: 90000 });
  await analyst.getByText('marigold delivery', { exact: false }).waitFor();
  await label(analyst, 'New note').fill('Receipt pending');
  await button(analyst, 'Save note').click();
  await button(analyst, 'Edit note').click();
  await label(analyst, 'Edit your note').fill('Receipt confirmed');
  await button(analyst, 'Save note').click();
  await analyst.getByText('Receipt confirmed', { exact: true }).waitFor();
  await chooseCase(analyst, 'Case B');
  await analyst.getByText('This project has no documents.').waitFor();
  assert.equal(await analyst.getByText('Receipt confirmed', { exact: true }).count(), 0);
  await button(analyst, 'Manage access').click();
  await chooseUser(analyst, 'Viewer');
  await label(analyst, 'Project').selectOption({ label: 'Case A' });
  await button(analyst, 'Delegate project').click();
  await analyst.getByRole('listitem').filter({ hasText: 'Case A' }).waitFor();
  await button(analyst, 'Sign out').click();
  await button(analyst, 'Sign In').waitFor();
  await analyst.close();

  // Casework refreshes need a moving clock. Simulate inactivity only in
  // a fresh sign-in, after the real-time delegation check above.
  const start = Date.now();
  const idle = await signIn(browser, 'analyst', '/documents', start);
  await button(idle, 'Manage access').waitFor();
  await checkIdleLock(idle, start);
  await idle.close();

  const viewer = await signIn(browser, 'viewer', '/reports');
  assert.equal(await label(viewer, 'Open project').inputValue(), '');
  assert.equal(await viewer.locator('option').filter({ hasText: 'Case B' }).count(), 0);
  await chooseCase(viewer, 'Case A');
  assert.equal(await button(viewer, 'Upload').count(), 0);
  assert.equal(await button(viewer, 'Manage access').count(), 0);
  await button(viewer, 'Search').click();
  await label(viewer, 'Find a phrase').fill('marigold delivery');
  await button(viewer, 'Search pages').click();
  await button(viewer, 'team-note.txt · Page 1').click();
  await viewer.getByText('Receipt confirmed', { exact: true }).waitFor();
  assert.equal(await button(viewer, 'Save note').count(), 0);
  assert.equal(await button(viewer, 'Edit note').count(), 0);

  await admin.bringToFront();
  await button(admin, 'Refresh access').click();
  await admin.getByRole('listitem').filter({ hasText: 'viewer@example.org' }).filter({ hasText: 'Case A' }).waitFor();
  await button(assignment('Case A'), 'Revoke').click();
  await button(assignment('Case A'), 'Confirm revoke').click();
  await assignment('Case A').waitFor({ state: 'detached' });
  // Finish the administrator's session while it is active. Waiting for the
  // viewer poll first can race an activity ping against a successful logout.
  const [closed] = await Promise.all([
    admin.waitForResponse(r => new URL(r.url()).pathname === '/api/auth/jwt/logout'),
    button(admin, 'Sign out').click(),
  ]);
  assert.equal(closed.status(), 204);
  await button(admin, 'Sign In').waitFor();

  await viewer.bringToFront();
  await viewer.getByText('No active projects available.', { exact: false }).waitFor({ timeout: 45000 });
  const remaining = await viewer.locator('body').textContent();
  for (const privateText of ['Receipt confirmed', 'team-note.txt', 'marigold delivery', 'Case A']) {
    assert.ok(!remaining.includes(privateText), 'Revoked case remained on screen');
  }
  await button(viewer, 'Change password').click();
  assert.equal(await label(viewer, 'Current password').evaluate(input => input.required), true);
  assert.equal(await label(viewer, 'New password').evaluate(input => input.minLength), 12);
  await label(viewer, 'Current password').fill(password);
  await label(viewer, 'New password').fill(password);
  await label(viewer, 'Confirm new password').fill(password);
  const [changed] = await Promise.all([
    viewer.waitForResponse(r => r.request().method() === 'PATCH' &&
      new URL(r.url()).pathname === '/api/auth/users/me'),
    button(viewer, 'Save password and sign out').click(),
  ]);
  assert.ok(changed.ok(), 'Password update failed');
  await button(viewer, 'Sign In').waitFor();
  await viewer.getByText('Password updated.', { exact: false }).waitFor();
  assert.deepEqual(errors, []);
  console.log('Owner activation, assignment, delegation, upload, note editing, read-only search, revocation, activity, idle lock, sign-out and password update passed.');
}

async function main() {
  const options = process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : { channel: 'chrome' };
  const browser = await chromium.launch({ ...options, headless: true });
  const server = dockerProxy(process.argv[2]);
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    origin = `http://127.0.0.1:${server.address().port}`;
    await exercise(browser);
  } finally {
    await browser.close();
    server.close();
  }
}

main().catch(error => {
  console.error(error.stack, errors);
  process.exitCode = 1;
});
