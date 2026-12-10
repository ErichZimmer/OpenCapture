const assert = require('node:assert/strict');
const {mkdtemp, mkdir, readFile, rm, writeFile} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {chromium} = require('playwright');
const {startHost, openMenuCommand, stubFolderPicker} = require('./browser-host.cjs');

async function openPiv(page) {
    await openMenuCommand(page, 'Acquisition', 'PIV Images');
    await page.locator('html-import.oc-piv').waitFor();
}

async function closePiv(page) {
    await page.keyboard.press('Escape');
    await page.locator('html-import.oc-piv').waitFor({state: 'detached'});
}

async function verifyAcquisition(page, projectFile) {
    await openPiv(page);
    assert.equal(await page.getByLabel('Exposure (µs)', {exact: true}).count(), 0);
    const samples = page.locator('#samples');
    const interframe = page.getByRole(
        'spinbutton',
        {
            name: 'Interframe time (µs)',
            exact: true
        }
    );
    const send = page.getByRole(
        'button',
        {
            name: 'Send',
            exact: true
        }
    );
    const start = page.getByRole(
        'button',
        {
            name: 'Start Capture',
            exact: true
        }
    );
    const savedStatus = page.getByText('Acquisition settings saved', {exact: true});
    const frequency = page.getByRole('spinbutton', {name: 'Rep. frequency (Hz)'});
    assert.equal(await frequency.inputValue(), '1');
    assert.equal(await page.getByLabel('Warm-up triggers').inputValue(), '0');
    assert.equal(await page.getByLabel('Trigger skips').inputValue(), '0');
    assert.equal(await page.getByLabel('Trigger delay (µs)').inputValue(), '0.0');
    const sendLive = page.getByRole('checkbox', {name: 'Send live'});
    assert.ok(await sendLive.isVisible());
    assert.ok(await sendLive.isDisabled());
    assert.equal(await sendLive.isChecked(), false);

    assert.equal(await send.innerText(), 'Send');
    assert.equal(
        await send.getAttribute('title'),
        'Saves settings to project.json and sends timing to the synchronizer without starting acquisition. ' +
        'Shows which commands were accepted or rejected.'
    );

    const settings = JSON.parse(await readFile(projectFile, 'utf8'));
    settings.acquisition.sendLive = true;
    settings.acquisition.sampleCount = 305;
    settings.acquisition.repetitionFrequencyHz = null;
    settings.acquisition.triggerDelayUs = null;
    settings.acquisition.triggerSkips = null;
    settings.acquisition.warmUpTriggers = null;
    await writeFile(projectFile, JSON.stringify(settings), 'utf8');
    const original = await readFile(projectFile, 'utf8');
    await closePiv(page);
    await stubFolderPicker(page, 'load', path.dirname(projectFile));
    const opened = page.waitForResponse('**/api/projects/open');
    await openMenuCommand(page, 'Projects', 'Load Project…');
    assert.equal((await opened).status(), 200);
    await page.waitForFunction(
        function loadedProject() {
            return document.querySelector('#samples').value === '305';
        }
    );
    await openPiv(page);
    assert.ok(await sendLive.isVisible());
    assert.ok(await sendLive.isDisabled());
    assert.equal(await sendLive.isChecked(), false);
    assert.equal(await readFile(projectFile, 'utf8'), original);

    await page.reload();
    await page.waitForFunction(
        function reloadedProject() {
            return document.querySelector('#samples').value === '305';
        }
    );
    await openPiv(page);
    assert.ok(await sendLive.isVisible());
    assert.ok(await sendLive.isDisabled());
    assert.equal(await sendLive.isChecked(), false);
    assert.equal(await readFile(projectFile, 'utf8'), original);

    assert.equal(await frequency.inputValue(), '1');
    assert.equal(await page.getByLabel('Trigger delay (µs)').inputValue(), '0.0');
    await interframe.fill('80');
    await frequency.fill('7.5');
    await page.getByRole('radio', {name: 'Triggered'}).check();
    await page.getByRole('spinbutton', {name: 'Trigger skips'}).fill('0');
    await page.getByRole('spinbutton', {name: 'Trigger delay (µs)'}).fill('0.001');
    await page.getByRole('spinbutton', {name: 'Pulse energy (%)'}).fill('0');
    await page.getByRole('spinbutton', {name: 'Warm-up triggers'}).fill('3');
    await page.getByRole('spinbutton', {name: 'Pair count'}).fill('27');
    await page.getByRole('checkbox', {name: 'Save TIFFs'}).uncheck();
    await interframe.press('Enter');
    await start.press('Enter');
    assert.equal(await readFile(projectFile, 'utf8'), original);

    const writes = [];
    function recordWrite(request) {
        if (request.method() !== 'GET') {
            writes.push([request.method(), new URL(request.url()).pathname]);
        }
    }

    page.on('request', recordWrite);
    const selector = page.getByRole('combobox', {name: 'Capture start'});
    assert.equal(await selector.inputValue(), 'software');
    await selector.selectOption('physical');
    const save = page.getByRole('button', {name: 'Save', exact: true});
    await samples.fill('0');
    await save.click();
    assert.equal(await readFile(projectFile, 'utf8'), original);
    await samples.fill('27');
    await save.click();
    await savedStatus.waitFor();
    page.off('request', recordWrite);
    assert.deepEqual(writes, [['PUT', '/api/projects/' + settings.id + '/acquisition']]);
    const offline = JSON.parse(await readFile(projectFile, 'utf8'));
    assert.equal(offline.acquisition.start, 'physical');
    assert.equal('exposureUs' in offline.acquisition, false);

    await send.click();
    await page.getByText('Project saved. No synchronizer assigned.', {exact: true}).waitFor();
    const sent = JSON.parse(await readFile(projectFile, 'utf8'));
    assert.deepEqual(
        sent.acquisition,
        {
            start: 'physical',
            interframeUs: 80,
            diodePulseDurationUs: null,
            pulseEnergyPercent: 0,
            sampleCount: 27,
            triggerMode: 'triggered',
            repetitionFrequencyHz: 7.5,
            triggerSkips: 0,
            triggerDelayUs: 0.001,
            warmUpTriggers: 3,
            mode: 'double_exposure_ab',
            onOvertrigger: 'stop',
            keepIncompleteCapture: false,
            saveTiffs: false,
            sendLive: false
        }
    );

    await samples.fill('580');
    await interframe.fill('0');
    await page.getByRole('combobox', {name: 'Acquisition Mode'}).selectOption('single_exposure');
    await page.getByRole('radio', {name: 'Free Run'}).check();
    await frequency.fill('0');
    await page.getByRole('radio', {name: 'Triggered'}).check();
    const captured = page.waitForResponse('**/api/projects/*/acquisition');
    await start.click();
    assert.equal((await captured).status(), 200);
    await savedStatus.waitFor();
    const saved = JSON.parse(await readFile(projectFile, 'utf8'));
    assert.deepEqual(
        saved.acquisition,
        {
            ...sent.acquisition,
            sampleCount: 580,
            mode: 'single_exposure'
        }
    );
    assert.equal(saved.revision, sent.revision + 1);
    const captureError = page.locator('html-import.oc-error');
    await captureError.getByText('Enable Save TIFFs to run a recorded capture.', {exact: true}).waitFor();
    await captureError.getByRole('button', {name: 'OK'}).click();
    await captureError.waitFor({state: 'detached'});

    await page.reload();
    await openPiv(page);
    await samples.waitFor();
    await page.waitForFunction(
        function restored() {
            return document.querySelector('#samples').value === '580';
        }
    );
    assert.equal(await selector.inputValue(), 'physical');
    assert.equal(await interframe.inputValue(), '80');
    assert.equal(await frequency.inputValue(), '7.5');
    assert.equal(await page.getByLabel('Trigger delay (µs)').inputValue(), '0.001');
    assert.ok(await frequency.isDisabled());
    assert.ok(await page.getByRole('radio', {name: 'Triggered'}).isChecked());
    assert.equal(await page.getByRole('combobox', {name: 'Acquisition Mode'}).inputValue(), 'single_exposure');
    assert.equal(await page.getByRole('checkbox', {name: 'Save TIFFs'}).isChecked(), false);
    assert.ok(await sendLive.isVisible());
    assert.ok(await sendLive.isDisabled());
    assert.equal(await sendLive.isChecked(), false);

    await samples.fill('999');
    const acquisitionUrl = new URL('/api/projects/' + saved.id + '/acquisition', page.url());
    const otherSave = await page.request.put(
        acquisitionUrl.href,
        {
            data: {
                revision: saved.revision,
                acquisition: {
                    ...saved.acquisition,
                    sampleCount: 610
                }
            }
        }
    );
    assert.equal(otherSave.status(), 200);
    await closePiv(page);
    await openMenuCommand(page, 'Projects', 'Project Settings…');
    const projectSettings = page.locator('html-import.oc-project');
    await projectSettings.getByRole('button', {name: 'Cancel'}).click();
    await projectSettings.waitFor({state: 'detached'});
    await openPiv(page);
    assert.equal(await samples.inputValue(), '999');

    await send.click();
    const error = page.locator('html-import[data-label="Acquisition settings could not be saved"]');
    await error.getByText(/Another save changed this project/).waitFor();
    assert.equal(JSON.parse(await readFile(projectFile, 'utf8')).acquisition.sampleCount, 610);
    await error.getByRole('button', {name: 'OK'}).click();
    await error.waitFor({state: 'detached'});
    assert.equal(await samples.inputValue(), '999');

    await closePiv(page);
    await stubFolderPicker(page, 'load', path.dirname(projectFile));
    await openMenuCommand(page, 'Projects', 'Load Project…');
    await page.waitForFunction(
        function loadedSavedSettings() {
            return document.querySelector('#samples').value === '610';
        }
    );
    await openPiv(page);
    assert.ok(await sendLive.isVisible());
    assert.ok(await sendLive.isDisabled());
    assert.equal(await sendLive.isChecked(), false);
    await closePiv(page);
}

test('camera and synchronizer profiles use the adapter registry', async function profileAdapters(t) {
    const root = await mkdtemp(path.join(tmpdir(), 'opencapture-profile-adapters-'));
    const inventory = path.join(root, 'inventory.json');
    // A busy capture host leaves the discovery cache empty.
    await writeFile(inventory, 'null');

    const host = await startHost(root, false, inventory);
    const browser = await chromium.launch({
        executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE,
        headless: true
    });
    t.after(async function cleanup() {
        await browser.close();
        await host.stop();
        await rm(root, {recursive: true, force: true});
    });

    const page = await browser.newPage();
    const created = await page.request.post(
        host.url + '/api/projects',
        {data: {name: 'Offline profiles'}}
    );
    assert.equal(created.status(), 201);
    const workspace = await created.json();
    assert.deepEqual(workspace.inventoryIssues, ['Host busy']);
    const id = encodeURIComponent(workspace.project.id);
    const projectUrl = host.url + '/api/projects/' + id;
    const opened = page.waitForResponse(projectUrl);
    await page.goto(host.url + '/?project=' + id);
    assert.equal((await opened).status(), 200);

    // Make any subsequent scan by the fixture fail.
    await rm(inventory);

    const catalogPath = host.url + '/api/adapters/library';
    const initial = await page.request.get(catalogPath);
    const catalog = await initial.json();
    const renamed = await page.request.put(catalogPath + '/opensync', {
        data: {
            name: 'Lab timing',
            revision: catalog.revision
        }
    });
    assert.equal(renamed.status(), 200);

    const dialog = page.locator('html-import.oc-profiles');
    const adapters = dialog.getByRole('combobox', {name: 'Adapters', exact: true});
    for (const [menu, initialId, selectedId] of [
        ['Camera Profiles…', 'genicam', 'opensync'],
        ['Synchronizer Profiles…', 'opensync', 'genicam']
    ]) {
        await openMenuCommand(page, 'Profiles', menu);
        await adapters.waitFor();
        assert.deepEqual(
            await adapters.locator('option').allTextContents(),
            ['GenICam', 'Lab timing']
        );
        assert.equal(await adapters.inputValue(), initialId);
        await adapters.selectOption(selectedId);

        const reloaded = page.waitForResponse(projectUrl);
        await dialog.getByRole('button', {name: 'Save Changes'}).click();
        const response = await reloaded;
        assert.equal(response.status(), 200);
        const refreshed = await response.json();
        assert.deepEqual(refreshed.inventoryIssues, []);
        assert.ok(refreshed.profileRevision > workspace.profileRevision);
        await dialog.waitFor({state: 'detached'});

        await openMenuCommand(page, 'Profiles', menu);
        assert.equal(await adapters.inputValue(), selectedId);
        await dialog.getByRole('button', {name: 'Cancel', exact: true}).click();
        await dialog.waitFor({state: 'detached'});
    }
});

test('v2 shared profile editing, host folders, empty discovery and offline assignments', async function setup(t) {
    const temporary = await mkdtemp(path.join(tmpdir(), 'opencapture-setup-'));
    const root = path.join(temporary, 'Capture projects');
    const lab = path.join(temporary, 'Lab');
    await mkdir(root);
    await mkdir(lab);
    const inventory = path.join(root, '.inventory.json');
    const empty = {devices: [], cameraDevices: [], issues: []};
    await writeFile(inventory, JSON.stringify(empty));
    const host = await startHost(root, false, inventory);
    const browser = await chromium.launch({executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE, headless: true});
    t.after(async function cleanup() {
        await browser.close();
        await host.stop();
        await rm(temporary, {recursive: true, force: true});
    });
    const page = await browser.newPage({viewport: {width: 1280, height: 720}});
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on('pageerror', function record(error) {
        errors.push(error.message);
    });
    await page.goto(host.url);
    await page.getByText('No project open', {exact: true}).first().waitFor();
    const profiles = page.locator('html-import.oc-profiles');
    async function editProfiles(menu) {
        await openMenuCommand(page, 'Profiles', menu + ' Profiles…');
        await profiles.waitFor();
    }
    async function save(dialog, label = 'Save Changes') {
        await dialog.getByRole('button', {name: label, exact: true}).click();
        await dialog.waitFor({state: 'detached'});
    }

    await editProfiles('Camera');
    await profiles.getByRole('button', {name: 'New Profile'}).click();
    await profiles.getByLabel('Profile name', {exact: true}).fill('bench-camera');
    const triggerInput = profiles.getByRole('combobox', {name: 'Trigger input'});
    assert.deepEqual(
        await triggerInput.locator('option').allTextContents(),
        ['0', '1', '2', '3', '4', '5', '6', '7']
    );
    const mono8 = profiles.getByLabel('Mono8', {exact: true});
    assert.ok(await mono8.isChecked());
    assert.ok(await mono8.isDisabled());
    await profiles.getByLabel('Mono12', {exact: true}).check();
    assert.equal(await profiles.getByLabel('Pixel Binning').count(), 0);
    await profiles.getByLabel('Sensor Binning').check();
    await profiles.getByLabel('Max gain (dB)').fill('12');
    await triggerInput.selectOption('3');
    const ttlWidth = profiles.getByLabel('Trigger TTL width (µs)');
    assert.equal(await ttlWidth.inputValue(), '');
    await ttlWidth.fill('37.5');
    for (const format of ['Mono8', 'Mono12']) {
        await profiles.getByLabel(format + ', Max FPS · Single shutter').fill('50');
        await profiles.getByLabel(format + ', Min interframe time (µs)').fill('65');
    }

    const piv = profiles.getByLabel('PIV Shutter', {exact: true});
    const fixed = profiles.getByLabel('Fixed Exposures', {exact: true});
    assert.ok(await fixed.isDisabled());
    await piv.check();
    await fixed.check();
    for (const format of ['Mono8', 'Mono12']) {
        await profiles.getByLabel(format + ', Max FPS · Double shutter').fill('40');
        await profiles.getByLabel(format + ', Exposure 1 · Double shutter (μs)').fill('120');
    }
    await profiles.getByLabel('Min exposure (µs)').fill('100');
    await profiles.getByLabel('Max exposure (µs)').fill('10000000');
    await profiles.getByLabel('Default exposure (µs)').fill('350');
    await save(profiles);

    await editProfiles('Camera');
    const benchProfile = profiles.getByRole('button', {name: 'bench-camera', exact: true});
    await benchProfile.click();
    assert.ok(await fixed.isChecked());
    assert.equal(await profiles.getByLabel('Mono12, Exposure 1 · Double shutter (μs)').inputValue(), '120');
    await fixed.uncheck();
    await profiles.getByLabel('Min Exposure 1 (µs)', {exact: true}).fill('50');
    await profiles.getByLabel('Max Exposure 1 (µs)', {exact: true}).fill('400');
    await profiles.getByLabel('Default Exposure 1 (µs)', {exact: true}).fill('200');
    await save(profiles);

    await editProfiles('Camera');
    await benchProfile.click();
    assert.ok(await piv.isChecked());
    assert.equal(await fixed.isChecked(), false);
    assert.equal(await profiles.getByLabel('Default Exposure 1 (µs)').inputValue(), '200');
    await piv.uncheck();
    await save(profiles);

    await editProfiles('Laser');
    assert.equal(await profiles.getByLabel('Profile name', {exact: true}).inputValue(), '');
    const flashlamp = profiles.getByRole('radio', {name: 'Flashlamp'});
    const diode = profiles.getByRole('radio', {name: 'Diode'});
    await flashlamp.check();
    const width = profiles.getByLabel('Oscillator 1, Flashlamp TTL pulse width (µs)', {exact: true});
    await width.fill('123');
    await diode.check();
    const newProfile = profiles.getByRole('button', {name: 'New Profile'});
    await newProfile.click();
    await page.locator('html-import.oc-message').getByRole('button', {name: 'Keep editing'}).click();
    await page.waitForFunction(function newProfileFocused() {
        return document.activeElement?.textContent === 'New Profile';
    });
    await flashlamp.check();
    assert.equal(await width.inputValue(), '123');
    await newProfile.click();
    await page.locator('html-import.oc-message').getByRole('button', {name: 'Discard', exact: true}).click();
    await diode.check();
    await profiles.getByLabel('Profile name', {exact: true}).fill('Bench diode');
    await profiles.getByLabel('Minimum separation (µs)').fill('2.5');
    await save(profiles);
    await editProfiles('Synchronizer');
    await profiles.getByRole('button', {name: 'New Profile'}).click();
    await profiles.getByLabel('Profile name', {exact: true}).fill('Four outputs');
    await profiles.getByLabel('Output channels').fill('4');
    await save(profiles);

    await openMenuCommand(page, 'Projects', 'Create Project…');
    const editor = page.locator('html-import.oc-project');
    await editor.getByLabel('Project name').fill('Planar test');

    const timeZone = editor.getByRole(
        'combobox',
        {
            name: 'Time zone',
            exact: true
        }
    );
    assert.equal(await timeZone.inputValue(), 'America/Chicago');

    const options = await timeZone.locator('option').allTextContents();
    const identifiers = new Set(options);
    assert.equal(identifiers.size, options.length);
    assert.equal(options[0], 'UTC');

    const abidjanIndex = options.indexOf('Africa/Abidjan');
    const commonZones = abidjanIndex === -1 ? options : options.slice(0, abidjanIndex);
    for (const zone of ['America/Chicago', 'America/Denver', 'Europe/London', 'Asia/Tokyo']) {
        assert.ok(commonZones.includes(zone), zone);
    }

    const browserZones = await page.evaluate(
        function supportedTimeZones() {
            return Intl.supportedValuesOf?.('timeZone') ?? [];
        }
    );
    for (const zone of browserZones) {
        assert.ok(identifiers.has(zone), zone);
    }

    await timeZone.press('Home');
    assert.equal(await timeZone.inputValue(), 'UTC');
    await timeZone.selectOption('Pacific/Auckland');

    await stubFolderPicker(page, 'parent', lab);
    await editor.getByRole('button', {name: 'Browse...'}).click();
    await editor.getByText(path.join(lab, 'Planar test'), {exact: true}).waitFor();
    await editor.getByRole('tab', {name: 'Notes'}).click();
    await editor.getByLabel('Project notes').fill('Setup only');
    await save(editor, 'Create Project');
    const file = path.join(lab, 'Planar test', 'project.json');
    const created = JSON.parse(await readFile(file, 'utf8'));
    assert.equal(created.notes, 'Setup only');
    assert.equal(created.timeZone, 'Pacific/Auckland');
    await verifyAcquisition(page, file);

    const tree = page.locator('#project-tree');
    const syncEntry = tree.locator('[data-command="synchronizer"]');
    const cameraEntry = tree.getByRole('button', {name: 'cam0.json', exact: true});
    assert.equal(await syncEntry.count(), 0);
    await openMenuCommand(page, 'Devices', 'Assign Cameras…');
    const cameras = page.locator('html-import.oc-cameras');
    await cameras.getByText('0 devices detected').waitFor();
    const hardware = {
        devices: [{id: 'opensync:XYZ', adapter: 'opensync', name: 'OpenSync', port: 'COM42', serial: 'XYZ', connected: true}],
        cameraDevices: [{id: 'gentl-cti:bench:fixture.cti:USB3:A1:Basler:A1', serial: 'A1', name: 'Basler bench-camera', model: 'bench-camera',
            connection: 'USB3', port: 'USB3 port', connected: true}],
        issues: []
    };
    const priorCamera = {...hardware.cameraDevices[0], serial: 'A0'};
    await writeFile(inventory, JSON.stringify({...hardware, cameraDevices: [priorCamera]}));
    await cameras.getByRole('button', {name: 'Refresh'}).click();
    await cameras.getByText('1 device detected').waitFor();
    const projectSlot = cameras.getByLabel('Project slot for A0');
    assert.deepEqual(
        await projectSlot.locator('option').allTextContents(),
        ['Unassigned', 'cam0', 'cam1', 'cam2', 'cam3', 'cam4', 'cam5', 'cam6', 'cam7']
    );
    await projectSlot.selectOption('cam0');
    const beforeAssignment = await readFile(file, 'utf8');

    await writeFile(inventory, JSON.stringify(hardware));
    const devicesUrl = host.url + '/api/projects/' + created.id + '/devices';
    const otherTab = await page.request.get(devicesUrl);
    assert.equal(otherTab.status(), 200);

    const conflict = page.locator('html-import.oc-error');
    for (let attempt = 0; attempt < 2; attempt++) {
        await cameras.getByRole('button', {name: 'Save Assignments'}).click();
        await conflict.getByText(/changed during discovery/).waitFor();
        await conflict.getByRole('button', {name: 'OK'}).click();
        assert.equal(await projectSlot.inputValue(), 'cam0');
        assert.equal(await readFile(file, 'utf8'), beforeAssignment);
    }

    await save(cameras, 'Cancel');
    await openMenuCommand(page, 'Devices', 'Assign Cameras…');
    await cameras.getByLabel('Project slot for A1').selectOption('cam0');
    await save(cameras, 'Save Assignments');

    await page.locator('#assigned-devices').getByRole('button', {name: /cam0/}).click();
    await cameras.getByRole('heading', {name: /^Assign Cameras$/}).waitFor();
    await save(cameras, 'Cancel');

    assert.equal(await cameraEntry.getAttribute('title'), 'Open Camera Parameters for cam0');
    await cameraEntry.click();
    const region = page.locator('html-import.oc-roi');
    await region.getByRole('heading', {name: /^Camera Parameters · cam0$/}).waitFor();

    const heading = region.getByRole('heading', {name: /^Region of interest$/});
    const geometry = region.locator('section.oc-region').filter({hasText: 'Region of interest'});
    const clear = geometry.getByRole('button', {name: /^Reset$/});
    const exposure = region.getByLabel('Exposure (µs)');
    const exposureSection = region.locator('section.oc-region').filter({hasText: 'Exposure (µs)'});
    const resetExposure = exposureSection.getByRole('button', {name: 'Reset'});
    assert.equal(await exposure.inputValue(), '350');
    await clear.scrollIntoViewIfNeeded();
    const titleBox = await heading.boundingBox();
    const clearBox = await clear.boundingBox();
    const fieldsBox = await region.locator('.oc-two-columns').boundingBox();
    assert.ok(Math.abs(titleBox.x - fieldsBox.x) <= 1);
    assert.ok(titleBox.x + titleBox.width <= clearBox.x);
    assert.ok(Math.abs((clearBox.x + clearBox.width) - (fieldsBox.x + fieldsBox.width)) <= 1);
    const titleCenter = titleBox.y + (titleBox.height / 2);
    const clearCenter = clearBox.y + (clearBox.height / 2);
    assert.ok(Math.abs(titleCenter - clearCenter) <= 1);

    const footer = region.locator('[slot=footer]').getByRole('button');
    assert.deepEqual(await footer.allTextContents(), ['Cancel', 'Save']);

    const hint = 'Coordinates start at zero in the top-left corner. Leave all four blank for the full frame.';
    await region.getByText(hint, {exact: true}).waitFor();
    assert.equal(await geometry.getByRole('spinbutton').count(), 4);

    await region.getByLabel('X start').fill('0');
    await region.getByRole('button', {name: 'Save'}).click();
    const error = page.locator('html-import.oc-error');
    await error.getByText(/cam0.*Y start/).waitFor();
    await error.getByRole('button', {name: 'OK'}).click();
    assert.equal(await region.getByLabel('X start').inputValue(), '0');

    await region.getByLabel('Y start').fill('2');
    await region.getByLabel('X end').fill('19');
    await region.getByLabel('Y end').fill('17');
    await exposure.fill('10000001');
    await region.getByRole('button', {name: 'Save'}).click();
    await error.getByText(/cam0.*Exposure/).waitFor();
    await error.getByRole('button', {name: 'OK'}).click();
    assert.equal(await exposure.inputValue(), '10000001');
    assert.equal(await region.getByLabel('Y end').inputValue(), '17');
    await exposure.fill('10000000');
    const depth = region.getByLabel('Bit Depth');
    const gain = region.getByLabel('Gain (dB)');
    const sensor = region.getByLabel('Sensor Binning');
    assert.equal(await region.getByLabel('Pixel Binning').count(), 0);
    assert.equal(await sensor.isChecked(), false);
    assert.deepEqual(await depth.locator('option').allTextContents(), ['Mono8', 'Mono12']);
    await depth.selectOption('Mono12');
    await sensor.check();
    await gain.fill('12.5');
    await region.getByRole('button', {name: 'Save'}).click();
    await error.getByText(/cam0.*Gain/).waitFor();
    await error.getByRole('button', {name: 'OK'}).click();
    assert.ok(await sensor.isChecked());
    assert.equal(await gain.inputValue(), '12.5');
    await gain.fill('4.25');
    await save(region, 'Save');
    const cameraFile = path.join(path.dirname(file), 'devices', 'cam0.json');
    const savedCamera = await readFile(cameraFile, 'utf8');
    assert.equal(JSON.parse(savedCamera).roi.xEnd, 19);
    assert.equal(JSON.parse(savedCamera).exposureUs, 10000000);

    await editProfiles('Camera');
    assert.equal(await ttlWidth.inputValue(), '37.5');
    await profiles.getByLabel('Max exposure (µs)').fill('');
    const defaultExposure = profiles.getByLabel('Default exposure (µs)');
    await defaultExposure.fill('12000000');
    assert.equal(await defaultExposure.getAttribute('max'), null);
    await save(profiles);
    await page.reload();
    await cameraEntry.click();
    assert.equal(await region.getByLabel('Y end').inputValue(), '17');
    assert.equal(await exposure.inputValue(), '10000000');
    assert.equal(await depth.inputValue(), 'Mono12');
    assert.equal(await gain.inputValue(), '4.25');
    assert.ok(await sensor.isChecked());

    async function resetParameter(title) {
        const section = region.locator('section').filter({hasText: title});
        await section.getByRole('button', {name: 'Reset'}).click();
    }

    await resetParameter('Bit Depth');
    assert.equal(await depth.inputValue(), 'Mono8');
    assert.equal(await gain.inputValue(), '4.25');
    await resetParameter('Gain (dB)');
    assert.equal(await gain.inputValue(), '0');
    assert.ok(await sensor.isChecked());
    await resetParameter('Sensor Binning');
    assert.equal(await sensor.isChecked(), false);
    assert.equal(await exposure.inputValue(), '10000000');
    assert.equal(await exposure.getAttribute('max'), null);
    await resetExposure.click();
    assert.equal(await exposure.inputValue(), '12000000');
    assert.equal(await region.getByLabel('Y end').inputValue(), '17');
    await clear.click();
    assert.equal(await exposure.inputValue(), '12000000');
    for (const field of await geometry.getByRole('spinbutton').all()) {
        assert.equal(await field.inputValue(), '');
    }

    const xStartFocused = await region.getByLabel('X start').evaluate(
        function hasFocus(control) {
            return control.matches(':focus');
        }
    );
    assert.ok(xStartFocused);
    assert.equal(await readFile(cameraFile, 'utf8'), savedCamera);
    await save(region, 'Cancel');

    await cameraEntry.click();
    assert.equal(await region.getByLabel('Y end').inputValue(), '17');
    await clear.click();
    assert.equal(await exposure.inputValue(), '10000000');
    await resetExposure.click();
    await save(region, 'Save');
    const parameters = JSON.parse(await readFile(cameraFile));
    assert.equal(parameters.exposureUs, 12000000);
    assert.equal(parameters.roi, null);
    assert.equal(parameters.bitDepth, 'Mono12');
    assert.equal(parameters.gainDb, 4.25);
    assert.equal(parameters.sensorBinning, true);
    assert.equal(Object.hasOwn(parameters, 'pixelBinning'), false);

    assert.equal(await syncEntry.count(), 0);
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    const sync = page.locator('html-import.oc-sync');
    await sync.getByRole('button', {name: 'Register', exact: true}).click();
    await save(sync, 'Cancel');
    assert.equal(await syncEntry.count(), 0);

    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    await sync.getByLabel('Registration profile').selectOption({label: 'Four outputs'});
    await sync.getByRole('button', {name: 'Register', exact: true}).click();
    await sync.getByLabel('Laser profile', {exact: true}).selectOption({label: 'Bench diode'});
    const cameraOutput = sync.getByLabel('Channel 1 function');
    assert.deepEqual(
        await cameraOutput.locator('option[value^="camera-"]').allTextContents(),
        ['cam0', 'cam1', 'cam2', 'cam3', 'cam4', 'cam5', 'cam6', 'cam7']
    );
    await cameraOutput.selectOption('camera-7');
    await save(sync, 'Save Assignment');
    assert.deepEqual(await syncEntry.allTextContents(), ['opensync.json']);
    await page.reload();
    await page.getByText('Connected', {exact: true}).waitFor();

    // A second client removes the device while the first still has its tree shortcut.
    const assignedProject = JSON.parse(await readFile(file));
    const assignmentUrl = host.url + '/api/projects/' + assignedProject.id + '/synchronizer';
    const removal = await page.request.put(assignmentUrl, {
        data: {
            revision: assignedProject.revision,
            synchronizer: {
                deviceId: null,
                registrations: []
            }
        }
    });
    assert.equal(removal.status(), 200);
    await syncEntry.click();
    await sync.getByText('No registered devices.', {exact: true}).waitFor();
    await save(sync, 'Cancel');
    assert.equal(await syncEntry.count(), 0);
    assert.equal(await page.locator(':focus').textContent(), 'devices');

    const removed = await removal.json();
    const restoredDevice = removed.opensync.devices.find(function previouslyAssigned(device) {
        return device.id === assignedProject.synchronizer.deviceId;
    });
    const restore = await page.request.put(assignmentUrl, {
        data: {
            revision: removed.project.revision,
            selectedIdentities: {[restoredDevice.id]: restoredDevice.selectionIdentity},
            synchronizer: assignedProject.synchronizer
        }
    });
    assert.equal(restore.status(), 200);
    await page.reload();
    await syncEntry.waitFor();
    await writeFile(inventory, JSON.stringify(empty));
    await syncEntry.click();
    await sync.getByText('0 devices detected').waitFor();
    await sync.getByText('COM42 · Offline').waitFor();
    assert.equal(await syncEntry.count(), 1);
    await sync.getByRole('button', {name: /Unregister OpenSync/}).click();
    await save(sync, 'Cancel');
    await syncEntry.click();
    await sync.getByRole('button', {name: /Unregister OpenSync/}).click();
    await save(sync, 'Save Assignment');
    assert.equal(JSON.parse(await readFile(file)).synchronizer.deviceId, null);
    assert.equal(await syncEntry.count(), 0);
    assert.equal(await page.locator(':focus').textContent(), 'devices');
    await page.reload();
    await cameraEntry.waitFor();
    assert.equal(await syncEntry.count(), 0);
    await openMenuCommand(page, 'Devices', 'Assign Cameras…');
    await cameras.getByLabel('Project slot for A1').selectOption('');
    await save(cameras, 'Save Assignments');
    assert.deepEqual(JSON.parse(await readFile(file)).cameras, []);

    const projectEntry = page.getByRole(
        'button',
        {
            name: 'project.json',
            exact: true
        }
    );
    await projectEntry.click();
    assert.ok(await editor.getByLabel('Image layout').isDisabled());
    assert.equal(await timeZone.inputValue(), 'Pacific/Auckland');
    await timeZone.selectOption('Europe/London');
    await save(editor);

    await projectEntry.click();
    assert.equal(await timeZone.inputValue(), 'Europe/London');
    await save(editor, 'Cancel');

    const legacy = JSON.parse(await readFile(file, 'utf8'));
    assert.equal(legacy.timeZone, 'Europe/London');

    legacy.timeZone = 'US/Eastern';
    await writeFile(file, JSON.stringify(legacy), 'utf8');

    await page.evaluate(
        function omitBrowserZoneCatalog() {
            Intl.supportedValuesOf = undefined;
        }
    );

    await stubFolderPicker(page, 'load', path.dirname(file));
    const opened = page.waitForResponse('**/api/projects/open');
    await openMenuCommand(page, 'Projects', 'Load Project…');
    assert.equal((await opened).status(), 200);
    await projectEntry.click();

    assert.equal(await timeZone.inputValue(), 'US/Eastern');
    assert.equal(await timeZone.locator('option[value="US/Eastern"]').count(), 1);
    assert.equal(await timeZone.locator('option[value="America/Chicago"]').count(), 1);
    await save(editor);

    const saved = JSON.parse(await readFile(file, 'utf8'));
    assert.equal(saved.timeZone, 'US/Eastern');

    await editProfiles('Laser');
    await profiles.getByRole('button', {name: 'Bench diode', exact: true}).click();
    assert.ok(await profiles.getByRole('radio', {name: 'Diode'}).isChecked());
    assert.equal(await profiles.getByLabel('Minimum separation (µs)').inputValue(), '2.5');
    await profiles.getByLabel('Profile name', {exact: true}).fill('Renamed diode');
    await profiles.getByRole('button', {name: 'Bench diode', exact: true}).click();
    assert.equal(await profiles.getByLabel('Profile name', {exact: true}).inputValue(), 'Renamed diode');
    await profiles.getByRole('button', {name: 'New Profile'}).click();
    await page.locator('html-import.oc-message').getByRole('button', {name: 'Keep editing'}).click();
    assert.equal(await profiles.getByLabel('Profile name', {exact: true}).inputValue(), 'Renamed diode');
    await save(profiles);
    await editProfiles('Laser');
    await profiles.getByRole('button', {name: 'Renamed diode', exact: true}).click();
    await profiles.getByRole('button', {name: 'Delete Profile...'}).click();
    const confirm = page.locator('html-import.oc-message');
    await confirm.getByRole('button', {name: 'Delete', exact: true}).click();
    await profiles.waitFor({state: 'detached'});
    const profileRoot = path.join(root, '.profiles');
    const shared = JSON.parse(await readFile(path.join(profileRoot, 'profiles-manifest.json')));
    const remaining = await Promise.all(Object.values(shared.profiles.laser).map(async function readProfile(file) {
        return JSON.parse(await readFile(path.join(profileRoot, file))).name;
    }));
    assert.ok(!remaining.includes('Renamed diode'));
    assert.deepEqual(errors, []);
});
