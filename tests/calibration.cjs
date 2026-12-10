const assert = require('node:assert/strict');
const {createHash, randomUUID} = require('node:crypto');
const {mkdtemp, mkdir, rm} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {chromium} = require('playwright');
const {startHost, openMenuCommand} = require('./browser-host.cjs');

test('calibration preview, timed and triggered groups, review, removal and confirmed exit', async function calibration(t) {
    const root = await mkdtemp(path.join(tmpdir(), 'opencapture-calibration-'));
    let host;
    let browser;
    t.after(async function cleanup() {
        await browser?.close();
        await host?.stop();
        await rm(root, {recursive: true, force: true});
    });
    host = await startHost(root);
    browser = await chromium.launch({executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE, headless: true});
    const page = await browser.newPage({viewport: {width: 1280, height: 720}});
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', function record(error) {
        errors.push(error.message);
    });
    const previews = [];
    page.on(
        'request',
        function recordPreview(request) {
            const path = new URL(request.url()).pathname;
            if (path.includes('/calibration/') && path.includes('/preview/')) {
                previews.push(request.method() + ' ' + path.split('/').pop());
            }
        }
    );

    const projectUrl = host.url + '/api/projects/jet-experiment';
    const discovered = await (await page.request.get(projectUrl + '/devices')).json();
    const current = discovered.project;
    const cameras = [...current.cameras, {deviceId: 'gentl-cti:demo:fixture.cti:USB3:40192002:Basler:40192002', profileId: 'camera-a2a1920-160umbas', slot: 'cam1'}];
    const id = cameras[1].deviceId;
    const peer = discovered.opensync.cameraDevices.find(function isPeer(device) {
        return device.id === id;
    });
    const updated = await page.request.put(projectUrl + '/cameras', {
        data: {
            revision: current.revision,
            cameras,
            selectedIdentities: {[id]: peer.selectionIdentity}
        }
    });
    assert.ok(updated.ok());
    const workspace = await updated.json();
    const configured = await page.request.put(
        projectUrl + '/roi',
        {
            data: {
                revision: workspace.project.revision,
                roi: {
                    slot: 'cam1',
                    deviceId: 'gentl-cti:demo:fixture.cti:USB3:40192002:Basler:40192002',
                    bounds: null,
                    exposureUs: 550
                }
            }
        }
    );
    assert.ok(configured.ok());

    await page.clock.install();
    await page.goto(host.url);

    async function waitPastSessionTimeout(modal, retained) {
        const decision = modal.getByRole('button').first();
        await decision.waitFor();

        // Advance past 150 seconds in steps so every heartbeat reaches Flask.
        for (let step = 0; step < 4; step++) {
            const heartbeat = page.waitForResponse(
                function isSessionStatus(reply) {
                    return reply.request().method() === 'GET' &&
                        /\/calibration\/[0-9a-f-]{36}$/.test(reply.url());
                }
            );
            await page.clock.fastForward(40000);
            const status = await heartbeat;
            assert.ok(status.ok());
            assert.equal((await status.json()).groups.length, retained);
        }

        assert.ok(await decision.isVisible());
    }

    const dialog = page.locator('html-import.oc-calibration');
    async function assertControlsFit() {
        const fits = await dialog.evaluate(function measureWindow(host) {
            const body = host.shadowRoot.querySelector('[part="body"]');
            const settings = host.querySelector('.cal-settings');
            return body.scrollHeight <= body.clientHeight + 1 &&
                settings.getBoundingClientRect().bottom <= body.getBoundingClientRect().bottom + 1;
        });
        assert.ok(fits, 'Calibration settings should be visible without scrolling.');

        const header = dialog.locator('.ws-preview-toolbar');
        assert.equal(await header.locator(':scope > *').count(), 4);
        const bounds = await header.evaluate(
            function measureHeader(bar) {
                const style = getComputedStyle(bar);
                const rect = bar.getBoundingClientRect();
                return {
                    left: rect.left + parseFloat(style.borderLeftWidth) + parseFloat(style.paddingLeft),
                    right: rect.right - parseFloat(style.borderRightWidth) - parseFloat(style.paddingRight),
                    bottom: rect.bottom,
                    gap: parseFloat(style.columnGap)
                };
            }
        );
        const heading = await header.getByRole('heading').boundingBox();
        const source = await header.locator('[data-role="source"]').boundingBox();
        const selector = await camera.boundingBox();
        const button = await software.boundingBox();
        const surface = await dialog.locator('.ws-preview').boundingBox();

        assert.ok(bounds.bottom <= surface.y + 1);
        assert.ok(Math.abs(heading.x - bounds.left) < 1);
        assert.ok(heading.x + heading.width < source.x);
        assert.ok(Math.abs(source.x + source.width + bounds.gap - selector.x) < 1);
        assert.ok(Math.abs(selector.x + selector.width + bounds.gap - button.x) < 1);
        assert.ok(Math.abs(button.x + button.width - bounds.right) < 1);
        for (const item of [source, selector, button]) {
            assert.ok(Math.abs(item.y + item.height / 2 - heading.y - heading.height / 2) < 1);
        }
    }

    const camera = dialog.getByLabel('Preview camera');
    const rate = dialog.getByLabel('Rate (Hz)');
    const exposure = dialog.getByLabel('Exposure (µs)');
    const timed = dialog.getByRole('radio', {name: 'Timed', exact: true});
    const onTrigger = dialog.getByRole('radio', {name: 'On trigger'});
    const retain = dialog.getByRole('checkbox', {name: 'Retain in RAM', exact: true});
    const start = dialog.getByRole('button', {name: 'Start', exact: true});
    const stop = dialog.getByRole('button', {name: 'Stop', exact: true});
    const error = page.locator('html-import.oc-error');
    const groupRows = dialog.locator('.cal-groups button');
    const image = dialog.getByRole('img');
    const title = dialog.locator('[data-role="frame-title"]');
    const selected = dialog.locator('.cal-groups [aria-pressed="true"]');
    const software = dialog.getByRole('button', {name: 'Software Trigger'});
    const prompt = dialog.getByText('Click Software Trigger to preview this camera.');

    async function grabPreview() {
        const slot = await camera.inputValue();
        const reply = page.waitForResponse('**/calibration/*/preview/' + slot);
        await software.click();
        const response = await reply;
        assert.ok(response.ok());
        await dialog.locator('[data-action="software-trigger"]:enabled').waitFor();
        await image.waitFor();
        assert.equal(await title.textContent(), 'Preview');
        assert.equal(await selected.count(), 0);
        assert.equal(await camera.inputValue(), slot);
        assert.equal(await dialog.locator('[data-role="source"]').textContent(), 'Fixture cameras');

        const displayed = await image.evaluate(
            async function digestFrame(img) {
                await img.decode();
                const frame = await fetch(img.src);
                const digest = await crypto.subtle.digest('SHA-256', await frame.arrayBuffer());
                return Array.from(new Uint8Array(digest));
            }
        );
        const expected = createHash('sha256').update(await response.body()).digest();
        assert.deepEqual(Buffer.from(displayed), expected);
        return image.getAttribute('src');
    }

    async function assertReleased(url) {
        const released = await page.evaluate(
            async function cannotReadFrame(src) {
                try {
                    await fetch(src);
                    return false;
                } catch {
                    return true;
                }
            },
            url
        );
        assert.ok(released, 'Superseded frames should be released.');
    }

    async function assertEmptyPreview() {
        await prompt.waitFor();
        assert.equal(await title.textContent(), 'Preview');
        assert.equal(await image.count(), 0);
        assert.equal(await selected.count(), 0);
    }

    async function calibrationFiles() {
        const files = await page.request.get(projectUrl + '/files?path=calibration');
        assert.ok(files.ok());
        return (await files.json()).entries;
    }

    async function previewPixels() {
        return image.evaluate(
            async function readPreview(img) {
                await img.decode();
                const canvas = document.createElement('canvas');
                canvas.width = img.naturalWidth;
                canvas.height = img.naturalHeight;
                canvas.getContext('2d').drawImage(img, 0, 0);
                return canvas.toDataURL();
            }
        );
    }

    const tree = page.locator('#project-tree');
    await tree.getByText('calibration', {exact: true}).click();
    await tree.getByRole('button', {name: 'Capture Calibration Images'}).click();
    await dialog.getByText('Fixture cameras', {exact: true}).waitFor();
    await prompt.waitFor();
    await assertControlsFit();
    assert.equal(await title.textContent(), 'Preview');
    assert.equal(await dialog.getByRole('button', {name: /^(Preview|Back)$/}).count(), 0);
    assert.deepEqual(await dialog.locator('.cal-review-actions button').allTextContents(), ['Remove…']);
    assert.deepEqual(previews, []);
    const firstPreview = await grabPreview();
    assert.notEqual(await grabPreview(), firstPreview);
    await assertReleased(firstPreview);
    const cam0 = await previewPixels();
    assert.ok(await timed.isChecked());
    assert.ok(await retain.isChecked());
    await retain.uncheck();
    assert.equal(await rate.inputValue(), '1');
    assert.equal(await groupRows.count(), 0);
    await camera.selectOption('cam1');
    assert.equal(await exposure.count(), 0);
    await rate.fill('3');
    await rate.press('Tab');
    await page.clock.fastForward(4000);
    await prompt.waitFor();
    assert.equal(await image.count(), 0);
    assert.deepEqual(previews, ['POST cam0', 'POST cam0']);

    const previous = await grabPreview();
    const cam1 = await previewPixels();
    assert.notEqual(cam0, cam1);
    await camera.selectOption('cam0');
    await assertEmptyPreview();
    await assertReleased(previous);
    await camera.selectOption('cam1');
    await assertEmptyPreview();
    assert.deepEqual(await calibrationFiles(), []);
    assert.equal(await groupRows.count(), 0);

    await page.setViewportSize({width: 844, height: 390});
    await assertControlsFit();
    await page.setViewportSize({width: 1280, height: 720});
    await page.route('**/calibration/*/retain', function failToggle(route) {
        return route.fulfill({status: 503, json: {error: 'Recording setting unavailable'}});
    }, {times: 1});
    await retain.click();
    await error.getByText('Recording setting unavailable').waitFor();
    await error.getByRole('button', {name: 'OK'}).click();
    assert.equal(await retain.isChecked(), false);
    assert.equal(await camera.inputValue(), 'cam1');
    assert.equal(await rate.inputValue(), '3');
    await dialog.getByLabel('Z position (optional)').fill('-1.5');
    await dialog.getByLabel('Z position (optional)').press('Tab');
    await start.click();
    await dialog.getByText('Acquiring', {exact: true}).waitFor();
    assert.ok(await software.isDisabled());
    await image.waitFor();
    assert.equal(await groupRows.count(), 0);
    await retain.check();
    await groupRows.first().waitFor();
    await retain.uncheck();

    // Let a running frame lookup reach the host only after Stop.
    let resumeFrame;
    const stopped = new Promise(
        function waitForStop(resolve) {
            resumeFrame = resolve;
        }
    );
    await page.route(
        '**/calibration/*/frame/cam1',
        async function delayFrame(route) {
            await stopped;
            await route.fallback();
        },
        {times: 1}
    );
    const delayed = await page.waitForRequest('**/calibration/*/frame/cam1');
    await stop.click();
    await dialog.getByText('Ready', {exact: true}).waitFor();
    resumeFrame();
    assert.equal((await delayed.response()).status(), 204);
    assert.equal(await rate.inputValue(), '3');
    const count = await groupRows.count();
    assert.equal(await dialog.locator('.cal-groups [data-number="1"]').count(), 1);
    await page.waitForTimeout(1150);
    assert.equal(await groupRows.count(), count);
    await assertEmptyPreview();
    assert.deepEqual(previews, ['POST cam0', 'POST cam0', 'POST cam1']);

    await onTrigger.check();
    const fire = dialog.getByRole('button', {name: 'Trigger', exact: true});
    assert.ok(await fire.isDisabled());
    await start.click();
    await dialog.getByText('Armed', {exact: true}).waitFor();
    assert.ok(await software.isDisabled());
    await fire.click();
    await image.waitFor();
    assert.equal(await groupRows.count(), count);
    await retain.check();
    await fire.click();
    await groupRows.nth(count).waitFor();
    await stop.click();
    const beforeReview = await grabPreview();
    await groupRows.first().click();
    await assertReleased(beforeReview);
    await image.waitFor();
    const selectedLabel = await dialog.locator('[data-role="frame-title"]').textContent();
    assert.match(selectedLabel, /^Capture [0-9]{5}$/);
    await camera.selectOption('cam0');
    await image.waitFor();
    const firstSource = await image.getAttribute('src');
    await camera.selectOption('cam1');
    await image.waitFor();
    const reviewed = await image.getAttribute('src');
    assert.notEqual(reviewed, firstSource);

    await page.route(
        '**/calibration/*/preview/cam1',
        async function rejectPreview(route) {
            assert.ok(await dialog.locator('[data-action="software-trigger"]').isDisabled());
            await route.fulfill({
                status: 503,
                json: {error: 'Preview unavailable'}
            });
        },
        {times: 1}
    );
    await software.click();
    await error.getByText('Preview unavailable').waitFor();
    await error.getByRole('button', {name: 'OK'}).click();
    assert.equal(await camera.inputValue(), 'cam1');
    assert.equal(await groupRows.count(), count + 1);
    assert.equal(await dialog.locator('[data-role="frame-title"]').textContent(), selectedLabel);

    assert.equal(await image.getAttribute('src'), reviewed);
    assert.equal(await groupRows.first().getAttribute('aria-pressed'), 'true');

    const fresh = await grabPreview();
    assert.notEqual(fresh, beforeReview);
    await assertReleased(reviewed);
    assert.equal(await groupRows.count(), count + 1);
    assert.deepEqual(await calibrationFiles(), []);

    await page.route(
        '**/calibration/*/preview/cam1',
        function sendBrokenFrame(route) {
            return route.fulfill({
                contentType: 'image/png',
                body: 'incomplete'
            });
        },
        {times: 1}
    );
    await software.click();
    await error.getByRole('button', {name: 'OK'}).click();
    assert.equal(await image.getAttribute('src'), fresh);
    assert.equal(await selected.count(), 0);

    await groupRows.first().click();
    await image.waitFor();

    if (process.env.OPENCAPTURE_SCREENSHOTS) {
        await mkdir(process.env.OPENCAPTURE_SCREENSHOTS, {recursive: true});
        await page.screenshot({path: path.join(process.env.OPENCAPTURE_SCREENSHOTS, 'calibration.png')});
    }
    const remove = dialog.getByRole('button', {name: 'Remove…', exact: true});
    await remove.click();
    const confirm = page.locator('html-import.oc-message');
    await confirm.getByText('Remove ' + selectedLabel.toLowerCase() + ' from all cameras?').waitFor();
    await confirm.getByRole('button', {name: 'Cancel'}).click();
    assert.equal(await groupRows.count(), count + 1);
    await remove.click();
    await confirm.getByRole('button', {name: 'Remove', exact: true}).click();
    await assertEmptyPreview();
    assert.equal(await groupRows.count(), count);

    const save = dialog.getByRole('button', {name: 'Save', exact: true});
    await save.click();
    await waitPastSessionTimeout(confirm, count);
    await confirm.getByRole('button', {name: 'Cancel'}).click();
    assert.equal(await groupRows.count(), count);
    assert.deepEqual(await calibrationFiles(), []);

    await page.route(
        '**/calibration/*/save',
        function rejectSave(route) {
            return route.fulfill({
                status: 503,
                json: {error: 'Save unavailable'}
            });
        },
        {times: 1}
    );
    await save.click();
    await confirm.getByRole('button', {name: 'Save', exact: true}).click();
    await error.getByText('Save unavailable').waitFor();
    await waitPastSessionTimeout(error, count);
    await error.getByRole('button', {name: 'OK'}).click();

    await save.click();
    await waitPastSessionTimeout(confirm, count);
    await confirm.getByRole('button', {name: 'Save', exact: true}).click();
    await dialog.getByText(/^cam1_cal_\d+_z-1\.5mm\.tiff$/).waitFor();
    assert.ok(await remove.isDisabled());
    assert.ok(await save.isDisabled());
    assert.equal(await groupRows.count(), count);

    await start.click();
    await dialog.getByText('Armed', {exact: true}).waitFor();
    let rejectStop = true;
    await page.route('**/calibration/*/stop', async function interrupt(route) {
        if (rejectStop) {
            rejectStop = false;
            await route.fulfill({status: 503, contentType: 'application/json', body: '{"error":"Stop unconfirmed"}'});
        } else {
            await route.continue();
        }
    });
    await timed.click();
    await error.getByText('Stop unconfirmed').waitFor();
    await error.getByRole('button', {name: 'OK'}).click();
    assert.equal(await camera.inputValue(), 'cam1');
    assert.ok(await onTrigger.isChecked());
    assert.ok(await retain.isChecked());
    await timed.check();
    await dialog.getByText('Ready', {exact: true}).waitFor();
    assert.equal(await rate.inputValue(), '3');
    await onTrigger.check();
    await retain.uncheck();
    await start.click();
    await dialog.getByText('Armed', {exact: true}).waitFor();
    await page.route('**/calibration/*/close', async function failExit(route) {
        await route.fulfill({status: 503, contentType: 'application/json', body: '{"error":"Stop unconfirmed"}'});
    }, {times: 1});
    await dialog.getByRole('button', {name: 'Exit'}).click();
    await error.getByText('Stop unconfirmed').waitFor();
    await error.getByRole('button', {name: 'OK'}).click();
    await dialog.getByRole('button', {name: 'Exit'}).click();
    await dialog.waitFor({state: 'detached'});
    const savedFrame = tree.getByRole('button', {name: /^cam0_cal_\d+_z-1\.5mm\.tiff$/}).first();
    await savedFrame.click();
    const viewer = page.getByRole('region', {name: 'Image Viewer'});
    await viewer.getByRole('img', {name: await savedFrame.innerText()}).waitFor();

    await openMenuCommand(page, 'Acquisition', 'Calibration Images');
    await dialog.getByText(/^cam0_cal_\d+_z-1\.5mm\.tiff$/).waitFor();
    await assertControlsFit();
    const savedFiles = await calibrationFiles();
    await camera.selectOption('cam1');
    await image.waitFor();
    const savedSource = await image.getAttribute('src');
    await grabPreview();
    await assertReleased(savedSource);

    // Finish a saved frame lookup only after its replacement is displayed.
    let resumeReview;
    const replaced = new Promise(
        function waitForPreview(resolve) {
            resumeReview = resolve;
        }
    );
    const savedLookup = '**/calibration/saved/frame/cam1?*';
    await page.route(
        savedLookup,
        async function delayReview(route) {
            await replaced;
            await route.fallback();
        },
        {times: 1}
    );
    const lookup = page.waitForRequest(savedLookup);
    await groupRows.first().click();
    const pendingReview = await lookup;
    const replacement = await grabPreview();
    const nextPoll = page.waitForResponse(/\/calibration\/[0-9a-f-]{36}$/);
    resumeReview();
    const lateFrame = await pendingReview.response();
    assert.ok(lateFrame.ok());
    assert.ok((await nextPoll).ok());

    assert.deepEqual(await calibrationFiles(), savedFiles);
    assert.equal(await image.getAttribute('src'), replacement);
    assert.equal(await camera.inputValue(), 'cam1');
    assert.equal(await dialog.locator('[data-role="frame-title"]').textContent(), 'Preview');
    assert.ok(await retain.isChecked());
    assert.equal(await groupRows.count(), count);
    await dialog.getByRole('button', {name: 'Exit'}).click();
    await dialog.waitFor({state: 'detached'});
    await page.route('**/calibration/*', function disconnect(route) {
        return route.fulfill({
            status: 503,
            json: {error: 'Cameras disconnected'}
        });
    }, {times: 1});
    await openMenuCommand(page, 'Acquisition', 'Calibration Images');
    await error.getByText('Cameras disconnected').waitFor();
    await error.getByRole('button', {name: 'OK'}).click();
    await dialog.getByText('Saved images only').waitFor();
    await image.waitFor();
    assert.equal(await groupRows.count(), count);
    assert.ok(await start.isDisabled());
    assert.ok(await software.isDisabled());
    await dialog.getByText(/^cam0_cal_\d+_z-1\.5mm\.tiff$/).waitFor();

    const writer = projectUrl + '/calibration/' + randomUUID();
    async function captureAction(action, data = {}) {
        const reply = await page.request.post(writer + action, {data});
        assert.ok(reply.ok());
        return reply.json();
    }

    await captureAction('');
    await captureAction('/settings', {
        z: 2,
        units: 'mm'
    });
    await captureAction('/start', {
        mode: 'triggered',
        rate: 1
    });
    for (let index = 0; index < count; index++) {
        await captureAction('/trigger');
    }

    await captureAction('/stop');
    await captureAction('/save');
    await captureAction('/close');

    await camera.selectOption('cam1');
    await dialog.getByText(/^cam1_cal_\d+_z2mm\.tiff$/).waitFor();
    await image.waitFor();
    assert.match(await groupRows.first().innerText(), /Z 2 mm/);
    await dialog.getByRole('button', {name: 'Exit'}).click();
    await dialog.waitFor({state: 'detached'});
    assert.deepEqual(previews, ['POST cam0', 'POST cam0', ...Array(7).fill('POST cam1')]);

    await t.test(
        'saved cam0 stays reviewable after reassignment to cam1 without a synchronizer',
        async function reviewAfterReassignment() {
            async function updateAssignment(key, value) {
                const workspace = await page.request.get(projectUrl);
                assert.ok(workspace.ok());
                const {project} = await workspace.json();

                const data = {
                    revision: project.revision,
                    [key]: value
                };
                const reply = await page.request.put(projectUrl + '/' + key, {data});
                assert.ok(reply.ok());
            }

            await updateAssignment('cameras', current.cameras);
            await captureAction('');
            await captureAction(
                '/start',
                {
                    mode: 'triggered',
                    rate: null
                }
            );
            await captureAction('/trigger');
            await captureAction('/stop');
            await captureAction('/save');
            await captureAction('/close');
            const files = await calibrationFiles();
            assert.equal(files.length, 1);

            const reassigned = {
                ...current.cameras[0],
                slot: 'cam1'
            };
            await updateAssignment('cameras', [reassigned]);
            await updateAssignment(
                'synchronizer',
                {
                    deviceId: null,
                    registrations: []
                }
            );

            const requests = [];
            page.on(
                'request',
                function recordCameraActions(request) {
                    const action = new URL(request.url()).pathname.match(/\/calibration\/[^/]+\/(.+)$/);
                    if (action) {
                        requests.push(request.method() + ' ' + action[1]);
                    }
                }
            );

            await openMenuCommand(page, 'Acquisition', 'Calibration Images');
            await image.waitFor();
            assert.equal(await title.textContent(), 'Capture 00001');
            assert.equal(await dialog.locator('[data-role="source"]').textContent(), 'cam0_cal_00001.tiff');
            assert.deepEqual(await camera.locator('option').allTextContents(), ['cam0', 'cam1']);
            assert.equal(await camera.inputValue(), 'cam0');
            assert.ok(await software.isDisabled());
            assert.ok(await start.isDisabled());

            const reviewed = await image.getAttribute('src');
            await camera.selectOption('cam1');
            await assertEmptyPreview();
            await assertReleased(reviewed);
            assert.equal(await camera.inputValue(), 'cam1');
            assert.ok(await software.isEnabled());
            assert.deepEqual(requests, ['GET frame/cam0']);

            const preview = await grabPreview();
            await groupRows.click();
            await image.waitFor();
            assert.equal(await camera.inputValue(), 'cam0');
            assert.equal(await selected.count(), 1);
            await assertReleased(preview);

            await camera.selectOption('cam1');
            await assertEmptyPreview();
            assert.equal(await groupRows.count(), 1);
            assert.deepEqual(await calibrationFiles(), files);
            assert.deepEqual(requests, ['GET frame/cam0', 'POST preview/cam1', 'GET frame/cam0']);

            await dialog.getByRole('button', {name: 'Exit'}).click();
            await dialog.waitFor({state: 'detached'});
        }
    );

    assert.deepEqual(errors, []);
});
