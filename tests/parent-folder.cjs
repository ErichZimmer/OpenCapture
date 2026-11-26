const assert = require('node:assert/strict');
const {mkdtemp, rm} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {chromium} = require('playwright');
const {openMenuCommand, startHost} = require('./browser-host.cjs');

const componentUrl = '**/arcane/components/modal.html';

async function pauseNextDialog(page) {
    const release = Promise.withResolvers();
    await page.route(
        componentUrl,
        async function delayComponent(route) {
            await release.promise;
            await route.continue();
        },
        {times: 1}
    );

    return {
        requested: page.waitForRequest(componentUrl),
        resume: release.resolve
    };
}

async function checkFolderDialog(t) {
    const root = await mkdtemp(path.join(tmpdir(), 'opencapture-folder-'));
    let host;
    let browser;
    t.after(
        async function removeFixture() {
            await browser?.close();
            await host?.stop();
            await rm(
                root,
                {
                    recursive: true,
                    force: true
                }
            );
        }
    );

    host = await startHost(root);
    browser = await chromium.launch(
        {
            executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE,
            headless: true
        }
    );
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    const errors = [];
    let createRequests = 0;
    page.on(
        'pageerror',
        function recordScriptError(error) {
            errors.push(error.message);
        }
    );
    page.on(
        'request',
        function countProjectCreates(request) {
            if (request.method() === 'POST' && request.url().endsWith('/api/projects')) {
                createRequests++;
            }
        }
    );

    await page.goto(host.url + '/?project=missing-project');
    const startupError = page.locator('html-import[data-label="Project could not be opened"]');
    await startupError.getByRole('button', {name: 'OK'}).waitFor();
    assert.equal(await page.locator('#workspace-status').textContent(), 'No project open');
    await startupError.getByRole('button', {name: 'OK'}).click();
    await startupError.waitFor({state: 'detached'});

    await openMenuCommand(page, 'Projects', 'Load Project…');
    const library = page.locator('html-import.oc-library');
    await library.getByText('Jet experiment', {exact: true}).click();
    await library.getByRole('button', {name: 'Select Folder'}).click();
    await library.waitFor({state: 'detached'});
    assert.equal(await page.locator('#workspace-status').textContent(), 'Project loaded');
    assert.equal(new URL(page.url()).searchParams.get('project'), 'jet-experiment');

    await openMenuCommand(page, 'Projects', 'Create Project…');
    const editor = page.locator('html-import.oc-project');
    const browse = editor.locator('button').filter({hasText: 'Browse…'});
    const cancel = editor.getByRole('button', {name: 'Cancel'});
    const create = editor.getByRole('button', {name: 'Create Project'});
    const chooser = page.locator('html-import[data-label="Choose Parent Folder"]');
    await editor.getByLabel('Project name').fill('Keep this draft');

    const delayedLoad = await pauseNextDialog(page);
    try {
        await browse.click();
        await delayedLoad.requested;
        await page.keyboard.press('Escape');
        await page.mouse.click(3, 3);
        await editor.locator('#close').dispatchEvent('click');
        await browse.dispatchEvent('click');
        await cancel.dispatchEvent('click');
        await create.dispatchEvent('click');
        assert.ok(await editor.locator('dialog[open]').isVisible());
        assert.ok(await cancel.isDisabled());
        assert.ok(await create.isDisabled());
        assert.equal(await chooser.count(), 1);
        assert.equal(createRequests, 0);
    } finally {
        delayedLoad.resume();
    }

    const choice = chooser.getByRole('radio', {name: 'Capture projects'});
    await choice.waitFor();
    assert.ok(await choice.isChecked());
    await chooser.getByRole('button', {name: 'Select Folder'}).click();
    await chooser.waitFor({state: 'detached'});
    assert.equal(await editor.getByLabel('Parent folder').inputValue(), 'Capture projects');
    await checkEditorRestored(editor, browse);

    await browse.click();
    await chooser.locator('dialog[open]').waitFor();
    await page.keyboard.press('Escape');
    await chooser.waitFor({state: 'detached'});
    await checkEditorRestored(editor, browse);

    await page.route(
        componentUrl,
        async function failChooserLoad(route) {
            await route.fulfill(
                {
                    status: 503,
                    body: 'Unavailable'
                }
            );
        },
        {times: 1}
    );
    await browse.click();
    const failure = page.locator('html-import[data-label="Parent folder could not be opened"]');
    await failure.getByRole('button', {name: 'OK'}).waitFor();
    assert.equal(await chooser.count(), 0);
    assert.ok(await create.isDisabled());
    await failure.getByRole('button', {name: 'OK'}).click();
    await failure.waitFor({state: 'detached'});
    await checkEditorRestored(editor, browse);

    const lateLoad = await pauseNextDialog(page);
    try {
        await browse.click();
        await lateLoad.requested;
        await editor.evaluate(
            async function closeOwner(owner) {
                await owner.close();
            }
        );
        await editor.waitFor({state: 'detached'});
    } finally {
        lateLoad.resume();
    }

    await chooser.waitFor({state: 'detached'});
    assert.equal(await page.locator('dialog[open]').count(), 0);

    await openMenuCommand(page, 'Projects', 'Create Project…');
    await browse.click();
    await chooser.getByRole('button', {name: 'Select Folder'}).waitFor();
    await editor.evaluate(
        async function closeParentWithOpenChild(owner) {
            await owner.close();
        }
    );
    await chooser.waitFor({state: 'detached'});
    assert.equal(await page.locator('dialog[open]').count(), 0);
    assert.equal(createRequests, 0);
    assert.deepEqual(errors, []);
}

async function checkEditorRestored(editor, browse) {
    assert.equal(await editor.getByLabel('Project name').inputValue(), 'Keep this draft');
    assert.ok(await editor.getByRole('button', {name: 'Cancel'}).isEnabled());
    assert.ok(await editor.getByRole('button', {name: 'Create Project'}).isEnabled());
    assert.ok(
        await browse.evaluate(
            function browseHasFocus(control) {
                return document.activeElement === control;
            }
        )
    );
}

test('the parent folder chooser preserves its editor and startup errors allow project recovery', checkFolderDialog);
