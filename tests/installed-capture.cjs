const assert = require('node:assert/strict');
const {chromium} = require('playwright');

async function verifyInstalledWorkspace(url) {
    const target = new URL(url);
    assert.equal(target.hostname, '127.0.0.1');
    const browser = await chromium.launch({
        executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE,
        headless: true
    });

    try {
        const page = await browser.newPage();
        await page.goto(target.href);
        await page.waitForFunction(function loadedDemo() {
            return document.title === 'Jet experiment · OpenCapture';
        });

        const id = new URL(page.url()).searchParams.get('project');
        const projectUrl = target.origin + '/api/projects/' + encodeURIComponent(id);
        const workspace = await (await page.request.get(projectUrl)).json();
        assert.equal(workspace.demo, true);
        await page.getByLabel('Interframe time (µs)', {exact: true}).fill('500');
        await page.getByRole('spinbutton', {name: 'Pair count'}).fill('2');
        await page.getByRole('spinbutton', {name: 'Rep. frequency (Hz)'}).fill('5');
        await page.getByRole('checkbox', {name: 'Save TIFFs'}).check();

        await page.getByRole('button', {name: 'Apply to OpenSync'}).click();
        const apply = page.locator('html-import.oc-message').filter({
            hasText: 'Applied OpenSync settings'
        });
        await apply.getByText('Simulated sequence ready').waitFor();
        await apply.getByRole('button', {name: 'Close', exact: true}).last().click();

        const start = page.getByRole('button', {name: 'Start Capture', exact: true});
        await start.click();
        await page.locator('#capture-progress').waitFor();
        await page.reload();
        await page.waitForFunction(function finalized() {
            return document.querySelector('#capture-state').textContent.startsWith('success · 2/2');
        });

        const dataset = await page.locator('#capture-folder').innerText();
        const opened = page.waitForEvent('popup');
        await page.getByRole('link', {name: 'Open saved TIFF'}).click();
        const image = await opened;
        await image.waitForFunction(function decoded() {
            return document.querySelector('main img')?.naturalWidth === 2;
        });
        const original = image.getByRole('link', {name: 'Download original TIFF'});
        const originalUrl = new URL(await original.getAttribute('href'), image.url());
        const response = await image.request.get(originalUrl.href);
        assert.equal(response.status(), 200);
        assert.match(response.headers()['content-type'], /image\/tiff/);
        await image.close();

        await page.getByRole('spinbutton', {name: 'Pair count'}).fill('100');
        await start.click();
        await page.waitForFunction(function receivedSample() {
            const value = document.querySelector('#capture-state').textContent;
            return value.includes('/100 samples') && !value.includes(' 0/100');
        });
        await page.getByRole('button', {name: 'Stop Capture'}).click();
        await page.waitForFunction(function aborted() {
            return document.querySelector('#capture-state').textContent.startsWith('abort');
        });

        await page.getByRole('button', {name: 'Utilities', exact: true}).click();
        await page.getByRole('menuitem', {name: 'Sharpness', exact: true}).click();
        const focus = page.locator('html-import.oc-sharpness');
        await focus.getByRole('button', {name: 'Start', exact: true}).click();
        await focus.getByText('Mean squared image gradient', {exact: false}).waitFor();
        await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
        await focus.waitFor({state: 'detached'});
        console.log(dataset);
    } finally {
        await browser.close();
    }
}

verifyInstalledWorkspace(process.argv[2]).catch(function reportFailure(error) {
    console.error(error);
    process.exitCode = 1;
});
