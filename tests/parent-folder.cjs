const assert = require('node:assert/strict');
const {mkdtemp, mkdir, readFile, rm} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {chromium} = require('playwright');
const {openMenuCommand, startHost} = require('./browser-host.cjs');

test('the parent folder picker preserves the draft and accepts selected and typed directories', async function checkFolder(t) {
    const temporary = await mkdtemp(path.join(tmpdir(), 'opencapture-folder-'));
    const root = path.join(temporary, 'Projects');
    const selected = path.join(temporary, process.platform === 'win32' ? 'Lab A' : 'Lab A ');
    const typed = path.join(temporary, 'Lab B');
    await Promise.all([mkdir(root), mkdir(selected), mkdir(typed)]);
    const host = await startHost(root);
    const browser = await chromium.launch({executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE, headless: true});
    t.after(async function cleanup() {
        await browser.close();
        await host.stop();
        await rm(temporary, {recursive: true, force: true});
    });

    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    await page.goto(host.url + '/?project=missing-project');
    const startupError = page.locator('html-import[data-label="Project could not be opened"]');
    await startupError.getByRole('button', {name: 'OK'}).click();
    await openMenuCommand(page, 'Projects', 'Load Project…');
    const library = page.locator('html-import.oc-library');
    await library.getByText('Jet experiment', {exact: true}).click();
    await library.getByRole('button', {name: 'Select Folder'}).click();
    await library.waitFor({state: 'detached'});

    await openMenuCommand(page, 'Projects', 'Create Project…');
    const editor = page.locator('html-import.oc-project');
    const browse = editor.getByRole('button', {name: 'Browse...'});
    const create = editor.getByRole('button', {name: 'Create Project'});
    const parent = editor.getByLabel('Parent folder');
    const name = editor.getByLabel('Project name');
    await name.fill('Keep this draft');

    const pending = Promise.withResolvers();
    let requests = 0;
    let selectedTicket;
    await page.route('**/api/folders/pick', async function chooseFolder(route) {
        requests++;
        assert.equal(route.request().method(), 'POST');
        if (requests === 1) {
            assert.equal(route.request().postDataJSON().initial, root);
            selectedTicket = route.request().postDataJSON().id;
            await pending.promise;
            await route.fulfill({json: {id: selectedTicket}});
        } else if (requests === 2) {
            assert.equal(route.request().postDataJSON().initial, selected);
            await route.fulfill({json: {id: route.request().postDataJSON().id}});
        } else {
            await route.fulfill({status: 503, json: {error: 'Desktop unavailable'}});
        }
    });
    await page.route('**/api/folders/pick/*', async function readResult(route) {
        const path = route.request().url().endsWith('/' + selectedTicket) ? selected : null;
        await route.fulfill({json: {pending: false, path}});
    });
    await browse.click();
    const chooser = page.locator('html-import[data-label="Choose Parent Folder"]');
    const address = chooser.getByLabel('Folder location');
    const accept = chooser.getByRole('button', {name: 'Select Folder'});
    const desktop = chooser.getByRole('button', {name: /Open (File Explorer|System Picker)/});
    await chooser.getByRole('button', {name: 'jet-experiment', exact: true}).waitFor();
    const listing = Promise.withResolvers();
    const slow = page.waitForRequest('**/api/folders/browse');
    await page.route('**/api/folders/browse', async function slowListing(route) {
        await listing.promise;
        await route.continue();
    }, {times: 1});
    await chooser.getByRole('button', {name: 'Cancel'}).click();
    await browse.click();
    await slow;
    await chooser.getByRole('button', {name: 'Cancel'}).click();
    await chooser.waitFor({state: 'detached'});
    await name.fill('Keep this draft');
    listing.resolve();
    await browse.click();
    await chooser.getByRole('button', {name: 'Up one folder'}).click();
    await chooser.getByRole('button', {name: 'Lab A', exact: true}).click();
    await chooser.getByRole('button', {name: 'Back', exact: true}).click();
    await chooser.getByRole('button', {name: 'Lab B', exact: true}).waitFor();
    await chooser.getByRole('button', {name: 'This PC', exact: true}).click();
    await chooser.getByRole('button', {name: path.parse(root).root, exact: true}).waitFor();
    await address.fill(typed);
    await address.press('Enter');
    await page.waitForFunction((value) => document.querySelector('[aria-label="Folder location"]')?.value === value
        && document.querySelector('html-import[data-label="Choose Parent Folder"] .oc-primary')?.disabled === false, typed);
    await chooser.getByRole('button', {name: 'Cancel'}).click();
    await chooser.waitFor({state: 'detached'});
    assert.equal(await parent.inputValue(), root);

    await browse.click();
    await chooser.getByRole('button', {name: /Open (File Explorer|System Picker)/}).waitFor();
    const requested = page.waitForRequest('**/api/folders/pick');
    await desktop.click();
    await requested;
    assert.ok(await desktop.isDisabled());
    assert.ok(await create.isDisabled());
    pending.resolve();
    await editor.getByText(path.join(selected, 'Keep this draft'), {exact: true}).waitFor();
    assert.equal(await parent.inputValue(), selected);

    await browse.click();
    const cancelled = page.waitForResponse('**/api/folders/pick');
    await desktop.click();
    await cancelled;
    await desktop.click();
    const error = page.locator('html-import[data-label="Desktop folder picker could not be opened"]');
    await error.getByRole('button', {name: 'OK'}).click();
    await error.waitFor({state: 'detached'});
    assert.equal(await address.inputValue(), selected);
    await chooser.getByRole('button', {name: 'Up one folder'}).click();
    await chooser.getByRole('button', {name: 'Lab B', exact: true}).click();
    await accept.click();
    await chooser.waitFor({state: 'detached'});
    assert.equal(await name.inputValue(), 'Keep this draft');
    assert.equal(await parent.inputValue(), typed);

    await parent.fill(typed);
    await editor.getByText(path.join(typed, 'Keep this draft'), {exact: true}).waitFor();
    await create.click();
    await editor.waitFor({state: 'detached'});
    const record = JSON.parse(await readFile(path.join(typed, 'Keep this draft', 'project.json'), 'utf8'));
    assert.equal(new URL(page.url()).searchParams.get('project'), record.id);
    assert.equal(requests, 3);

    await openMenuCommand(page, 'Projects', 'Create Project…');
    await name.waitFor();
    const modal = '**/vendor/arcane-os/runtime/arcane/components/modal.html';
    const late = Promise.withResolvers();
    await page.route(modal, async function delayChooser(route) {
        await late.promise;
        await route.continue();
    }, {times: 1});
    const loading = page.waitForRequest(modal);
    await browse.click();
    await loading;
    await editor.evaluate(owner => owner.close());
    late.resolve();
    await chooser.waitFor({state: 'detached'});
    await openMenuCommand(page, 'Projects', 'Create Project…');
    await browse.click();
    await chooser.getByRole('button', {name: 'Select Folder'}).waitFor();
    await editor.evaluate(owner => owner.close());
    await chooser.waitFor({state: 'detached'});
});
