const assert = require('node:assert/strict');
const {randomUUID} = require('node:crypto');
const {chromium} = require('playwright');

async function startWithPhysicalButton(page, start, projectUrl) {
    const selector = page.getByRole('combobox', {name: 'Capture start'});
    await selector.selectOption({label: 'Physical button'});
    const submitted = page.waitForRequest(
        function isCaptureRequest(request) {
            return request.method() === 'POST' && request.url().startsWith(projectUrl + '/capture/');
        }
    );

    await start.click();
    const request = await submitted;
    assert.equal(request.postDataJSON().start, 'physical');
    assert.equal(await selector.inputValue(), 'physical');
}

async function verifyReconnectAfterAnotherRun(page, projectUrl, start) {
    const location = page.url();
    const second = await page.context().newPage();

    async function disconnectStatus(route) {
        await route.abort('failed');
    }

    await page.route('**/capture/current', disconnectStatus);
    try {
        const admission = page.waitForResponse(
            function acceptedSubmission(response) {
                return response.request().method() === 'POST'
                    && response.url().startsWith(projectUrl + '/capture/');
            }
        );
        await startWithPhysicalButton(page, start, projectUrl);
        const response = await admission;
        assert.equal(response.status(), 201);
        const run = await response.json();
        const remembered = await page.evaluate(
            function rememberedSubmission(key) {
                return sessionStorage.getItem(key);
            },
            new URL(projectUrl).pathname + '/capture'
        );
        assert.equal(remembered, run.run_id);
        await page.goto('about:blank');
        await second.goto(location);
        await second.waitForFunction(function firstRunFinalized() {
            return document.querySelector('#capture-state')?.textContent.startsWith('success · 2/2');
        });

        const firstFolder = await second.locator('#capture-folder').innerText();
        await second.getByRole('button', {name: 'Start Capture', exact: true}).click();
        await second.waitForFunction(
            function secondRunFinalized(previousFolder) {
                const folder = document.querySelector('#capture-folder').textContent;
                const state = document.querySelector('#capture-state').textContent;
                return folder !== previousFolder && state.startsWith('success · 2/2');
            },
            firstFolder
        );

        const latestFolder = await second.locator('#capture-folder').innerText();
        const latestImage = await second.locator('#capture-image').getAttribute('href');
        await page.unroute('**/capture/current', disconnectStatus);
        await page.goto(location);
        await page.waitForFunction(
            function restoredCurrentFolder(expected) {
                return document.querySelector('#capture-folder')?.textContent === expected;
            },
            latestFolder
        );
        assert.equal(await page.locator('#capture-image').getAttribute('href'), latestImage);
    } finally {
        await page.unroute('**/capture/current', disconnectStatus);
        await second.close();
    }
}

async function recoverFocusStart(page, focus) {
    let tokenUrl;
    let retried = false;

    async function loseStartAndStatus(route) {
        const request = route.request();
        if (request.method() === 'POST' && request.postDataJSON().focus_camera) {
            tokenUrl = request.url();
            const accepted = await route.fetch();
            assert.equal(accepted.status(), 201);
            await route.fulfill({
                status: 201,
                contentType: 'application/json',
                body: '{"run_id":'
            });
        } else if (request.method() === 'GET' && request.url() === tokenUrl && !retried) {
            retried = true;
            await route.abort('failed');
        } else {
            await route.continue();
        }
    }

    await page.route('**/capture/*', loseStartAndStatus);
    try {
        await focus.getByRole('button', {name: 'Start', exact: true}).click();
        const error = page.locator('html-import.oc-error');
        await error.getByRole('button', {name: 'OK'}).click();
        await focus.getByText('Mean squared image gradient', {exact: false}).waitFor();
        assert.ok(retried);
    } finally {
        await page.unroute('**/capture/*', loseStartAndStatus);
    }
}

async function verifyFocusPreviewRecovery(page, focus) {
    async function interruptPreview(route) {
        await route.abort('failed');
    }

    const path = '**/capture/*/focus';
    await page.route(path, interruptPreview);
    try {
        await focus.getByText('Preview unavailable', {exact: false}).waitFor();
        assert.match(await focus.locator('output').innerText(), /TIFFs saved/);
    } finally {
        await page.unroute(path, interruptPreview);
    }

    await focus.getByText('Mean squared image gradient', {exact: false}).waitFor();
}

async function verifyRetiredFocus(page, focus, other) {
    let resume;
    const retired = new Promise(function waitForClose(resolve) {
        resume = resolve;
    });

    function isFocusStatus(request) {
        const parts = new URL(request.url()).pathname.split('/');
        const statusPath = parts.at(-2) === 'capture' && parts.at(-1) !== 'current';
        return request.method() === 'GET' && statusPath;
    }

    async function pauseObserver(route) {
        if (isFocusStatus(route.request())) {
            await retired;
        }

        await route.continue();
    }

    const observing = page.waitForRequest(isFocusStatus);
    await page.route('**/capture/*', pauseObserver);
    try {
        await observing;
        await other.getByRole('button', {name: 'Close', exact: true}).last().click();
        await other.waitFor({state: 'detached'});

        const preview = page.waitForResponse(
            function retiredPreview(response) {
                return response.url().endsWith('/focus') && response.status() === 404;
            }
        );
        resume();
        const response = await preview;
        await response.finished();

        const start = focus.getByRole('button', {name: 'Start', exact: true});
        await start.focus();
        assert.ok(await start.isEnabled());
        assert.match(await focus.locator('output').innerText(), /^abort ·/);
    } finally {
        resume();
        await page.unroute('**/capture/*', pauseObserver);
    }
}

async function verifyCompetingSharpnessStart(page, focus, projectUrl, deliverSubmission) {
    const second = await page.context().newPage();
    try {
        await second.goto(page.url());
        await second.getByRole('button', {name: 'Utilities', exact: true}).click();
        await second.getByRole('menuitem', {name: 'Sharpness', exact: true}).click();
        const other = second.locator('html-import.oc-sharpness');
        const secondStart = other.getByRole('button', {name: 'Start', exact: true});
        await secondStart.waitFor();

        await recoverFocusStart(page, focus);
        await verifyFocusPreviewRecovery(page, focus);

        const current = await second.request.get(projectUrl + '/capture/current');
        const active = (await current.json()).sharpness.run_id;

        let submission;

        async function loseStartResponse(route) {
            if (route.request().method() !== 'POST') {
                await route.continue();
                return;
            }

            submission = route.request();
            if (deliverSubmission) {
                const rejected = await route.fetch();
                assert.equal(rejected.status(), 409);
            }

            await route.abort('failed');
        }

        await second.route('**/capture/*', loseStartResponse);
        await secondStart.click();
        await second.locator('html-import.oc-error').getByRole('button', {name: 'OK'}).click();
        await other.getByText('Mean squared image gradient', {exact: false}).waitFor();
        assert.ok(await secondStart.isDisabled());
        assert.ok(await other.getByRole('button', {name: 'Stop', exact: true}).isEnabled());
        const selectedCamera = await other.getByRole('combobox').inputValue();
        assert.equal(selectedCamera, await focus.getByRole('combobox').inputValue());

        const replay = await second.request.post(
            submission.url(),
            {data: submission.postDataJSON()}
        );
        const receipt = await replay.json();
        assert.equal(receipt.state, 'Finalized');
        assert.equal(receipt.outcome, deliverSubmission ? 'failure' : 'abort');

        const stopped = second.waitForResponse(
            function stoppedActiveFocus(response) {
                return response.url().endsWith('/' + active + '/stop') && response.status() === 200;
            }
        );
        await verifyRetiredFocus(page, focus, other);
        await stopped;
    } finally {
        await second.close();
    }
}

async function verifyLostCaptureStart(page, start) {
    let submission;

    async function loseStart(route) {
        if (route.request().method() === 'POST') {
            submission = route.request();
            await route.abort('failed');
        } else {
            await route.continue();
        }
    }

    await page.route('**/capture/*', loseStart);
    try {
        await start.click();
        await page.locator('html-import.oc-error').getByRole('button', {name: 'OK'}).click();
        assert.ok(await start.isDisabled());
        await page.reload();
        await page.getByRole('button', {name: 'Stop Capture'}).click();
        await page.waitForFunction(function cancelled() {
            return document.querySelector('#capture-state').textContent === 'abort';
        });

        const late = await page.request.post(
            submission.url(),
            {data: submission.postDataJSON()}
        );
        const run = await late.json();
        assert.equal(run.outcome, 'abort');
        assert.equal(run.run_id, new URL(submission.url()).pathname.split('/').pop());
    } finally {
        await page.unrouteAll({behavior: 'wait'});
    }
}

async function verifyCompetingCapture(page, start, projectUrl, deliverSubmission) {
    const activeUrl = projectUrl + '/capture/' + randomUUID();
    const second = await page.context().newPage();
    let submission;

    async function raceAdmission(route) {
        const request = route.request();
        if (request.method() !== 'POST') {
            await route.continue();
            return;
        }

        submission = request;
        const accepted = await second.request.post(activeUrl, {data: request.postDataJSON()});
        assert.equal(accepted.status(), 201);
        if (deliverSubmission) {
            const rejected = await route.fetch();
            assert.equal(rejected.status(), 409);
        }

        await route.abort('failed');
    }

    await page.route('**/capture/*', raceAdmission);
    try {
        await start.click();
        await page.locator('html-import.oc-error').getByRole('button', {name: 'OK'}).click();
        await page.reload();

        const stopped = page.waitForResponse(
            function stoppedActiveRun(response) {
                return response.url() === activeUrl + '/stop' && response.status() === 200;
            }
        );
        await page.getByRole('button', {name: 'Stop Capture'}).click();
        await stopped;
        await page.waitForFunction(function recordedAbort() {
            return document.querySelector('#capture-state').textContent.startsWith('abort');
        });

        if (!deliverSubmission) {
            const delayed = await page.request.post(
                submission.url(),
                {data: submission.postDataJSON()}
            );
            assert.equal((await delayed.json()).outcome, 'abort');
        }
    } finally {
        await page.unroute('**/capture/*', raceAdmission);
        await second.close();
    }
}

async function verifyFreshFocusPreview(page, focus) {
    const start = focus.getByRole('button', {name: 'Start', exact: true});
    const stop = focus.getByRole('button', {name: 'Stop', exact: true});
    if (await stop.isEnabled()) {
        await stop.click();
    }

    async function submitStaleRevision(route) {
        const request = route.request();
        if (request.method() !== 'POST') {
            await route.continue();
            return;
        }

        const body = request.postDataJSON();
        body.revision -= 1;
        await route.continue({postData: JSON.stringify(body)});
    }

    await page.route('**/capture/*', submitStaleRevision);
    try {
        await start.click();
        await focus.getByText('failure · Project changed. Reload before starting capture.').waitFor();
        assert.ok(await focus.locator('.oc-focus-preview').isHidden());
        assert.equal(await focus.getByText('Mean squared image gradient', {exact: false}).count(), 0);
    } finally {
        await page.unrouteAll({behavior: 'wait'});
    }
}

async function verifyEarlyFocusClose(page, focus) {
    let delayedStart;
    let attempts = 0;
    let releaseClose;
    const delayedClose = new Promise(function holdResponse(resolve) {
        releaseClose = resolve;
    });

    async function intercept(route) {
        const request = route.request();
        if (request.method() === 'POST' && request.postDataJSON().focus_camera) {
            attempts++;
            delayedStart = request;
            await route.abort('failed');
        } else if (request.url().endsWith('/close')) {
            const confirmed = await route.fetch();
            await delayedClose;
            await route.fulfill({response: confirmed});
        } else {
            await route.continue();
        }
    }

    await page.route('**/capture/**', intercept);
    try {
        const start = focus.getByRole('button', {name: 'Start', exact: true});
        await start.click();
        const error = page.locator('html-import.oc-error');
        await error.getByRole('button', {name: 'OK'}).click();
        assert.ok(await start.isDisabled());

        const closing = page.waitForRequest(function closed(request) {
            return request.url().endsWith('/close');
        });
        await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
        await closing;

        assert.ok(await start.isDisabled());
        await start.dispatchEvent('click');
        const late = await page.request.post(
            delayedStart.url(),
            {data: delayedStart.postDataJSON()}
        );
        const snapshot = await late.json();
        assert.equal(snapshot.state, 'Finalized');
        assert.equal(snapshot.outcome, 'abort');
        assert.equal(attempts, 1);
    } finally {
        releaseClose();
        await focus.waitFor({state: 'detached'});
        await page.unrouteAll({behavior: 'wait'});
    }
}

async function verifyRestoredFocusCamera(page) {
    await page.getByRole('button', {name: 'Devices', exact: true}).click();
    await page.getByRole('menuitem', {name: 'Assign Cameras…'}).click();
    const cameras = page.locator('html-import.oc-cameras');
    await cameras.getByLabel('Project slot for 40192002').selectOption('cam3');
    await cameras.getByRole('button', {name: 'Save Assignments'}).click();
    await cameras.waitFor({state: 'detached'});

    await page.getByRole('button', {name: 'Devices', exact: true}).click();
    await page.getByRole('menuitem', {name: 'Assign Synchronizers…'}).click();
    const sync = page.locator('html-import.oc-sync');
    await sync.getByLabel('Channel 6 function').selectOption('camera-3');
    await sync.getByRole('button', {name: 'Save Assignment', exact: true}).click();
    await sync.waitFor({state: 'detached'});

    await page.getByRole('button', {name: 'Utilities', exact: true}).click();
    await page.getByRole('menuitem', {name: 'Sharpness', exact: true}).click();
    const focus = page.locator('html-import.oc-sharpness');
    const camera = focus.getByRole('combobox');
    await camera.selectOption('cam3');
    await focus.getByRole('button', {name: 'Start', exact: true}).click();
    await focus.getByText(/^success · 60\/60 samples/).waitFor({timeout: 60000});

    await page.reload();
    await page.getByRole('button', {name: 'Utilities', exact: true}).click();
    await page.getByRole('menuitem', {name: 'Sharpness', exact: true}).click();
    await focus.getByText('Mean squared image gradient', {exact: false}).waitFor();
    assert.equal(await camera.inputValue(), 'cam3');
    await camera.selectOption('cam0');
    assert.ok(await focus.locator('.oc-focus-preview').isHidden());
    assert.equal(await focus.getByText('Mean squared image gradient', {exact: false}).count(), 0);
    await camera.selectOption('cam3');
    assert.ok(await focus.locator('.oc-focus-preview').isVisible());
    await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
    await focus.waitFor({state: 'detached'});
}

async function verifyInstalledWorkspace(url) {
    const target = new URL(url);
    assert.equal(target.hostname, '127.0.0.1');
    const browser = await chromium.launch({
        executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE,
        headless: true
    });

    try {
        const context = await browser.newContext();
        const page = await context.newPage();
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

        await page.getByRole('button', {name: 'Preferences'}).click();
        const frameFault = page.getByRole(
            'menuitemcheckbox',
            {name: 'Continue after frame count faults'}
        );
        if (await frameFault.isChecked()) {
            await frameFault.press('Escape');
        } else {
            await frameFault.click();
        }

        await page.getByRole('button', {name: 'Apply to OpenSync'}).click();
        const apply = page.locator('html-import.oc-message').filter({
            hasText: 'Applied OpenSync settings'
        });
        await apply.getByText('Simulated sequence ready').waitFor();
        await apply.getByRole('button', {name: 'Close', exact: true}).last().click();

        const saved = await page.request.get(projectUrl);
        const project = (await saved.json()).project;
        assert.equal(project.acquisition.onOvertrigger, 'continue');

        const start = page.getByRole('button', {name: 'Start Capture', exact: true});
        await verifyLostCaptureStart(page, start);
        await verifyReconnectAfterAnotherRun(page, projectUrl, start);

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
        await verifyCompetingCapture(page, start, projectUrl, true);
        await verifyCompetingCapture(page, start, projectUrl, false);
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
        await verifyCompetingSharpnessStart(page, focus, projectUrl, true);
        await verifyCompetingSharpnessStart(page, focus, projectUrl, false);
        await verifyFreshFocusPreview(page, focus);
        await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
        await focus.waitFor({state: 'detached'});

        await page.getByRole('button', {name: 'Utilities', exact: true}).click();
        await page.getByRole('menuitem', {name: 'Sharpness', exact: true}).click();
        await verifyEarlyFocusClose(page, focus);
        await verifyRestoredFocusCamera(page);
        console.log(dataset);
    } finally {
        await browser.close();
    }
}

verifyInstalledWorkspace(process.argv[2]).catch(function reportFailure(error) {
    console.error(error);
    process.exitCode = 1;
});
