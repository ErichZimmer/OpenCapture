const assert = require('node:assert/strict');
const {createHash, randomUUID} = require('node:crypto');
const {cp, mkdir, mkdtemp, readFile, writeFile} = require('node:fs/promises');
const path = require('node:path');
const {chromium} = require('playwright');

async function openPiv(page) {
    await page.getByRole('button', {name: 'Acquisition', exact: true}).click();
    await page.getByRole('menuitem', {name: 'PIV Images', exact: true}).click();
    await page.locator('html-import.oc-piv').waitFor();
}

async function closePiv(page) {
    await page.keyboard.press('Escape');
    await page.locator('html-import.oc-piv').waitFor({state: 'detached'});
}

async function startWithPhysicalButton(page, start, projectUrl) {
    const selector = page.getByRole('combobox', {name: 'Capture start'});
    await selector.selectOption({label: 'Physical button'});
    const submitted = page.waitForRequest(
        function isCaptureRequest(request) {
            return request.method() === 'POST' && request.url().startsWith(projectUrl + '/capture/');
        }
    );

    await pressDuringSave(page, start, 'Space');
    const request = await submitted;
    assert.equal(request.postDataJSON().start, 'physical');
    assert.equal(await selector.inputValue(), 'physical');
}

async function saveCapturedRun(page) {
    await page.getByRole('button', {name: 'Review buffered capture', exact: true}).click();
    const review = page.locator('html-import.oc-capture-review');
    await review.getByRole('button', {name: 'Close and save TIFFs', exact: true}).click();
    await review.waitFor({state: 'detached'});
    await page.getByRole('link', {name: 'Open saved TIFF', exact: true}).waitFor();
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
        await saveCapturedRun(second);

        const firstFolder = await second.locator('#capture-folder').innerText();
        await openPiv(second);
        const selector = second.getByRole('combobox', {name: 'Capture start'});
        assert.equal(await selector.inputValue(), 'physical');
        await selector.selectOption('software');
        await second.getByRole('button', {name: 'Start Capture', exact: true}).click();
        await second.waitForFunction(
            function secondRunFinalized(previousFolder) {
                const folder = document.querySelector('#capture-folder').textContent;
                const state = document.querySelector('#capture-state').textContent;
                return folder !== previousFolder && state.startsWith('success · 2/2');
            },
            firstFolder
        );
        await closePiv(second);
        await openPiv(second);
        assert.ok(await second.getByRole('button', {name: 'Start Capture'}).isDisabled());
        await saveCapturedRun(second);
        await closePiv(second);

        const latestFolder = await second.locator('#capture-folder').innerText();
        const latestImage = await second.locator('#capture-image').getAttribute('href');
        const tree = second.locator('#project-tree');
        const runName = path.basename(latestFolder);
        const runFolder = tree.locator('summary').filter({hasText: runName}).locator('..');
        await tree.getByText(runName, {exact: true}).click();
        await runFolder.getByText('images', {exact: true}).click();
        const name = 'cam0_pair_000002_b.tif';
        await runFolder.getByRole('button', {name}).click();
        await second.getByRole('region', {name: 'Image Viewer'}).getByRole('img', {name}).waitFor();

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

async function pressDuringSave(page, start, input) {
    let releaseSave;
    const saving = new Promise(function holdSave(resolve) {
        releaseSave = resolve;
    });

    async function delaySettings(route) {
        await saving;
        await route.fallback();
    }

    await page.route('**/acquisition', delaySettings, {times: 1});
    try {
        const settings = page.waitForRequest('**/acquisition');
        await start.click();
        await settings;

        if (input === 'Space') {
            await start.focus();
            await page.keyboard.down('Space');
        } else {
            await start.hover();
            await page.mouse.down();
        }
    } finally {
        releaseSave();
    }

    const stop = page.getByRole('button', {name: 'Stop Capture'});
    await stop.waitFor();
    if (input === 'Space') {
        await page.keyboard.up('Space');
    } else {
        await stop.hover();
        await page.mouse.up();
    }

    assert.equal(await page.locator('#sample-result-button').innerText(), 'Stop Capture');
}

async function verifyActiveCaptureStop(page, start) {
    const submitted = page.waitForRequest(function captureSubmitted(request) {
        return request.method() === 'POST' && request.url().includes('/capture/');
    });
    await pressDuringSave(page, start, 'pointer');
    const submission = await submitted;
    const stop = page.getByRole('button', {name: 'Stop Capture'});

    await page.waitForFunction(function receivedSample() {
        const value = document.querySelector('#capture-state').textContent;
        return value.includes('/100 samples') && !value.includes(' 0/100');
    });

    assert.equal(await stop.getAttribute('id'), 'sample-result-button');
    await closePiv(page);
    assert.equal(await stop.getAttribute('id'), 'capture-stop');
    await page.reload();
    await stop.waitFor();
    await openPiv(page);
    assert.equal(await stop.getAttribute('id'), 'sample-result-button');

    const mutations = [];
    function recordMutation(request) {
        if (request.method() !== 'GET') {
            mutations.push(request.method() + ' ' + request.url());
        }
    }

    page.on('request', recordMutation);
    await page.getByRole('spinbutton', {name: 'Pair count'}).fill('0');
    await page.getByRole('checkbox', {name: 'Save TIFFs'}).uncheck();
    await stop.click();
    await page.waitForFunction(function aborted() {
        return document.querySelector('#capture-state').textContent.startsWith('abort');
    });
    assert.match(await page.locator('#capture-state').innerText(), /ABORTED/);
    assert.ok(await start.isEnabled());
    assert.deepEqual(mutations, ['POST ' + submission.url() + '/stop']);
    page.off('request', recordMutation);
    await closePiv(page);
}

async function verifyStopRecovery(page, projectUrl) {
    const run = {
        run_id: randomUUID(),
        state: 'Armed',
        device_status: 'IDLE',
        samples: 100,
        completed_samples: 0,
        cameras: [],
        faults: []
    };
    const currentUrl = projectUrl + '/capture/current';
    const stopUrl = projectUrl + '/capture/' + run.run_id + '/stop';
    const primary = page.locator('#sample-result-button');
    const progress = page.locator('#capture-state');
    let requests = 0;
    let releaseStop;
    const delayed = new Promise(function holdStop(resolve) {
        releaseStop = resolve;
    });

    const preparing = {
        ...run,
        run_id: randomUUID(),
        state: 'Preparing'
    };
    let current = preparing;

    async function reportRun(route) {
        await route.fulfill({json: {run: current}});
    }

    async function respondToStop(route) {
        requests++;
        if (requests === 1) {
            await route.fulfill({
                status: 503,
                json: {error: 'Stop unavailable'}
            });
            return;
        }

        await delayed;
        run.stop_requested = true;
        run.cleanup_required = false;
        await route.fulfill({json: run});
    }

    await page.route(currentUrl, reportRun);
    await page.route(stopUrl, respondToStop);
    await page.reload();
    await openPiv(page);
    await progress.filter({hasText: 'Preparing'}).waitFor();
    await primary.hover();
    await page.mouse.down();
    current = run;
    await progress.filter({hasText: 'Armed'}).waitFor();
    await primary.hover();
    await page.mouse.up();
    assert.equal(await primary.innerText(), 'Stop Capture');
    assert.equal(requests, 0);

    await closePiv(page);
    for (const control of [page.locator('#capture-stop'), primary]) {
        if (control === primary) {
            await openPiv(page);
        }

        current = preparing;
        await progress.filter({hasText: 'Preparing'}).waitFor();
        await control.focus();
        await page.keyboard.down('Space');

        current = run;
        await progress.filter({hasText: 'Armed'}).waitFor();
        await page.keyboard.down('Space'); // Repeat must keep the original run.
        await page.keyboard.up('Space');
        assert.equal(await control.innerText(), 'Stop Capture');
        assert.equal(requests, 0);
    }

    await primary.press('Enter');
    await page.locator('html-import.oc-error').getByRole('button', {name: 'OK'}).click();
    assert.match(await progress.innerText(), /Stop unavailable/);
    assert.equal(await primary.innerText(), 'Stop Capture');

    const accepted = page.waitForResponse(stopUrl);
    try {
        await primary.press('Space');
        assert.equal(await primary.innerText(), 'Stopping…');
        assert.ok(await primary.isDisabled());
        await primary.dispatchEvent('click', {detail: 1});
    } finally {
        releaseStop();
    }
    await accepted;

    await page.reload();
    await page.getByRole('button', {name: 'Stopping…'}).waitFor();
    await openPiv(page);
    assert.ok(await primary.isDisabled());
    assert.match(await progress.innerText(), /Stopping/);

    run.state = 'Finalized';
    run.outcome = 'failure';
    run.cleanup_required = true;
    run.faults = ['Camera close failed'];
    await page.getByRole('button', {name: 'Retry cleanup'}).waitFor();
    assert.match(await progress.innerText(), /Camera close failed/);

    await primary.click();
    await page.getByRole('button', {name: 'Start Capture'}).waitFor();
    assert.ok(await primary.isEnabled());
    assert.match(await progress.innerText(), /failure.*IDLE.*Camera close failed/);
    assert.doesNotMatch(await progress.innerText(), /ABORTED/);
    assert.equal(requests, 3);
    await closePiv(page);
    await page.unroute(stopUrl, respondToStop);
    await page.unroute(currentUrl, reportRun);
    await page.reload();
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
        assert.equal(await page.locator('#sample-result-button').innerText(), 'Stop Capture');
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

async function verifyEarlyFocusCloseAfterReload(page, focus) {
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

        await page.reload();
        await page.getByRole('button', {name: 'Utilities', exact: true}).click();
        await page.getByRole('menuitem', {name: 'Sharpness', exact: true}).click();
        await focus.getByText('Awaiting capture host', {exact: false}).waitFor();
        assert.ok(await start.isDisabled());

        const stopping = page.waitForResponse(
            function confirmedStop(response) {
                return response.url() === delayedStart.url() + '/stop';
            }
        );
        const closing = page.waitForRequest(function closed(request) {
            return request.url().endsWith('/close');
        });
        await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
        const stopped = await stopping;
        assert.equal(stopped.status(), 200);
        assert.equal((await stopped.json()).outcome, 'abort');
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
        await page.unrouteAll({behavior: 'wait'});
    }

    await focus.waitFor({state: 'detached'});
}

async function verifySharpnessStopAfterReload(page, focus, projectUrl) {
    await page.getByRole('button', {name: 'Utilities', exact: true}).click();
    await page.getByRole('menuitem', {name: 'Sharpness', exact: true}).click();
    await focus.getByRole('button', {name: 'Start', exact: true}).click();
    await focus.getByText('Mean squared image gradient', {exact: false}).waitFor();

    const captureUrl = projectUrl + '/capture';
    const current = await page.request.get(captureUrl + '/current');
    const runId = (await current.json()).sharpness.run_id;
    const runUrl = captureUrl + '/' + runId;
    const stopUrl = runUrl + '/stop';
    const stopKey = new URL(captureUrl).pathname + '/sharpness/stop';

    const requests = [];
    let reloaded = false;
    let sentWrongReceipt = false;

    function markReload(frame) {
        if (frame === page.mainFrame()) {
            reloaded = true;
        }
    }

    async function interruptStop(route) {
        requests.push(route.request());

        if (!reloaded) {
            await route.abort('failed');
        } else if (!sentWrongReceipt) {
            sentWrongReceipt = true;
            const wrongReceipt = {
                run_id: randomUUID(),
                state: 'Finalized',
                cleanup_required: false
            };
            await route.fulfill({json: wrongReceipt});
        } else {
            await route.continue();
        }
    }

    await page.route('**/capture/*/stop', interruptStop);
    try {
        const missed = page.waitForEvent('requestfailed', function lostStop(request) {
            return request.url() === stopUrl;
        });
        await focus.getByRole('button', {name: 'Stop', exact: true}).click();
        await missed;
        await focus.getByText('Waiting for confirmed stop', {exact: true}).waitFor();
        const pending = await page.evaluate(function pendingStop(key) {
            return sessionStorage.getItem(key);
        }, stopKey);
        assert.equal(pending, runId);

        const interrupted = await page.request.get(runUrl);
        const unconfirmed = await interrupted.json();
        assert.equal(unconfirmed.stop_requested, false);

        const stopped = page.waitForResponse(async function confirmedStop(response) {
            if (response.url() !== stopUrl || !response.ok()) {
                return false;
            }

            const snapshot = await response.json();
            const sameRunStopped = snapshot.run_id === runId && snapshot.state === 'Finalized';
            return sameRunStopped && !snapshot.cleanup_required;
        });
        page.on('framenavigated', markReload);
        const [, receipt] = await Promise.all([page.reload(), stopped]);
        assert.equal((await receipt.json()).outcome, 'abort');

        await page.waitForFunction(function clearedPendingStop(key) {
            return sessionStorage.getItem(key) === null;
        }, stopKey);
        assert.equal(await focus.count(), 0);
        assert.ok(requests.length >= 3);

        for (const request of requests) {
            assert.equal(request.url(), stopUrl);
            assert.deepEqual(request.postDataJSON(), {sharpness: true});
        }
    } finally {
        page.off('framenavigated', markReload);
        await page.unroute('**/capture/*/stop', interruptStop);
    }

    await page.getByRole('button', {name: 'Utilities', exact: true}).click();
    await page.getByRole('menuitem', {name: 'Sharpness', exact: true}).click();
    await focus.getByText(/^abort ·/).waitFor();
    await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
    await focus.waitFor({state: 'detached'});
}

async function verifyRestoredFocusCamera(page, example, root) {
    const directory = await mkdtemp(path.join(root, 'two-camera-'));
    await cp(example, directory, {recursive: true});
    const manifest = path.join(directory, 'project.json');
    const project = JSON.parse(await readFile(manifest, 'utf8'));
    const catalog = require('./fixtures/catalog.json');
    const device = catalog.cameraDevices[1];
    const assignment = {...project.cameras[0], slot: 'cam3', deviceId: device.id};
    project.id = 'p-' + randomUUID().replaceAll('-', '');
    project.name = 'Two-camera sharpness ' + project.id;
    project.setupRecords.cameraDevices.push(device);
    project.cameras.push(assignment);
    project.synchronizer.outputs[5] = 'camera-3';

    const devices = path.join(directory, 'devices');
    const first = JSON.parse(await readFile(path.join(devices, 'cam0.json'), 'utf8'));
    await writeFile(path.join(devices, 'cam3.json'), JSON.stringify({...first, ...assignment}));
    await writeFile(manifest, JSON.stringify(project));
    const opened = await page.request.post(new URL('/api/projects/open', page.url()).href, {
        data: {path: directory}
    });
    assert.equal(opened.status(), 200, await opened.text());
    await page.goto(new URL('/?project=' + project.id, page.url()).href);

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

async function verifyTiming(page, origin) {
    const vendor = origin + '/static/vendor/';
    const manifest = await (await page.request.get(vendor + 'manifest.sha256')).text();
    for (const name of ['ChartLibrary.js', 'uPlot.iife.min.js', 'uPlot.min.css', 'uPlot.LICENSE.txt']) {
        const response = await page.request.get(vendor + 'uPlot/' + name);
        assert.equal(response.status(), 200);
        const hash = createHash('sha256').update(await response.body()).digest('hex');
        assert.ok(manifest.includes(`${hash}  uPlot/${name}`));
    }

    await page.evaluate(
        async function observeChart() {
            const {default: load} = await import('/static/vendor/uPlot/ChartLibrary.js');
            window.originalChart = await load();
            window.uPlot = new Proxy(
                window.originalChart,
                {
                    construct: function captureChart(Chart, args) {
                        window.chart = new Chart(...args);
                        return window.chart;
                    }
                }
            );
        }
    );

    const reply = page.waitForResponse('**/capture/timing');
    await page.getByRole('button', {name: /^Utilities$/}).click();
    await page.getByRole('menuitem', {name: 'Visualize Timing'}).click();
    const timing = await (await reply).json();
    const dialog = page.locator('html-import.oc-timing');
    await dialog.locator('canvas').waitFor();
    const [axis, ...rows] = await page.evaluate(
        function plottedValues() {
            return window.chart.data;
        }
    );
    assert.equal(rows.length, timing.outputs.length);
    for (const [index, levels] of rows.entries()) {
        const edges = [];
        for (let i = 1; i < axis.length; i++) {
            if (levels[i] !== levels[i - 1]) {
                edges.push(axis[i]);
            }
        }
        const pulse = timing.pulse_params[`channel_${index + 1}`];
        const expected = pulse.data.map(
            function toMicroseconds(time) {
                return time * 1e6;
            }
        );
        assert.deepEqual(edges, expected);
    }

    const pulses = timing.pulse_params;
    assert.deepEqual(pulses.channel_5.data, [0, 100e-6, 365e-6, 465e-6]);
    assert.deepEqual(pulses.channel_2.data, [299.5e-6, 329.5e-6]);
    assert.deepEqual(pulses.channel_4.data, [399.5e-6, 429.5e-6]);

    const period = timing.clock_params.period * 1e6;
    assert.ok(axis.at(-1) < period);
    await dialog.getByLabel('Used channels only').check();
    const labels = dialog.locator('.oc-timing-row strong');
    assert.deepEqual(await labels.allTextContents(), [
        'Channel 1', 'Channel 2', 'Channel 3', 'Channel 4', 'Channel 5'
    ]);
    await dialog.getByLabel('Full period').check();
    const end = await page.evaluate(
        function extent() {
            return window.chart.data[0].at(-1);
        }
    );
    assert.equal(end, period);

    await dialog.getByLabel('Cursor A (µs)').fill('1.25');
    await dialog.getByLabel('Cursor B (µs)').fill('4.75');
    assert.match(await dialog.locator('output').innerText(), /3\.5 µs/);
    const overlay = dialog.locator('.u-over');
    const bounds = await overlay.boundingBox();
    await page.mouse.move(bounds.x + 12, bounds.y + (bounds.height * 0.9));
    await dialog.getByText(/Leading .*Trailing .*Trigger width/).waitFor();

    const size = page.viewportSize();
    await page.setViewportSize({
        width: 700,
        height: 700
    });
    await page.waitForFunction(
        function chartResized() {
            return window.chart.width < 700;
        }
    );
    await page.keyboard.press('Escape');
    await dialog.waitFor({state: 'detached'});
    await page.setViewportSize(size);
    const destroyed = await page.evaluate(
        function restoreChart() {
            const removed = window.chart.root.parentElement === null;
            window.uPlot = window.originalChart;
            delete window.originalChart;
            delete window.chart;
            return removed;
        }
    );
    assert.ok(destroyed);
}

async function verifyInstalledWorkspace(url, example) {
    const target = new URL(url);
    assert.equal(target.hostname, '127.0.0.1');
    const browser = await chromium.launch({
        executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE,
        headless: true
    });

    try {
        const context = await browser.newContext();
        const page = await context.newPage();
        const listing = await (await page.request.get(target.origin + '/api/projects')).json();
        assert.equal(listing.demo, true);
        await mkdir(listing.root.path, {recursive: true});
        const directory = await mkdtemp(path.join(listing.root.path, 'installed-capture-'));
        await cp(example, directory, {recursive: true});
        const registered = await page.request.post(target.origin + '/api/projects/open', {
            data: {path: directory}
        });
        assert.equal(registered.status(), 200, await registered.text());
        target.searchParams.set('project', (await registered.json()).project.id);
        await page.goto(target.href);
        await page.waitForFunction(function loadedDemo() {
            return document.title === 'Jet experiment · OpenCapture';
        });

        const id = new URL(page.url()).searchParams.get('project');
        const projectUrl = target.origin + '/api/projects/' + encodeURIComponent(id);
        const workspace = await (await page.request.get(projectUrl)).json();
        assert.equal(workspace.demo, true);
        await openPiv(page);
        await page.getByLabel('Interframe time (µs)', {exact: true}).fill('100');
        await page.getByRole('spinbutton', {name: 'Pair count'}).fill('2');
        await page.getByRole('spinbutton', {name: 'Rep. frequency (Hz)'}).fill('5');
        await page.getByRole('checkbox', {name: 'Save TIFFs'}).check();

        await closePiv(page);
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

        await openPiv(page);
        await page.getByRole('button', {name: /^Send$/}).click();
        const apply = page.locator('html-import.oc-message').filter({
            hasText: 'Synchronizer settings'
        });
        await apply.getByText('Simulated sequence ready').waitFor();
        await apply.getByRole('button', {name: 'Close', exact: true}).last().click();

        const current = await page.request.get(projectUrl + '/capture/current');
        assert.deepEqual(await current.json(), {});

        const saved = await page.request.get(projectUrl);
        const project = (await saved.json()).project;
        assert.equal(project.acquisition.onOvertrigger, 'continue');

        await closePiv(page);
        await verifyTiming(page, target.origin);
        await openPiv(page);

        const start = page.getByRole('button', {name: 'Start Capture', exact: true});
        await verifyLostCaptureStart(page, start);
        await openPiv(page);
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

        await openPiv(page);
        await page.getByRole('spinbutton', {name: 'Pair count'}).fill('100');
        await verifyCompetingCapture(page, start, projectUrl, true);
        await openPiv(page);
        await verifyCompetingCapture(page, start, projectUrl, false);
        await openPiv(page);
        await verifyActiveCaptureStop(page, start);
        await verifyStopRecovery(page, projectUrl);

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
        await verifyEarlyFocusCloseAfterReload(page, focus);
        await verifySharpnessStopAfterReload(page, focus, projectUrl);
        await verifyRestoredFocusCamera(page, example, listing.root.path);
        console.log(dataset);
    } finally {
        await browser.close();
    }
}

const example = process.argv[3] ?? path.join(__dirname, '../opencapture/samples/jet-experiment');
verifyInstalledWorkspace(process.argv[2], example).catch(function reportFailure(error) {
    console.error(error);
    process.exitCode = 1;
});
