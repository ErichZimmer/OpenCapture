const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {mkdtemp, mkdir, readFile, rm} = require('node:fs/promises');
const {tmpdir} = require('node:os');
const path = require('node:path');
const {createInterface} = require('node:readline');
const test = require('node:test');
const {chromium} = require('playwright');

const root = path.resolve(__dirname, '..');
const python = process.env.OPENCAPTURE_PYTHON ?? 'python';
const screenshotDir = process.env.OPENCAPTURE_SCREENSHOTS;

async function startHost(projects) {
    const script = [
        'import logging, sys, threading',
        'from werkzeug.serving import make_server',
        'from opencapture.app import create_app',
        'logging.getLogger("werkzeug").setLevel(logging.WARNING)',
        'server = make_server("127.0.0.1", 0, create_app(sys.argv[1]))',
        'threading.Thread(target=server.serve_forever, daemon=True).start()',
        'print(server.server_port, flush=True)',
        'sys.stdin.buffer.read(1)',
        'server.shutdown()',
        'server.server_close()'
    ].join('\n');
    const child = spawn(python, ['-u', '-c', script, projects], {
        cwd: root,
        stdio: ['pipe', 'pipe', 'inherit'],
        windowsHide: true
    });
    const lines = createInterface({input: child.stdout});
    const exited = new Promise(function observeExit(resolve) {
        child.once('exit', resolve);
    });
    try {
        const port = await new Promise(function waitForPort(resolve, reject) {
            lines.once('line', resolve);
            child.once('error', reject);
            child.once('exit', function rejectEarlyExit(code) {
                reject(new Error(`Flask exited before announcing its port (${code}).`));
            });
        });
        assert.match(port, /^\d+$/);
        return {
            url: `http://127.0.0.1:${port}`,
            stop: async function stopHost() {
                child.stdin.end();
                await exited;
            }
        };
    } catch (error) {
        child.stdin.end();
        throw error;
    } finally {
        lines.close();
    }
}

async function openMenuCommand(page, menu, command) {
    await page.getByRole('button', {name: menu, exact: true}).click();
    await page.getByRole('menuitem', {name: command, exact: true}).click();
}

async function screenshot(page, name) {
    if (screenshotDir) {
        await mkdir(screenshotDir, {recursive: true});
        await page.screenshot({path: path.join(screenshotDir, name + '.png')});
    }
}

test('projects persist and a rejected save keeps the Arcane assignment draft and focus', async function verifyWorkspace(t) {
    const projectRoot = await mkdtemp(path.join(tmpdir(), 'opencapture-browser-'));
    t.after(async function removeFixture() {
        await rm(projectRoot, {recursive: true, force: true});
    });

    let host = await startHost(projectRoot);
    t.after(async function stopServer() {
        await host.stop();
    });
    const browser = await chromium.launch({
        executablePath: process.env.OPENCAPTURE_BROWSER_EXECUTABLE,
        headless: true
    });
    t.after(async function closeBrowser() {
        await browser.close();
    });

    const page = await browser.newPage({viewport: {width: 1536, height: 1024}});
    page.setDefaultTimeout(8000);
    const errors = [];
    const remoteRequests = [];
    page.on('pageerror', function recordError(error) {
        errors.push(error.message);
    });
    page.on('request', function recordNonlocalRequest(request) {
        if (new URL(request.url()).hostname !== '127.0.0.1') {
            remoteRequests.push(request.url());
        }
    });

    await page.goto(host.url);
    await page.waitForFunction(function workspaceOpened() {
        return document.title === 'Jet experiment · OpenCapture';
    });
    await screenshot(page, 'workspace');
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    const assignment = page.locator('html-import.oc-sync');
    const laser = assignment.getByLabel('Laser profile', {exact: true});
    const save = assignment.getByRole('button', {name: 'Save Assignment', exact: true});
    await save.waitFor();
    await screenshot(page, 'assign-synchronizer');
    await assignment.getByRole('radio', {name: /OpenSync spare/}).check();
    await laser.selectOption('laser-openlds');
    await assignment.getByLabel('Gate channel 1').selectOption('active-high');
    await save.click();
    await assignment.waitFor({state: 'detached'});

    const file = path.join(projectRoot, 'jet-experiment', 'project.json');
    const saved = JSON.parse(await readFile(file, 'utf8'));
    assert.equal(saved.synchronizer.deviceId, 'sync-spare');
    assert.equal(saved.synchronizer.profileId, 'sync-lab');
    assert.equal(saved.synchronizer.laserProfileId, 'laser-openlds');
    assert.equal(saved.synchronizer.gate, 'active-high');

    await host.stop();
    host = await startHost(projectRoot);
    await page.goto(host.url + '/?project=jet-experiment');
    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    assert.equal(await laser.inputValue(), 'laser-openlds');
    assert.ok(await assignment.getByRole('radio', {name: /OpenSync spare/}).isChecked());
    assert.equal(await assignment.getByLabel('Gate channel 1').inputValue(), 'active-high');

    await laser.selectOption('laser-evergreen');
    await assignment.getByLabel('Channel 8 function').selectOption('camera-1');
    const conflict = await page.request.put(host.url + '/api/projects/jet-experiment/settings', {
        data: {
            revision: saved.revision,
            settings: {notes: 'Saved from a second session.'}
        }
    });
    assert.equal(conflict.status(), 200);
    const rejection = page.waitForResponse(function failedAssignment(response) {
        return response.url().endsWith('/synchronizer') && response.status() === 409;
    });
    await save.click();
    await rejection;

    const error = page.locator('html-import.oc-error');
    const dismiss = error.getByRole('button', {name: 'OK'});
    await dismiss.waitFor();
    assert.equal(await page.locator('dialog[open]').count(), 2);
    await screenshot(page, 'assignment-error');
    await dismiss.click();
    await error.waitFor({state: 'detached'});
    assert.ok(await assignment.locator('dialog[open]').isVisible());
    assert.equal(await laser.inputValue(), 'laser-evergreen');
    assert.equal(await assignment.getByLabel('Channel 8 function').inputValue(), 'camera-1');
    assert.ok(await save.evaluate(function isFocused(control) {
        return document.activeElement === control;
    }));
    assert.equal(JSON.parse(await readFile(file, 'utf8')).synchronizer.laserProfileId, 'laser-openlds');
    await assignment.getByRole('button', {name: 'Cancel'}).click();

    await openMenuCommand(page, 'Projects', 'Create Project…');
    const editor = page.locator('html-import.oc-project');
    await editor.getByLabel('Project name').waitFor();
    await screenshot(page, 'create-project');
    await editor.getByLabel('Project name').fill('Browser fixture');
    await editor.getByRole('tab', {name: 'Notes'}).click();
    await editor.getByLabel('Project notes').fill('Notes from the sample workspace');
    await editor.getByRole('button', {name: 'Create Project', exact: true}).click();
    await editor.waitFor({state: 'detached'});
    const createdId = new URL(page.url()).searchParams.get('project');
    assert.notEqual(createdId, 'jet-experiment');
    await page.reload();

    await openMenuCommand(page, 'Projects', 'Project Settings…');
    assert.equal(await editor.getByLabel('Project name').inputValue(), 'Browser fixture');
    await screenshot(page, 'project-settings');
    await editor.getByRole('tab', {name: 'Notes'}).click();
    assert.equal(await editor.getByLabel('Project notes').inputValue(), 'Notes from the sample workspace');
    await editor.getByRole('button', {name: 'Cancel'}).click();
    await openMenuCommand(page, 'Projects', 'Load Project…');
    const list = page.locator('html-import.oc-library');
    await list.getByText('Jet experiment', {exact: true}).waitFor();
    await screenshot(page, 'load-project');
    await list.getByText('Jet experiment', {exact: true}).click();
    await list.getByRole('button', {name: 'Select Folder'}).click();
    await list.waitFor({state: 'detached'});
    assert.equal(new URL(page.url()).searchParams.get('project'), 'jet-experiment');

    for (const [item, profile, filename] of [
        ['Camera Profiles…', 'a2a1920-160um', 'camera-profiles'],
        ['Synchronizer Profiles…', 'OpenSync lab', 'sync-profiles'],
        ['Flashlamp Laser Profiles…', 'EverGreen 200', 'flashlamp-profiles'],
        ['Diode Laser Profiles…', 'OpenLDS', 'diode-profiles']
    ]) {
        await openMenuCommand(page, 'Profiles', item);
        const profiles = page.locator('html-import.oc-profiles');
        assert.equal(await profiles.getByLabel('Profile name').inputValue(), profile);
        await screenshot(page, filename);
        await profiles.getByRole('button', {name: 'Close', exact: true}).last().click();
        await profiles.waitFor({state: 'detached'});
    }

    await openMenuCommand(page, 'Devices', 'Assign Cameras…');
    const cameras = page.locator('html-import.oc-cameras');
    await cameras.getByLabel('Project slot for 40192002').waitFor();
    await screenshot(page, 'assign-cameras');
    await cameras.getByLabel('Project slot for 40192002').selectOption('cam1');
    await cameras.getByRole('button', {name: 'Save Assignments'}).click();
    await cameras.waitFor({state: 'detached'});
    const updated = JSON.parse(await readFile(file, 'utf8'));
    assert.deepEqual(updated.cameras[1], {
        deviceId: 'camera-device-02',
        profileId: 'camera-ace2',
        slot: 'cam1'
    });
    assert.deepEqual(errors, []);
    assert.deepEqual(remoteRequests, []);
});
