const assert = require('node:assert/strict');
const {mkdtemp, mkdir, readFile, rm, writeFile} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const test = require('node:test');
const {chromium} = require('playwright');
const {startHost, openMenuCommand} = require('./browser-host.cjs');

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
    await profiles.getByLabel('Profile Name', {exact: true}).fill('bench-camera');
    await profiles.getByLabel('Maximum frame rate (fps)').fill('50');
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
    await editor.getByRole('button', {name: 'Browse...'}).click();
    const folders = page.locator('html-import.oc-library');
    await folders.getByRole('button', {name: 'Up one folder'}).click();
    await folders.getByRole('button', {name: path.basename(lab), exact: true}).click();
    await folders.getByRole('button', {name: 'Select Folder'}).click();
    await editor.getByText(path.join(lab, 'Planar test'), {exact: true}).waitFor();
    await editor.getByRole('tab', {name: 'Notes'}).click();
    await editor.getByLabel('Project notes').fill('Setup only');
    await save(editor, 'Create Project');
    const file = path.join(lab, 'Planar test', 'project.json');
    assert.equal(JSON.parse(await readFile(file)).notes, 'Setup only');
    const tree = page.locator('#project-tree');
    const syncEntry = tree.locator('[data-command="synchronizer"]');
    const cameraEntry = tree.getByRole('button', {name: 'cam0.json', exact: true});
    assert.equal(await syncEntry.count(), 0);
    await openMenuCommand(page, 'Devices', 'Assign Cameras…');
    const cameras = page.locator('html-import.oc-cameras');
    await cameras.getByText('0 devices detected').waitFor();
    const hardware = {
        devices: [{id: 'opensync:XYZ', name: 'OpenSync', port: 'COM42', serial: 'XYZ', connected: true}],
        cameraDevices: [{id: 'gentl:Basler:A1', serial: 'A1', name: 'Basler bench-camera', model: 'bench-camera',
            connection: 'USB3', port: 'USB3 port', connected: true}],
        issues: []
    };
    await writeFile(inventory, JSON.stringify(hardware));
    await cameras.getByRole('button', {name: 'Refresh'}).click();
    await cameras.getByText('1 device detected').waitFor();
    await cameras.getByLabel('Project slot for A1').selectOption('cam0');
    await save(cameras, 'Save Assignments');
    await cameraEntry.waitFor();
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
    await sync.getByLabel('Channel 1 function').selectOption('camera-0');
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

    const removedProject = (await removal.json()).project;
    const restore = await page.request.put(assignmentUrl, {
        data: {
            revision: removedProject.revision,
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

    await openMenuCommand(page, 'Projects', 'Load Project…');
    await folders.getByText('Other locations', {exact: true}).waitFor();
    await folders.getByRole('radio', {name: 'Planar test'}).check();
    await save(folders, 'Select Folder');
    await page.getByRole('button', {name: 'project.json', exact: true}).click();
    assert.ok(await editor.getByLabel('Image layout').isDisabled());
    await editor.getByRole('button', {name: 'Cancel'}).click();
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
    const shared = JSON.parse(await readFile(path.join(root, '.profiles', 'catalog.json')));
    assert.ok(!shared.laserProfiles.some(function stillExists(profile) {
        return profile.name === 'Renamed diode';
    }));
    assert.deepEqual(errors, []);
});
