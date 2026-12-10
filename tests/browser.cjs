const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const {mkdtemp, mkdir, readFile, rm, writeFile} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {chromium} = require('playwright');
const {startHost, openMenuCommand, stubFolderPicker} = require('./browser-host.cjs');

const screenshotDir = process.env.OPENCAPTURE_SCREENSHOTS;

async function screenshot(page, name) {
    if (screenshotDir) {
        await mkdir(screenshotDir, {recursive: true});
        await page.screenshot({path: path.join(screenshotDir, name + '.png')});
    }
}

async function addTestLasers(page, origin) {
    const url = origin + '/api/profiles';
    const library = await (await page.request.get(url)).json();

    const project = await page.request.get(origin + '/api/projects/jet-experiment');
    const {assignedLaser} = await project.json();
    const diode = {id: 'test-diode', name: 'Test diode', kind: 'diode', minSeparationUs: 1};
    let revision = library.revision;

    for (const {id, ...profile} of [assignedLaser, diode]) {
        const saved = await page.request.put(url + '/laserProfiles/' + id, {
            data: {revision, profile}
        });
        assert.equal(saved.status(), 200);
        revision = (await saved.json()).revision;
    }
}

async function verifyLaserProfiles(page) {
    await page.getByRole('button', {name: /^Profiles$/}).click();
    const menu = page.getByRole('menu', {name: 'Profiles'});
    assert.equal(await menu.getByRole('menuitem', {name: /Laser Profiles/}).count(), 1);
    await menu.getByRole('menuitem', {name: 'Laser Profiles…'}).click();

    const dialog = page.locator('html-import.oc-profiles');
    const name = dialog.getByLabel('Profile name', {exact: true});
    const choices = dialog.getByRole('radiogroup', {name: 'Laser type'});
    const flashlamp = choices.getByRole('radio', {name: 'Flashlamp'});
    const diode = choices.getByRole('radio', {name: 'Diode'});
    const oscillators = dialog.getByRole('table', {name: 'Oscillator timing'});
    const duration = dialog.getByRole('heading', {name: 'Pulse duration'});
    const minimum = dialog.getByLabel('Minimum separation (µs)');
    const selected = dialog.getByRole('button', {pressed: true});

    assert.equal(await name.inputValue(), '');
    assert.equal(await selected.count(), 0);
    assert.equal(await choices.getByRole('radio', {checked: true}).count(), 0);
    assert.equal(await minimum.count(), 0);
    await screenshot(page, 'laser-profiles-blank');

    await diode.check();
    assert.ok(await duration.isVisible());
    assert.equal(await minimum.inputValue(), '');
    await diode.press('ArrowLeft');
    assert.ok(await flashlamp.isChecked());
    assert.ok(await oscillators.isVisible());
    assert.equal(await duration.count(), 0);
    assert.equal(await selected.count(), 0);

    await dialog.getByRole('button', {name: 'Simulated flashlamp'}).click();
    assert.equal(await name.inputValue(), 'Simulated flashlamp');
    assert.equal(await selected.innerText(), 'Simulated flashlamp');
    assert.ok(await flashlamp.isChecked());
    assert.equal(await minimum.inputValue(), '10');
    await screenshot(page, 'flashlamp-profiles');

    await dialog.getByRole('button', {name: 'Test diode'}).click();
    assert.equal(await name.inputValue(), 'Test diode');
    assert.equal(await selected.innerText(), 'Test diode');
    assert.ok(await diode.isChecked());
    assert.ok(await duration.isVisible());
    assert.equal(await oscillators.count(), 0);
    assert.equal(await minimum.inputValue(), '1');
    await screenshot(page, 'diode-profiles');

    await flashlamp.check();
    assert.equal(await name.inputValue(), 'Test diode');
    assert.ok(await oscillators.isVisible());
    assert.equal(await minimum.inputValue(), '');
    await diode.check();
    assert.equal(await minimum.inputValue(), '1');
    assert.ok(await dialog.getByRole('button', {name: 'Save Changes'}).isDisabled());
    await dialog.getByRole('button', {name: 'Cancel'}).click();
    await dialog.waitFor({state: 'detached'});

    await openMenuCommand(page, 'Profiles', 'Laser Profiles…');
    assert.equal(await name.inputValue(), '');
    assert.equal(await selected.count(), 0);
    assert.equal(await choices.getByRole('radio', {checked: true}).count(), 0);
    await dialog.getByRole('button', {name: 'Cancel'}).click();
    await dialog.waitFor({state: 'detached'});
}

async function verifyAssignedIllumination(page) {
    await openMenuCommand(page, 'Profiles', 'Laser Profiles…');
    const profiles = page.locator('html-import.oc-profiles');
    await profiles.getByRole('button', {name: 'Test diode', exact: true}).click();
    await profiles.getByRole('radio', {name: 'Flashlamp'}).check();
    await profiles.getByLabel('Profile name', {exact: true}).fill('Replacement flashlamp');
    await profiles.getByRole('button', {name: 'Save Changes'}).click();
    await profiles.waitFor({state: 'detached'});

    const energy = page.locator('input[name="energy"]');
    const duration = page.locator('input[name="diode-duration"]');
    assert.ok(await duration.isEnabled());
    assert.ok(await energy.isDisabled());

    await openMenuCommand(page, 'Acquisition', 'PIV Images');
    await page.getByLabel('Diode pulse duration (µs)').fill('8.5');
    const saved = page.waitForResponse('**/acquisition');
    await page.locator('#capture-save').click();
    const workspace = await (await saved).json();
    assert.equal(workspace.project.acquisition.diodePulseDurationUs, 8.5);
    await page.keyboard.press('Escape');
    await page.locator('html-import.oc-piv').waitFor({state: 'detached'});

    await openMenuCommand(page, 'Utilities', 'Sharpness');
    const focus = page.locator('html-import.oc-sharpness');
    await focus.getByText('Illumination · Test diode', {exact: true}).waitFor();
    await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
    await focus.waitFor({state: 'detached'});

    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    const sync = page.locator('html-import.oc-sync');
    await sync.getByRole('button', {name: 'Save Assignment', exact: true}).click();
    await sync.waitFor({state: 'detached'});
    assert.ok(await energy.isEnabled());
    assert.ok(await duration.isDisabled());

    await openMenuCommand(page, 'Utilities', 'Sharpness');
    await focus.getByText('Illumination · Replacement flashlamp', {exact: true}).waitFor();
    await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
    await focus.waitFor({state: 'detached'});
}

async function verifyInputCapabilities(page) {
    const profile = page.locator('html-import.oc-profiles');
    const assignment = page.locator('html-import.oc-sync');
    const edge = assignment.getByLabel('Trigger input', {exact: true});
    const polarity = assignment.getByLabel('Gate input', {exact: true});
    const triggerVoltage = assignment.getByLabel('Trigger input voltage (V)');
    const gateVoltage = assignment.getByLabel('Gate input voltage (V)');
    const gated = assignment.getByLabel('Channel 1 gated', {exact: true});
    const save = assignment.getByRole('button', {name: 'Save Assignment'});

    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    await edge.selectOption('falling');
    await polarity.selectOption('active-low');
    await triggerVoltage.fill('5');
    await gateVoltage.fill('20');
    await gated.check();
    await save.click();
    await assignment.waitFor({state: 'detached'});

    for (const [trigger, gate] of [[false, true], [false, false], [true, false], [true, true]]) {
        await openMenuCommand(page, 'Profiles', 'Synchronizer Profiles…');
        const externalMinimum = profile.getByLabel('External Trigger, Minimum (Hz)');
        assert.equal(await externalMinimum.inputValue(), '');

        await profile.getByLabel('External trigger', {exact: true}).setChecked(trigger);
        await profile.getByLabel('External gate', {exact: true}).setChecked(gate);
        await profile.getByRole('button', {name: 'Save Changes'}).click();
        await profile.waitFor({state: 'detached'});

        await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
        await edge.waitFor();
        for (const [control, enabled] of [
            [edge, trigger],
            [triggerVoltage, trigger],
            [polarity, gate],
            [gateVoltage, gate],
            [gated, gate],
            [assignment.getByLabel('Channel 1 function'), true],
            [assignment.getByLabel('Channel 1 output mode'), true]
        ]) {
            assert.ok(await control.isVisible());
            assert.equal(await control.isEnabled(), enabled);
        }

        assert.equal(await edge.inputValue(), 'falling');
        assert.equal(await polarity.inputValue(), 'active-low');
        assert.equal(Number(await triggerVoltage.inputValue()), 5);
        assert.equal(Number(await gateVoltage.inputValue()), 20);
        assert.ok(await gated.isChecked());

        await save.click();
        await assignment.waitFor({state: 'detached'});
        await page.reload();
    }
}

async function verifyTriggerLimits(page, projectFile) {
    await openMenuCommand(page, 'Profiles', 'Synchronizer Profiles…');
    const dialog = page.locator('html-import.oc-profiles');
    const minimum = dialog.getByLabel('Internal Trigger, Minimum (Hz)');
    const maximum = dialog.getByLabel('Internal Trigger, Maximum (Hz)');
    const externalMaximum = dialog.getByLabel('External Trigger, Maximum (Hz)');
    const save = dialog.getByRole('button', {name: 'Save Changes'});
    const error = page.locator('html-import.oc-error');

    async function dismissError() {
        await error.locator('.oc-message').waitFor();
        const message = await error.locator('.oc-message').innerText();
        await error.getByRole('button', {name: 'OK'}).click();
        await error.waitFor({state: 'detached'});
        return message;
    }

    assert.equal(await minimum.inputValue(), '0.0625');
    assert.equal(await maximum.inputValue(), '3125000');
    assert.equal(await externalMaximum.inputValue(), '3125000');

    await minimum.fill('0');
    await save.click();
    assert.match(await dismissError(), /positive/);
    assert.equal(await minimum.inputValue(), '0');

    await minimum.fill('13');
    await maximum.fill('12');
    await save.click();
    assert.match(await dismissError(), /Internal Trigger/);
    assert.equal(await minimum.inputValue(), '13');

    await minimum.fill('3');
    await externalMaximum.fill('41');
    await save.click();
    await dialog.waitFor({state: 'detached'});

    await openMenuCommand(page, 'Acquisition', 'PIV Images');
    await page.getByRole('radio', {name: 'Free Run'}).check();
    const frequency = page.getByLabel('Rep. frequency (Hz)');
    await frequency.fill('19');
    const original = await readFile(projectFile, 'utf8');
    for (const action of ['Save', 'Send', 'Start Capture']) {
        const button = page.getByRole(
            'button',
            {
                name: action,
                exact: true
            }
        );
        await button.click();
        const message = await dismissError();
        for (const detail of ['OpenSync', '19 Hz', '3 to 12 Hz']) {
            assert.ok(message.includes(detail), message);
        }

        assert.equal(await frequency.inputValue(), '19');
        assert.equal(await readFile(projectFile, 'utf8'), original);
    }

    await page.getByRole('radio', {name: 'Triggered'}).check();
    await page.getByText(/External Trigger rate.*at most 41 Hz/).waitFor();
    assert.ok(await frequency.isDisabled());
    await page.locator('#capture-save').click();
    await page.getByText('Acquisition settings saved', {exact: true}).waitFor();
    const saved = JSON.parse(await readFile(projectFile, 'utf8'));
    assert.equal(saved.acquisition.triggerMode, 'triggered');
    assert.equal(saved.acquisition.repetitionFrequencyHz, 19);
}

async function verifyExternalTiming(page) {
    const timing = {
        clock_params: {
            trigger_mode: 'TRIG',
            trigger_edge: 'FALL',
            period: 12e-6
        },
        warm_up_triggers: 2,
        trigger_skips: 1,
        outputs: ['camera-0', 'unassigned', 'diode-1'],
        functions: [],
        pulse_params: {
            channel_1: {
                state: true,
                data: [3e-6, 4e-6]
            },
            channel_2: {
                state: false,
                data: []
            },
            channel_3: {
                state: true,
                data: [3.25e-6, 3.75e-6, 8.25e-6, 8.75e-6]
            }
        }
    };
    await page.route(
        '**/capture/timing',
        async function serveExternalSequence(route) {
            await route.fulfill({json: timing});
        },
        {times: 1}
    );
    await page.getByRole('button', {name: 'Utilities', exact: true}).click();
    const utilities = page.getByRole('menu', {name: 'Utilities'});
    assert.equal(await utilities.getByRole('menuitem', {name: /^View sample result/i}).count(), 0);
    await utilities.getByRole('menuitem', {name: 'Visualize Timing'}).click();
    const dialog = page.locator('html-import.oc-timing');
    await dialog.getByText(/External trigger.*Next trigger arrival unknown/).waitFor();
    assert.equal(await dialog.getByLabel('Full period').count(), 0);
    await dialog.getByLabel('Used channels only').check();
    const labels = dialog.locator('.oc-timing-row strong');
    assert.deepEqual(await labels.allTextContents(), ['Channel 1', 'Channel 3']);

    const box = await dialog.locator('.u-over').boundingBox();
    const y = box.y + (box.height * 0.75);
    await page.mouse.move(box.x + (box.width * 0.93), y);
    await dialog.getByText(/Leading 8\.25 µs · Trailing 8\.75 µs · Pulse width 0\.5 µs/).waitFor();
    await page.mouse.down();
    await page.mouse.move(box.x + (box.width * 0.4), y);
    await page.mouse.up();
    const cursor = await dialog.getByLabel('Cursor B (µs)').inputValue();
    assert.ok(Number(cursor) > 3 && Number(cursor) < 4);
    await screenshot(page, 'external-timing');
    await page.keyboard.press('Escape');
    await dialog.waitFor({state: 'detached'});
}

async function verifyInterframeControl(page) {
    const menus = await page.locator('.ws-menu-toggle').allInnerTexts();
    assert.deepEqual(menus.slice(0, 2), ['Projects', 'Acquisition']);
    const viewer = await page.getByRole('region', {name: 'Image Viewer'}).boundingBox();
    assert.ok(viewer.height > page.viewportSize().height - 100);
    assert.equal(await page.locator('#workspace form.ws-capture').count(), 0);

    await page.getByRole('button', {name: 'Acquisition', exact: true}).click();
    const commands = page.getByRole('menu', {name: 'Acquisition'}).getByRole('menuitem');
    assert.deepEqual(await commands.allInnerTexts(), ['PIV Images', 'Calibration Images']);
    await commands.first().click();
    const camera = page.getByRole('region', {name: 'Camera', exact: true});
    await camera.waitFor();
    assert.equal(await camera.getByRole('spinbutton').count(), 3);
    assert.equal(await page.getByRole('region', {name: 'Free Run'}).getByRole('spinbutton').count(), 1);
    assert.equal(await page.getByRole('region', {name: 'Triggered'}).getByRole('spinbutton').count(), 2);

    const mode = page.locator('select[name="mode"]');
    const interframe = page.getByRole(
        'spinbutton',
        {
            name: 'Interframe time (µs)',
            exact: true
        }
    );
    assert.equal(await interframe.inputValue(), '500');
    await interframe.fill('75');
    const start = page.getByRole('button', {name: 'Start Capture', exact: true});
    const rejected = page.locator('html-import.oc-error');
    const projectId = new URL(page.url()).searchParams.get('project');
    const projectUrl = new URL('/api/projects/' + projectId, page.url());
    const initial = await (await page.request.get(projectUrl.href)).json();
    await interframe.press('Enter');
    await start.press('Enter');
    await start.press('Space');
    assert.equal(await rejected.count(), 0);
    const afterKeyboard = await (await page.request.get(projectUrl.href)).json();
    assert.equal(afterKeyboard.project.revision, initial.project.revision);

    await page.getByRole('checkbox', {name: 'Save TIFFs'}).uncheck();
    for (const [label, disabled] of [
        ['Single exposure', true],
        ['Autocorrelation', false],
        ['Double Exposure', false]
    ]) {
        await mode.selectOption({label});
        assert.equal(await page.locator('#spacing-label').innerText(), 'Interframe time (µs)');
        assert.equal(await interframe.isDisabled(), disabled);
        assert.equal(await interframe.inputValue(), '75');
        const countLabel = label === 'Double Exposure' ? 'Pair count' : 'Samples';
        assert.equal(await page.locator('#samples-label').innerText(), countLabel);
    }

    await start.click();
    await rejected.getByText('Enable Save TIFFs to run a recorded capture.', {exact: true}).waitFor();
    const current = await page.request.get(projectUrl.href + '/capture/current');
    assert.deepEqual(await current.json(), {});
    await rejected.getByRole('button', {name: 'OK'}).click();
    await rejected.waitFor({state: 'detached'});

    await interframe.fill('64');
    await page.getByRole('button', {name: 'Send', exact: true}).click();
    assert.equal(await interframe.inputValue(), '64');
    await rejected.getByText('Project saved. Send failed.', {exact: true}).waitFor();
    await rejected.getByRole('button', {name: 'OK', exact: true}).click();
    await rejected.waitFor({state: 'detached'});

    const saved = await (await page.request.get(projectUrl.href)).json();
    assert.equal(saved.project.acquisition.interframeUs, 64);
    await page.keyboard.press('Escape');
    await page.locator('html-import.oc-piv').waitFor({state: 'detached'});
}

async function verifyProjectImages(page, directory) {
    const run = path.join(directory, 'images', 'Bench run');
    const cameraFolder = path.join(run, 'images', 'cam0');
    const piv = path.join(cameraFolder, 'pair A.TIFF');
    const plate = path.join(directory, 'calibration', 'plate #1.tif');
    await mkdir(cameraFolder, {recursive: true});
    await writeFile(path.join(run, 'frames.csv'), [
        'path,camera_slot,acquisition_order',
        'images/cam0/pair A.TIFF,cam0,1'
    ].join('\n'));

    const fixture = [
        'import sys',
        'from PIL import Image',
        'Image.new("L", (3, 2), 42).save(sys.argv[1])',
        'Image.new("I;16", (2, 3), 65535).save(sys.argv[2])'
    ].join('\n');
    execFileSync(process.env.OPENCAPTURE_PYTHON ?? 'python', ['-c', fixture, piv, plate]);
    await page.reload();

    const tree = page.locator('#project-tree');
    const viewer = page.getByRole('region', {name: 'Image Viewer'});
    const image = viewer.locator('img');
    const caption = page.locator('#frame-name');
    const pages = page.context().pages().length;
    await viewer.getByText('Select an image from images or calibration.').waitFor();
    assert.ok(await image.isHidden());
    await page.getByRole('button', {name: 'Preferences'}).click();
    await page.getByRole('menuitemcheckbox', {name: 'Show frame filename'}).click();

    async function checkImage(file, expected) {
        const name = path.basename(file);
        await viewer.getByRole('img', {name, exact: true}).waitFor();
        const displayed = await image.evaluate(function readPixel(img) {
            const canvas = document.createElement('canvas');
            const context = canvas.getContext('2d');
            context.drawImage(img, 0, 0);
            return [img.naturalWidth, img.naturalHeight, context.getImageData(0, 0, 1, 1).data[0]];
        });
        assert.deepEqual(displayed, expected);
        assert.equal(await caption.innerText(), name);
        assert.equal(await tree.locator('[aria-current="true"]').innerText(), name);

        const download = viewer.getByRole('link', {name: 'Download original TIFF'});
        const original = await page.request.get(await download.getAttribute('href'));
        assert.deepEqual(await original.body(), await readFile(file));
    }

    await tree.getByText('Bench run', {exact: true}).click();
    const runFolder = tree.locator('summary').filter({hasText: 'Bench run'}).locator('..');
    await runFolder.getByText('images', {exact: true}).click();
    await runFolder.getByText('cam0', {exact: true}).click();
    const pair = tree.getByRole('button', {name: path.basename(piv)});
    await pair.click();
    await checkImage(piv, [3, 2, 42]);

    await tree.getByText('calibration', {exact: true}).click();
    const calibration = tree.getByRole('button', {name: path.basename(plate)});
    await calibration.press('Enter');
    await checkImage(plate, [2, 3, 255]);
    assert.equal(page.context().pages().length, pages);

    await rm(plate);
    const calibrationFolder = tree.getByText('calibration', {exact: true});
    await calibrationFolder.click();
    await calibrationFolder.click();
    await viewer.getByText('Select an image from images or calibration.').waitFor();
    assert.ok(await image.isHidden());
    await pair.click();
    await checkImage(piv, [3, 2, 42]);
}

async function verifyWorkspace(t) {
    const projectRoot = await mkdtemp(path.join(tmpdir(), 'opencapture-browser-'));
    t.after(
        async function removeFixture() {
            await rm(
                projectRoot,
                {
                    recursive: true,
                    force: true
                }
            );
        }
    );

    let host = await startHost(projectRoot);
    t.after(
        async function stopServer() {
            await host.stop();
        }
    );
    const browser = await chromium.launch(
        {
            executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE,
            headless: true
        }
    );
    t.after(
        async function closeBrowser() {
            await browser.close();
        }
    );

    const page = await browser.newPage(
        {
            viewport: {
                width: 1536,
                height: 1024
            }
        }
    );
    page.setDefaultTimeout(8000);
    const errors = [];
    const remoteRequests = [];
    page.on(
        'pageerror',
        function recordError(error) {
            errors.push(error.message);
        }
    );
    page.on(
        'request',
        function recordNonlocalRequest(request) {
            if (new URL(request.url()).hostname !== '127.0.0.1') {
                remoteRequests.push(request.url());
            }
        }
    );

    await page.goto(host.url);
    await page.waitForFunction(
        function workspaceOpened() {
            return document.title === 'Jet experiment · OpenCapture';
        }
    );
    await openMenuCommand(page, 'Profiles', 'Laser Profiles…');
    const profiles = page.locator('html-import.oc-profiles');
    const available = profiles.getByRole('group', {name: 'Available profiles'});
    const shippedLasers = [
        ['EverGreen 200', 'Flashlamp'],
        ['OpenLDS', 'Diode']
    ];
    for (const [name, kind] of shippedLasers) {
        await available.getByRole(
            'button',
            {
                name,
                exact: true
            }
        ).click();
        assert.equal(await profiles.getByLabel('Profile name').inputValue(), name);
        assert.ok(await profiles.getByRole('radio', {name: kind}).isChecked());
    }

    await profiles.getByRole(
        'button',
        {
            name: 'Cancel',
            exact: true
        }
    ).click();
    await profiles.waitFor({state: 'detached'});

    await addTestLasers(page, host.url);
    await page.reload();

    await screenshot(page, 'workspace');
    await page.getByRole('button', {name: 'notes.md'}).click();
    const projectEditor = page.locator('html-import.oc-project');
    await projectEditor.getByLabel('Project notes').waitFor();
    assert.equal(await projectEditor.getByRole('tab', {name: 'Notes'}).getAttribute('aria-selected'), 'true');
    await projectEditor.getByRole('tab', {name: 'Properties'}).click();
    await screenshot(page, 'project-settings');
    await projectEditor.getByRole('button', {name: 'Cancel'}).click();

    await stubFolderPicker(page, 'load', null);
    const cancelled = page.waitForResponse('**/api/folders/pick/*');
    await openMenuCommand(page, 'Projects', 'Load Project…');
    await cancelled;
    assert.equal(await page.title(), 'Jet experiment · OpenCapture');
    await verifyExternalTiming(page);
    await verifyInterframeControl(page);
    await page.reload();
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    const assignment = page.locator('html-import.oc-sync');
    const laser = assignment.getByLabel('Laser profile', {exact: true});
    const save = assignment.getByRole(
        'button',
        {
            name: 'Save Assignment',
            exact: true
        }
    );
    await save.waitFor();
    await screenshot(page, 'assign-synchronizer');
    const lamp = assignment.getByLabel('Channel 1 gated', {exact: true});
    const qSwitch = assignment.getByLabel('Channel 2 gated', {exact: true});
    const level = assignment.getByLabel('Channel 6 output mode');
    const triggerVoltage = assignment.getByLabel('Trigger input voltage (V)');
    const gateVoltage = assignment.getByLabel('Gate input voltage (V)');
    assert.equal(await lamp.isChecked(), false);
    assert.ok(await qSwitch.isChecked());
    await lamp.check();
    await qSwitch.uncheck();
    await level.selectOption('TTL');
    await triggerVoltage.fill('5.0');
    await gateVoltage.fill('3.3');

    await assignment.getByRole('radio', {name: /OpenSync spare/}).check();
    await laser.selectOption({label: 'EverGreen 200'});
    assert.equal(await laser.inputValue(), 'laser-evergreen');
    await laser.selectOption({label: 'OpenLDS'});
    assert.equal(await laser.inputValue(), 'laser-openlds');

    await laser.selectOption('test-diode');
    await assignment.getByLabel('Gate input', {exact: true}).selectOption('active-high');
    await save.click();
    await assignment.waitFor({state: 'detached'});

    const file = path.join(projectRoot, 'jet-experiment', 'project.json');
    const saved = JSON.parse(await readFile(file, 'utf8'));
    assert.equal(saved.synchronizer.deviceId, 'opensync:SYNC002');
    assert.equal(saved.synchronizer.profileId, 'sync-standard');
    assert.equal(saved.synchronizer.laserProfileId, 'test-diode');
    assert.equal(saved.synchronizer.gate, 'active-high');

    await host.stop();
    host = await startHost(projectRoot);
    await page.goto(host.url + '/?project=jet-experiment');
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    assert.ok(await lamp.isChecked());
    assert.equal(await qSwitch.isChecked(), false);
    assert.equal(await level.inputValue(), 'TTL');
    assert.equal(Number(await triggerVoltage.inputValue()), 5);
    assert.equal(Number(await gateVoltage.inputValue()), 3.3);

    const gateInput = assignment.getByLabel('Gate input', {exact: true});
    await gateInput.selectOption('disabled');
    await gateInput.selectOption('active-low');
    assert.ok(await lamp.isChecked());
    assert.equal(await qSwitch.isChecked(), false);
    await level.selectOption('LVTTL');
    await gateVoltage.fill('20');
    await assignment.getByRole('button', {name: 'Cancel', exact: true}).click();
    await assignment.waitFor({state: 'detached'});
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    assert.equal(await level.inputValue(), 'TTL');
    assert.equal(Number(await gateVoltage.inputValue()), 3.3);
    assert.equal(await laser.inputValue(), 'test-diode');
    assert.ok(await assignment.getByRole('radio', {name: /OpenSync spare/}).isChecked());
    assert.equal(await assignment.getByLabel('Gate input', {exact: true}).inputValue(), 'active-high');

    await laser.selectOption('demo-flashlamp');
    await assignment.getByLabel('Channel 8 function').selectOption('camera-1');
    const conflict = await page.request.put(
        host.url + '/api/projects/jet-experiment/settings',
        {
            data: {
                revision: saved.revision,
                settings: {notes: 'Saved from a second session.'}
            }
        }
    );
    assert.equal(conflict.status(), 200);

    const componentUrl = '**/arcane/components/modal.html';
    const releaseComponent = Promise.withResolvers();
    let saveRequests = 0;
    function countSaveRequests(request) {
        if (request.method() === 'PUT' && request.url().endsWith('/synchronizer')) {
            saveRequests++;
        }
    }
    page.on('request', countSaveRequests);
    await page.route(
        componentUrl,
        async function delayErrorComponent(route) {
            await releaseComponent.promise;
            await route.continue();
        },
        {times: 1}
    );
    const loadingError = page.waitForRequest(componentUrl);
    const rejection = page.waitForResponse(
        function failedAssignment(response) {
            return response.url().endsWith('/synchronizer') && response.status() === 409;
        }
    );
    try {
        await save.click();
        await Promise.all([rejection, loadingError]);
        await page.keyboard.press('Escape');
        await save.dispatchEvent('click');
        assert.ok(await assignment.locator('dialog[open]').isVisible());
        assert.ok(await save.isDisabled());
        assert.ok(await assignment.getByRole('button', {name: 'Cancel'}).isDisabled());
    } finally {
        releaseComponent.resolve();
    }

    const error = page.locator('html-import.oc-error');
    const dismiss = error.getByRole('button', {name: 'OK'});
    await dismiss.waitFor();
    page.off('request', countSaveRequests);
    assert.equal(saveRequests, 1);
    assert.equal(await page.locator('dialog[open]').count(), 2);
    await screenshot(page, 'assignment-error');
    await dismiss.click();
    await error.waitFor({state: 'detached'});
    assert.ok(await assignment.locator('dialog[open]').isVisible());
    assert.equal(await laser.inputValue(), 'demo-flashlamp');
    assert.equal(await assignment.getByLabel('Channel 8 function').inputValue(), 'camera-1');
    assert.ok(
        await save.evaluate(
            function isFocused(control) {
                return document.activeElement === control;
            }
        )
    );
    assert.equal(JSON.parse(await readFile(file, 'utf8')).synchronizer.laserProfileId, 'test-diode');
    await assignment.getByRole('button', {name: 'Cancel'}).click();

    await openMenuCommand(page, 'Projects', 'Create Project…');
    const editor = page.locator('html-import.oc-project');
    await editor.getByLabel('Project name').waitFor();
    await screenshot(page, 'create-project');
    const imageLayout = editor.getByLabel('Image layout', {exact: true});
    assert.ok(await imageLayout.isEnabled());
    assert.equal(await imageLayout.inputValue(), 'Single folder');
    await imageLayout.selectOption('Per camera');
    await editor.getByLabel('Project name').fill('Browser fixture');
    await editor.getByRole('tab', {name: 'Notes'}).click();
    await editor.getByLabel('Project notes').fill('Notes from the sample workspace');
    const createButton = editor.getByRole(
        'button',
        {
            name: 'Create Project',
            exact: true
        }
    );
    let receipt;
    await page.route(
        '**/api/projects',
        async function loseCreateResponse(route) {
            try {
                const reply = await route.fetch();
                const workspace = await reply.json();
                receipt = {
                    status: reply.status(),
                    id: workspace.project?.id
                };
            } finally {
                await route.abort('failed');
            }
        },
        {times: 1}
    );
    await createButton.click();
    await dismiss.waitFor();
    assert.equal(receipt?.status, 201);
    await dismiss.click();
    await error.waitFor({state: 'detached'});
    assert.equal(await editor.getByLabel('Project notes').inputValue(), 'Notes from the sample workspace');

    await editor.getByLabel('Project notes').fill('Changed after the lost response');
    await createButton.click();
    await error.getByText(/already created the project/).waitFor();
    await dismiss.click();
    await error.waitFor({state: 'detached'});
    assert.equal(await editor.getByLabel('Project notes').inputValue(), 'Changed after the lost response');

    await editor.getByLabel('Project notes').fill('Notes from the sample workspace');
    await createButton.click();
    await editor.waitFor({state: 'detached'});
    const createdId = new URL(page.url()).searchParams.get('project');
    assert.equal(createdId, receipt.id);
    const libraryReply = await page.request.get(host.url + '/api/projects');
    const library = await libraryReply.json();
    const matching = library.projects.filter(
        function hasCreatedName(project) {
            return project.name === 'Browser fixture';
        }
    );
    assert.equal(matching.length, 1);
    assert.equal(matching[0].id, createdId);

    const createdFile = path.join(projectRoot, 'Browser fixture', 'project.json');
    const createdProject = JSON.parse(await readFile(createdFile, 'utf8'));
    assert.equal(createdProject.imageLayout, 'Per camera');
    await page.reload();

    await openMenuCommand(page, 'Projects', 'Project Settings…');
    assert.equal(await editor.getByLabel('Project name').inputValue(), 'Browser fixture');
    assert.ok(await imageLayout.isDisabled());
    assert.equal(await imageLayout.inputValue(), 'Per camera');
    const operator = editor.getByLabel('Operator (optional)', {exact: true});
    await operator.fill('Lab operator');
    await editor.getByRole('tab', {name: 'Notes'}).click();
    assert.equal(await editor.getByLabel('Project notes').inputValue(), 'Notes from the sample workspace');
    await editor.getByRole('button', {name: 'Save Changes'}).click();
    await editor.waitFor({state: 'detached'});
    const savedProject = JSON.parse(await readFile(createdFile, 'utf8'));
    assert.equal(savedProject.imageLayout, createdProject.imageLayout);
    assert.equal(savedProject.cameras.length, 0);

    await openMenuCommand(page, 'Utilities', 'Visualize Timing');
    await error.getByText(/Assign a synchronizer/).waitFor();
    await dismiss.click();
    await error.waitFor({state: 'detached'});
    await verifyProjectImages(page, path.dirname(createdFile));

    await page.getByRole('button', {name: 'project.json', exact: true}).click();
    assert.equal(await operator.inputValue(), 'Lab operator');
    assert.ok(await imageLayout.isDisabled());
    assert.equal(await imageLayout.inputValue(), 'Per camera');
    await editor.getByRole('button', {name: 'Cancel'}).click();
    await stubFolderPicker(page, 'load', path.join(projectRoot, 'jet-experiment'));
    await openMenuCommand(page, 'Projects', 'Load Project…');
    await page.waitForURL('**/?project=jet-experiment');
    assert.equal(new URL(page.url()).searchParams.get('project'), 'jet-experiment');
    assert.ok(await page.locator('#project-image').isHidden());
    assert.ok(await page.locator('#image-download').isHidden());

    for (const [item, profile, filename] of [
        ['Camera Profiles…', 'a2A1920-160umBAS', 'camera-profiles'],
        ['Synchronizer Profiles…', 'OpenSync', 'sync-profiles']
    ]) {
        await openMenuCommand(page, 'Profiles', item);
        const profiles = page.locator('html-import.oc-profiles');
        assert.equal(await profiles.getByLabel('Profile name').inputValue(), profile);
        await screenshot(page, filename);
        for (const action of ['New Profile', 'Delete Profile...']) {
            assert.ok(await profiles.getByRole('button', {name: action}).isEnabled());
        }
        assert.ok(await profiles.getByRole('button', {name: 'Save Changes'}).isDisabled());
        await profiles.getByRole(
            'button',
            {
                name: 'Cancel',
                exact: true
            }
        ).last().click();
        await profiles.waitFor({state: 'detached'});
    }

    await verifyLaserProfiles(page);

    await openMenuCommand(page, 'Devices', 'Assign Cameras…');
    const cameras = page.locator('html-import.oc-cameras');
    await cameras.getByLabel('Project slot for 40192002').waitFor();
    await screenshot(page, 'assign-cameras');
    await cameras.getByLabel('Project slot for 40192002').selectOption('cam1');
    await cameras.getByRole('button', {name: 'Save Assignments'}).click();
    await cameras.waitFor({state: 'detached'});
    const updated = JSON.parse(await readFile(file, 'utf8'));
    assert.deepEqual(
        updated.cameras[1],
        {
            deviceId: 'gentl-cti:demo:fixture.cti:USB3:40192002:Basler:40192002',
            profileId: 'camera-a2a1920-160umbas',
            slot: 'cam1'
        }
    );
    await verifyAssignedIllumination(page);
    await verifyInputCapabilities(page);
    await verifyTriggerLimits(page, file);
    assert.deepEqual(errors, []);
    assert.deepEqual(remoteRequests, []);
}

test('projects persist and a rejected save keeps the Arcane assignment draft and focus', verifyWorkspace);
