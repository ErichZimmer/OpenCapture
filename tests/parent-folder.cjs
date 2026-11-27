const assert = require('node:assert/strict');
const {mkdtemp, mkdir, readFile, rm} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {chromium} = require('playwright');
const {openMenuCommand, startHost, stubFolderPicker} = require('./browser-host.cjs');

test('Browse and Load Project open the native picker directly and preserve drafts on cancellation', async function checkPicker(t) {
    const temporary = await mkdtemp(path.join(tmpdir(), 'opencapture-folder-'));
    const root = path.join(temporary, 'Projects');
    const selected = path.join(temporary, process.platform === 'win32' ? 'Lab A' : 'Lab A ');
    await Promise.all([mkdir(root), mkdir(selected)]);
    const host = await startHost(root);
    const browser = await chromium.launch({executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE, headless: true});
    t.after(async function cleanup() {
        await browser.close();
        await host.stop();
        await rm(temporary, {recursive: true, force: true});
    });

    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    const browserFolders = [];
    page.on('request', function recordDirectoryListings(request) {
        if (['/api/folders', '/api/folders/browse'].includes(new URL(request.url()).pathname)) {
            browserFolders.push(request.url());
        }
    });

    await page.goto(host.url + '/?project=jet-experiment');
    await stubFolderPicker(page, 'load', selected);
    await openMenuCommand(page, 'Projects', 'Load Project…');
    const error = page.locator('html-import[data-label="Project could not be opened"]');
    await error.getByText('The selected directory does not appear to be an OpenCapture project.', {exact: false}).waitFor();
    assert.ok((await error.textContent()).includes(selected));
    assert.equal(new URL(page.url()).searchParams.get('project'), 'jet-experiment');
    assert.equal(await page.title(), 'Jet experiment · OpenCapture');
    await error.getByRole('button', {name: 'OK'}).click();

    await stubFolderPicker(page, 'load', path.join(root, 'wake-experiment'));
    await openMenuCommand(page, 'Projects', 'Load Project…');
    await page.waitForURL('**/?project=wake-experiment');

    await openMenuCommand(page, 'Projects', 'Create Project…');
    const editor = page.locator('html-import.oc-project');
    const browse = editor.getByRole('button', {name: 'Browse...'});
    const parent = editor.getByLabel('Parent folder');
    const name = editor.getByLabel('Project name');
    await name.fill('Keep this draft');
    await stubFolderPicker(page, 'parent', selected);
    await browse.click();
    await editor.getByText(path.join(selected, 'Keep this draft'), {exact: true}).waitFor();
    assert.equal(await parent.inputValue(), selected);

    await stubFolderPicker(page, 'parent', null);
    const cancelled = page.waitForResponse('**/api/folders/pick/*');
    await browse.click();
    await cancelled;
    await page.waitForFunction(function browseRestored() {
        return document.activeElement?.textContent === 'Browse...';
    });
    assert.equal(await parent.inputValue(), selected);
    assert.equal(await name.inputValue(), 'Keep this draft');

    await editor.getByRole('button', {name: 'Create Project', exact: true}).click();
    await editor.waitFor({state: 'detached'});
    const record = JSON.parse(await readFile(path.join(selected, 'Keep this draft', 'project.json'), 'utf8'));
    assert.equal(new URL(page.url()).searchParams.get('project'), record.id);

    await openMenuCommand(page, 'Projects', 'Create Project…');
    await parent.waitFor();
    const polling = Promise.withResolvers();
    const deletion = Promise.withResolvers();
    await page.route('**/api/folders/pick', async function startPendingPicker(route) {
        const {id} = route.request().postDataJSON();
        await page.route('**/api/folders/pick/' + id, async function handleTicket(ticket) {
            if (ticket.request().method() === 'DELETE') {
                await ticket.fulfill({status: 204});
                deletion.resolve();
            } else {
                await ticket.fulfill({json: {pending: true}});
                polling.resolve();
            }
        });
        await route.fulfill({json: {id}});
    }, {times: 1});
    await browse.click();
    await polling.promise;
    assert.equal(await page.locator('html-import.oc-library').count(), 0);
    await editor.evaluate(function closeOwner(owner) {
        return owner.close();
    });
    await deletion.promise;
    assert.deepEqual(browserFolders, []);
});
