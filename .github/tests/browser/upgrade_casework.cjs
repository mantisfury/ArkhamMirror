// Browser checks against the installed shell. Only synthetic files and a local
// owner account are used. No questions are sent to a language model.
const assert = require('node:assert/strict');
const net = require('node:net');
const { chromium } = require('playwright-core');

async function verify(page, origin) {
  const { ids } = JSON.parse(process.env.UPGRADE_STATE);
  const oldCase = 'April deliveries';
  const newCase = 'Browser records';
  const issues = [];
  let signedIn = false;

  page.setDefaultTimeout(30000);
  page.on('pageerror', error => issues.push(error.message));
  page.on('response', response => {
    if (signedIn && response.status() >= 400) {
      issues.push(`HTTP ${response.status()} ${new URL(response.url()).pathname}`);
    }
  });
  await page.context().route(/^https?:/, route => {
    if (new URL(route.request().url()).origin !== origin) {
      issues.push('Unexpected external HTTP request');
      return route.abort();
    }
    return route.continue();
  });
  const button = name => page.getByRole('button', { name, exact: true });
  const toolbar = page.locator('.project-selector-button');
  const waitResponse = (method, path) => page.waitForResponse(response =>
    response.request().method() === method && new URL(response.url()).pathname === path
  );
  async function action(method, path, interact) {
    const [response] = await Promise.all([waitResponse(method, path), interact()]);
    assert.ok(response.ok(), `${method} ${path} returned ${response.status()}`);
    return response;
  }
  async function select(name) {
    await toolbar.click();
    const label = name || 'Global (No Project)';
    await action('PUT', '/api/projects/active', () =>
      page.locator('.project-selector .dropdown-option').filter({ hasText: label }).click()
    );
    await toolbar.filter({ hasText: name || 'Global' }).waitFor();
  }
  async function visit(path, selected) {
    await page.goto(origin + path);
    await toolbar.filter({ hasText: selected || 'Global' }).waitFor();
  }

  await page.goto(origin + '/documents');
  await page.getByLabel('Email', { exact: true }).fill('case-upgrade@example.org');
  await page.getByLabel('Password', { exact: true }).fill(process.env.ARKHAM_TEST_OWNER_PASSWORD);
  await button('Sign In').click();
  await toolbar.waitFor();
  signedIn = true;
  const retry = page.locator('.document-item').filter({ hasText: 'index-retry.txt' });
  await retry.getByText('failed', { exact: true }).waitFor();
  const [repaired] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname.endsWith('/retry-index')),
    retry.getByRole('button', { name: 'Retry indexing' }).click(),
  ]);
  assert.ok(repaired.ok());
  assert.equal((await repaired.json()).chunks_saved, 1);
  await retry.getByText('processed', { exact: true }).waitFor();
  console.log('Retry indexing restored a failed upload using its saved text.');

  await visit('/projects');
  await button('New Project').click();
  await page.getByPlaceholder('Enter project name').fill(newCase);
  await action('POST', '/api/projects/', () => button('Create Project').last().click());
  await select(newCase);
  await visit('/ingest', newCase);
  await page.locator('.upload-section strong').filter({ hasText: newCase }).waitFor();
  await page.locator('input[type=file]').first().setInputFiles({
    name: 'browser.txt', mimeType: 'text/plain',
    buffer: Buffer.from('A separate marigold shipment was inspected yesterday. ' +
      'The delivery included three additional crates of flowers and a list of the recipients.'),
  });
  await select(oldCase);
  await button('Use ' + oldCase).waitFor();
  assert.ok(await button('Upload 1 File').isDisabled());
  await select(newCase);

  // Both tabs use the same account. Switching one must leave the first
  // tab's staged files and subsequent search in their original case.
  const second = await page.context().newPage();
  second.on('pageerror', error => issues.push(error.message));
  await second.goto(origin + '/search');
  const otherToolbar = second.locator('.project-selector-button');
  await otherToolbar.filter({ hasText: newCase }).click();
  await second.locator('.project-selector .dropdown-option').filter({ hasText: oldCase }).click();
  await otherToolbar.filter({ hasText: oldCase }).waitFor();
  await page.bringToFront();
  await toolbar.filter({ hasText: newCase }).waitFor();
  const uploaded = await action('POST', '/api/ingest/upload/batch', () => button('Upload 1 File').click());
  const headers = uploaded.request().headers();
  assert.ok(headers["x-arkham-project"] && headers["x-arkham-project"] !== "global");
  assert.equal(headers["x-arkham-project"], headers["x-arkham-destination"]);
  const batch = await uploaded.json();
  assert.equal(batch.failed, 0, JSON.stringify(batch));

  await select(null);
  await visit('/ocr');
  await button('Existing Document').click();
  const picker = page.locator('#document-select');
  const scan = picker.locator('option').filter({ hasText: 'scan.pdf' });
  await button('Next page').waitFor();
  assert.equal(await scan.count(), 0, 'The legacy scan should be older than the first page');
  await button('Next page').click();
  await scan.waitFor({ state: 'attached' });
  await picker.selectOption(ids['scan.pdf']);
  const filtered = await action('GET', '/api/documents/items', () =>
    page.locator('#document-search').fill('scan.pdf')
  );
  assert.equal((await filtered.json()).total, 1);
  await scan.waitFor({ state: 'attached' });
  assert.equal(await picker.inputValue(), '', 'Searching must clear a stale selection');
  await picker.selectOption(ids['scan.pdf']);
  await page.locator('#engine-select').selectOption('tesseract');
  const ocr = await action('POST', '/api/ocr/document', () => button('Run OCR').click());
  assert.match((await ocr.json()).text, /marigold/i);
  console.log('The browser found and repaired a legacy scan beyond the first page.');

  await select(oldCase);
  await visit('/search', oldCase);
  const chatPicker = page.locator('.rag-chat-project-selector select');
  await button('Ask AI').first().click();
  await chatPicker.waitFor();
  assert.ok(await chatPicker.isDisabled());
  assert.equal(await chatPicker.locator('option:checked').textContent(), oldCase);
  await page.getByTitle('Close panel').click();

  await button('Keyword').click();
  await page.getByPlaceholder('Search documents, entities, and content...').fill('marigold');
  async function hits(interact, filenames) {
    const response = await action('POST', '/api/search/', interact);
    assert.equal((await response.json()).total, filenames.length);
    for (const name of filenames) {
      await page.getByText(name, { exact: false }).first().waitFor();
    }
  }
  await hits(() => page.locator('.search-submit-button').click(), ['scan.pdf', 'notes.txt']);
  await hits(() => select(newCase), ['browser.txt']);
  await second.reload();
  await otherToolbar.filter({ hasText: oldCase }).waitFor();
  await second.getByRole('button', { name: 'Keyword', exact: true }).click();
  await second.getByPlaceholder('Search documents, entities, and content...').fill('marigold');
  const [otherSearch] = await Promise.all([
    second.waitForResponse(r => new URL(r.url()).pathname === '/api/search/' && r.request().method() === 'POST'),
    second.locator('.search-submit-button').click(),
  ]);
  assert.ok(otherSearch.ok());
  assert.deepEqual((await otherSearch.json()).items.map(hit => hit.doc_id).sort(),
                   [ids['scan.pdf'], ids['notes.txt']].sort());
  await second.close();
  console.log('Independent browser tabs retained different cases for uploads and search.');
  await hits(() => select(null), ['scan.pdf', 'notes.txt', 'browser.txt']);
  await button('Ask AI').first().click();
  await chatPicker.waitFor();
  assert.ok(await chatPicker.isEnabled());
  for (const label of [newCase, oldCase]) {
    await chatPicker.selectOption({ label });
    assert.equal(await chatPicker.locator('option:checked').textContent(), label);
  }
  await page.getByTitle('Close panel').click();
  await hits(() => select(oldCase), ['scan.pdf', 'notes.txt']);
  assert.deepEqual(issues, []);
  console.log('Browser upload, case selection, keyword results and Ask AI project controls passed.');
}

async function main() {
  // Forward loopback to the disposable app on Docker's internal network.
  const address = process.argv[2];
  assert.ok(net.isIPv4(address));
  const server = net.createServer(client => {
    const upstream = net.connect(8100, address);
    client.on('error', () => upstream.destroy());
    client.on('close', () => upstream.destroy());
    upstream.on('error', () => client.destroy());
    client.pipe(upstream).pipe(client);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH, headless: true });
    try {
      const context = await browser.newContext({ viewport: { width: 1480, height: 950 } });
      const page = await context.newPage();
      await verify(page, `http://127.0.0.1:${server.address().port}`);
    } finally {
      await browser.close();
    }
  } finally {
    server.close();
  }
}

main().catch(error => {
  console.error(error.stack);
  process.exitCode = 1;
});
