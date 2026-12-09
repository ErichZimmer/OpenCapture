const assert = require('node:assert/strict');
const {mkdtemp, readFile, rm, writeFile} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {chromium} = require('playwright');
const {openMenuCommand, startHost} = require('./browser-host.cjs');

async function readRecord(file) {
    return JSON.parse(await readFile(file, 'utf8'));
}

async function configureSmallCatalog(folder, host) {
    const projectPath = path.join(folder, 'project.json');
    const project = await readRecord(projectPath);
    const records = project.setupRecords;
    const small = {
        name: 'Four outputs',
        adapter: 'opensync',
        outputChannels: 4,
        externalTrigger: false,
        externalGate: true
    };
    const library = await fetch(host + '/api/profiles');
    let {revision} = await library.json();
    for (const [id, profile] of [
        ['profiles/test-four-outputs', small],
        ['laserProfiles/test-diode', {name: 'Test diode', kind: 'diode'}]
    ]) {
        const response = await fetch(host + '/api/profiles/' + id, {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({revision, profile})
        });
        assert.equal(response.status, 200);
        ({revision} = await response.json());
    }

    const archivedProfile = {...small, id: 'sync-archived', name: 'Retired OpenSync'};
    records.profiles.push(archivedProfile);
    const catalog = await readRecord(path.join(__dirname, '../opencapture/samples/catalog.json'));
    const second = catalog.cameraDevices[1];
    records.cameraDevices.push(second);
    project.cameras[0].slot = 'cam6';
    project.cameras.push({
        deviceId: second.id,
        profileId: second.defaultProfileId,
        slot: 'cam7'
    });

    const source = path.join(folder, 'devices', 'cam0.json');
    const settings = await readRecord(source);
    for (const camera of project.cameras) {
        const file = path.join(folder, 'devices', camera.slot + '.json');
        await writeFile(file, JSON.stringify({...settings, ...camera}));
    }
    await rm(source);

    const assignment = project.synchronizer;
    assignment.registrations = [
        {
            deviceId: assignment.deviceId,
            profileId: archivedProfile.id
        }
    ];
    assignment.profileId = archivedProfile.id;
    assignment.outputs = assignment.outputs.slice(0, small.outputChannels);
    assignment.trigger = 'falling';
    assignment.gate = 'active-high';
    await writeFile(projectPath, JSON.stringify(project), 'utf8');
    return project;
}

async function saveAndClose(dialog, label) {
    await dialog.getByRole('button', {name: label}).click();
    await dialog.waitFor({state: 'detached'});
}

async function verifyUnregistration(page, projectFile, original) {
    const dialog = page.locator('html-import.oc-sync');
    const main = dialog.getByRole('radio', {name: 'OpenSync COM7', exact: true});
    const spare = dialog.getByRole('radio', {name: 'OpenSync spare COM9', exact: true});
    const removeMain = dialog.getByRole('button', {name: 'Unregister OpenSync (COM7)', exact: true});
    const removeSpare = dialog.getByRole('button', {name: 'Unregister OpenSync spare (COM9)', exact: true});

    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    await removeSpare.click();
    assert.ok(await main.isChecked());
    assert.ok(await dialog.getByRole('radio', {name: 'COM9 OpenSync spare', exact: true}).isChecked());
    assert.equal(await dialog.getByLabel('Registration profile').inputValue(), 'test-four-outputs');
    await saveAndClose(dialog, 'Cancel');
    assert.deepEqual((await readRecord(projectFile)).synchronizer, original);

    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    await spare.check();
    assert.equal(await dialog.locator('.oc-outputs tbody tr').count(), 4);
    const firstChannel = dialog.getByLabel('Channel 1 function', {exact: true});
    await firstChannel.selectOption('unassigned');
    await firstChannel.selectOption(original.outputs[0]);
    await removeSpare.click();
    assert.equal(await dialog.locator('[name="selected-device"]:checked').count(), 0);
    assert.equal(await dialog.getByLabel('Channel 8 function').inputValue(), original.outputs[7]);
    await saveAndClose(dialog, 'Save Assignment');
    const unassigned = (await readRecord(projectFile)).synchronizer;
    const spareRegistration = {
        deviceId: 'opensync:SYNC002',
        profileId: 'test-four-outputs'
    };
    assert.deepEqual(
        unassigned,
        {
            ...original,
            deviceId: null,
            registrations: original.registrations.filter(
                function isMain(registration) {
                    return registration.deviceId === 'opensync:SYNC001';
                }
            )
        }
    );

    await page.reload();
    const syncCard = page.locator('[data-device-key="synchronizer"]');
    await syncCard.getByText('No synchronizer assigned').waitFor();
    const treeEntry = page.locator('#project-tree [data-command="synchronizer"]');
    assert.equal(await treeEntry.count(), 0);
    await syncCard.click();
    assert.equal(await main.isChecked(), false);
    await dialog.getByLabel('Laser profile', {exact: true}).selectOption('test-diode');
    await removeMain.click();
    await dialog.getByText('No registered devices.', {exact: true}).waitFor();
    await saveAndClose(dialog, 'Save Assignment');
    assert.deepEqual(
        (await readRecord(projectFile)).synchronizer,
        {
            ...unassigned,
            laserProfileId: 'test-diode',
            registrations: []
        }
    );

    await page.reload();
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    await dialog.getByText('No registered devices.', {exact: true}).waitFor();
    await dialog.getByRole('radio', {name: 'COM9 OpenSync spare', exact: true}).check();
    await dialog.getByLabel('Registration profile').selectOption('test-four-outputs');
    await dialog.getByRole('button', {name: 'Register', exact: true}).click();
    assert.ok(await spare.isChecked());
    assert.equal(await dialog.locator('.oc-outputs tbody tr').count(), 4);
    await saveAndClose(dialog, 'Save Assignment');
    const restored = (await readRecord(projectFile)).synchronizer;
    assert.equal(restored.deviceId, 'opensync:SYNC002');
    assert.equal(restored.laserProfileId, 'test-diode');
    assert.deepEqual(restored.outputs, original.outputs.slice(0, 4));
    assert.deepEqual(restored.registrations, [spareRegistration]);
    await syncCard.getByText('Connected', {exact: true}).waitFor();
    assert.deepEqual(await treeEntry.allTextContents(), ['opensync spare.json']);

    await syncCard.click();
    await removeSpare.click();
    await saveAndClose(dialog, 'Save Assignment');
    await page.reload();
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    await dialog.getByRole('radio', {name: 'COM9 OpenSync spare', exact: true}).check();
    assert.equal(await dialog.getByLabel('Registration profile').inputValue(), restored.profileId);
    await dialog.getByRole('button', {name: 'Register', exact: true}).click();
    await saveAndClose(dialog, 'Save Assignment');
    assert.deepEqual((await readRecord(projectFile)).synchronizer, restored);
}

async function verifyAssignmentCatalog(t) {
    const root = await mkdtemp(path.join(tmpdir(), 'opencapture-catalog-'));
    let host;
    let browser;
    t.after(
        async function closeFixture() {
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
    const folder = path.join(root, 'jet-experiment');
    const projectFile = path.join(folder, 'project.json');
    const original = await configureSmallCatalog(folder, host.url);
    browser = await chromium.launch(
        {
            executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE,
            headless: true
        }
    );
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on(
        'pageerror',
        function recordError(error) {
            errors.push(error.message);
        }
    );

    await page.goto(host.url);
    await openMenuCommand(page, 'Devices', 'Assign Cameras…');
    const cameras = page.locator('html-import.oc-cameras');
    const firstSlot = cameras.getByLabel('Project slot for 40192001');
    await firstSlot.waitFor();
    assert.deepEqual(
        await firstSlot.locator('option').allTextContents(),
        ['Unassigned', 'cam0', 'cam1', 'cam2', 'cam3', 'cam4', 'cam5', 'cam6', 'cam7']
    );
    assert.equal(await firstSlot.inputValue(), 'cam6');
    assert.equal(await cameras.getByLabel('Project slot for 40192002').inputValue(), 'cam7');
    await saveAndClose(cameras, 'Save Assignments');
    assert.deepEqual((await readRecord(projectFile)).cameras, original.cameras);

    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    const assignment = page.locator('html-import.oc-sync');
    const deviceProfile = assignment.getByLabel('Registration profile', {exact: true});
    const register = assignment.getByRole('button', {name: 'Register', exact: true});
    const registered = assignment.locator('input[name="selected-device"]');
    const mainDevice = assignment.locator('[name="selected-device"][value="opensync:SYNC001"]');
    const spare = assignment.locator('[name="selected-device"][value="opensync:SYNC002"]');
    const rows = assignment.locator('.oc-outputs tbody tr');
    const trigger = assignment.getByLabel('Trigger input', {exact: true});
    const gate1 = assignment.getByLabel('Gate input', {exact: true});

    await deviceProfile.waitFor();
    assert.equal(await assignment.getByText('Assigned profile', {exact: true}).count(), 0);
    assert.equal(await deviceProfile.locator('option[value="sync-archived"]').count(), 0);
    assert.equal(await rows.count(), 4);
    assert.ok(await trigger.isDisabled());
    assert.equal(await gate1.inputValue(), 'active-high');
    assert.ok(await gate1.isEnabled());
    await saveAndClose(assignment, 'Save Assignment');

    const normalized = (await readRecord(projectFile)).synchronizer;
    assert.deepEqual(normalized.outputs, original.synchronizer.outputs);
    assert.deepEqual(normalized.trigger, 'falling');
    assert.deepEqual(normalized.gate, 'active-high');

    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    await assignment.getByRole('button', {name: 'Unregister OpenSync (COM7)', exact: true}).click();
    assert.ok(await register.isEnabled());
    await deviceProfile.selectOption('sync-standard');
    await register.click();
    assert.ok(await mainDevice.isChecked());
    assert.equal(await rows.count(), 8);
    assert.equal(await trigger.inputValue(), 'falling');
    for (let channel = 5; channel <= 8; channel++) {
        assert.equal(await assignment.getByLabel(`Channel ${channel} function`).inputValue(), 'unassigned');
    }

    const second = assignment.getByLabel('Channel 2 function');
    const third = assignment.getByLabel('Channel 3 function');
    const eighth = assignment.getByLabel('Channel 8 function');
    await second.selectOption('diode-1');
    await third.selectOption('camera-1');
    assert.deepEqual(
        await eighth.locator('option').filter({hasText: /^cam[0-9]+$/}).allTextContents(),
        ['cam0', 'cam1', 'cam2', 'cam3', 'cam4', 'cam5', 'cam6', 'cam7']
    );
    await eighth.selectOption('camera-6');
    await trigger.selectOption('rising');

    await deviceProfile.selectOption('test-four-outputs');
    await register.click();
    assert.equal(await registered.count(), 2);
    assert.ok(await spare.isChecked());
    assert.equal(await rows.count(), 4);
    assert.ok(await trigger.isDisabled());
    assert.equal(await second.inputValue(), 'diode-1');
    await gate1.selectOption('active-low');

    await mainDevice.check();
    assert.equal(await rows.count(), 8);
    assert.equal(await eighth.inputValue(), 'camera-6');
    assert.equal(await trigger.inputValue(), 'rising');
    await spare.check();
    assert.equal(await rows.count(), 4);
    assert.equal(await gate1.inputValue(), 'active-low');
    await saveAndClose(assignment, 'Save Assignment');

    const compact = (await readRecord(projectFile)).synchronizer;
    assert.equal(compact.deviceId, 'opensync:SYNC002');
    assert.equal(compact.profileId, 'test-four-outputs');
    assert.equal(compact.outputs.length, 4);
    assert.equal(compact.outputs[1], 'diode-1');
    assert.equal(compact.outputs[2], 'camera-1');
    assert.deepEqual(compact.trigger, 'rising');
    assert.deepEqual(compact.gate, 'active-low');

    await page.reload();
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    assert.equal(await gate1.inputValue(), 'active-low');
    assert.equal(await third.inputValue(), 'camera-1');
    await mainDevice.check();
    assert.equal(await eighth.inputValue(), 'unassigned');
    assert.equal(await trigger.inputValue(), 'rising');
    assert.equal(await gate1.inputValue(), 'active-low');
    await eighth.selectOption('camera-7');
    await saveAndClose(assignment, 'Save Assignment');

    const expanded = (await readRecord(projectFile)).synchronizer;
    assert.equal(expanded.deviceId, 'opensync:SYNC001');
    assert.equal(expanded.profileId, 'sync-standard');
    assert.equal(expanded.outputs.length, 8);
    assert.equal(expanded.outputs[7], 'camera-7');
    assert.equal(expanded.trigger, 'rising');
    assert.equal(expanded.gate, 'active-low');
    await verifyUnregistration(page, projectFile, expanded);

    await openMenuCommand(page, 'Devices', 'Assign Cameras…');
    await cameras.getByLabel('Project slot for 40192002').selectOption({label: 'Unassigned'});
    await saveAndClose(cameras, 'Save Assignments');
    assert.deepEqual((await readRecord(projectFile)).cameras, [original.cameras[0]]);
    assert.deepEqual(errors, []);
}

test('camera slots and synchronizer channels follow the project and selected profile', verifyAssignmentCatalog);
