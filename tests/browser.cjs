const assert = require('node:assert/strict');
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

    await dialog.getByRole('button', {name: 'EverGreen 200'}).click();
    assert.equal(await name.inputValue(), 'EverGreen 200');
    assert.equal(await selected.innerText(), 'EverGreen 200');
    assert.ok(await flashlamp.isChecked());
    assert.equal(await minimum.inputValue(), '10');
    await screenshot(page, 'flashlamp-profiles');

    await dialog.getByRole('button', {name: 'OpenLDS'}).click();
    assert.equal(await name.inputValue(), 'OpenLDS');
    assert.equal(await selected.innerText(), 'OpenLDS');
    assert.ok(await diode.isChecked());
    assert.ok(await duration.isVisible());
    assert.equal(await oscillators.count(), 0);
    assert.equal(await minimum.inputValue(), '1');
    await screenshot(page, 'diode-profiles');

    await flashlamp.check();
    assert.equal(await name.inputValue(), 'OpenLDS');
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
    await profiles.getByRole('button', {name: 'OpenLDS', exact: true}).click();
    await profiles.getByRole('radio', {name: 'Flashlamp'}).check();
    await profiles.getByLabel('Profile name', {exact: true}).fill('Replacement flashlamp');
    await profiles.getByRole('button', {name: 'Save Changes'}).click();
    await profiles.waitFor({state: 'detached'});

    const energy = page.locator('input[name="energy"]');
    assert.ok(await energy.isDisabled());
    await openMenuCommand(page, 'Utilities', 'Sharpness');
    const focus = page.locator('html-import.oc-sharpness');
    await focus.getByText('Illumination · OpenLDS', {exact: true}).waitFor();
    await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
    await focus.waitFor({state: 'detached'});

    await openMenuCommand(page, 'Devices', 'Assign Synchronizers…');
    const sync = page.locator('html-import.oc-sync');
    await sync.getByRole('button', {name: 'Save Assignment', exact: true}).click();
    await sync.waitFor({state: 'detached'});
    assert.ok(await energy.isEnabled());

    await openMenuCommand(page, 'Utilities', 'Sharpness');
    await focus.getByText('Illumination · Replacement flashlamp', {exact: true}).waitFor();
    await focus.getByRole('button', {name: 'Close', exact: true}).last().click();
    await focus.waitFor({state: 'detached'});
}

async function verifyInterframeControl(page) {
    const mode = page.locator('select[name="mode"]');
    const interframe = page.getByRole(
        'spinbutton',
        {
            name: 'Interframe time (µs)',
            exact: true
        }
    );
    assert.equal(await interframe.inputValue(), '60');
    await interframe.fill('75');
    const start = page.getByRole('button', {name: 'Start Capture', exact: true});
    const result = page.locator('html-import.oc-result');
    const projectId = new URL(page.url()).searchParams.get('project');
    const projectUrl = new URL('/api/projects/' + projectId, page.url());
    const initial = await (await page.request.get(projectUrl.href)).json();
    await interframe.press('Enter');
    await start.press('Enter');
    await start.press('Space');
    assert.equal(await result.count(), 0);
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

        await start.click();
        assert.equal(await result.locator('dd').first().innerText(), label);
        assert.equal(await result.locator('dt').nth(1).innerText(), countLabel);
        assert.equal(await result.locator('dd').nth(1).innerText(), '100');
        assert.equal(await result.locator('dd').last().innerText(), label === 'Double Exposure' ? '200' : '100');
        await result.getByRole('button', {name: 'Close'}).last().click();
        await result.waitFor({state: 'detached'});
    }

    await page.getByRole('button', {name: 'Send', exact: true}).click();
    assert.equal(await interframe.inputValue(), '75');
    await page.getByText('Acquisition settings saved', {exact: true}).waitFor();
}

async function verifyPreviewCameras(page) {
    const camera = page.getByRole('combobox', {name: 'Preview camera'});
    const tree = page.locator('#project-tree');
    const caption = page.locator('#frame-name');
    await page.getByRole('button', {name: 'Preferences'}).click();
    await page.getByRole('menuitemcheckbox', {name: 'Show frame filename'}).click();
    assert.ok(await caption.isVisible());

    async function checkDisplayedFrame(slot, name, cameraIndex, frameIndex) {
        assert.equal(await camera.locator('option:checked').innerText(), slot);
        assert.equal(await caption.innerText(), name);
        const selected = tree.locator('[data-frame][aria-current="true"]');
        assert.equal(await selected.count(), 1);
        assert.equal(await selected.innerText(), name);

        const matches = await page.locator('#preview-frame').evaluate(
            async function matchesSampleImage(canvas, indices) {
                const {drawSampleFrame} = await import('/static/src/components/sample-preview.js');
                const expected = document.createElement('canvas');
                expected.width = canvas.width;
                expected.height = canvas.height;
                drawSampleFrame(expected, indices.frameIndex, indices.cameraIndex);
                return expected.toDataURL() === canvas.toDataURL();
            },
            {
                cameraIndex,
                frameIndex
            }
        );
        assert.ok(matches, `Preview pixels must match ${name}`);
    }

    await checkDisplayedFrame('cam0', 'cam0_img_00000a.tiff', 0, 0);
    await camera.selectOption({label: 'cam1'});
    await checkDisplayedFrame('cam1', 'cam1_img_00000a.tiff', 1, 0);
    await tree.getByRole('button', {name: 'cam0_img_00001b.tiff'}).click();
    await checkDisplayedFrame('cam0', 'cam0_img_00001b.tiff', 0, 3);
    await camera.selectOption({label: 'cam1'});
    await checkDisplayedFrame('cam1', 'cam1_img_00001b.tiff', 1, 3);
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
    assert.equal(await laser.inputValue(), 'laser-evergreen');
    assert.equal(await assignment.getByLabel('Channel 8 function').inputValue(), 'camera-1');
    assert.ok(
        await save.evaluate(
            function isFocused(control) {
                return document.activeElement === control;
            }
        )
    );
    assert.equal(JSON.parse(await readFile(file, 'utf8')).synchronizer.laserProfileId, 'laser-openlds');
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
    const legacyProject = JSON.parse(await readFile(createdFile, 'utf8'));
    assert.equal(legacyProject.imageLayout, 'Per camera');
    // The host accepts U+0085 as whitespace in an existing project's layout.
    legacyProject.imageLayout = '\u0085Per camera\u0085';
    await writeFile(createdFile, JSON.stringify(legacyProject), 'utf8');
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
    assert.equal(savedProject.imageLayout, legacyProject.imageLayout);

    await page.getByRole('button', {name: 'project.json', exact: true}).click();
    assert.equal(await operator.inputValue(), 'Lab operator');
    assert.ok(await imageLayout.isDisabled());
    assert.equal(await imageLayout.inputValue(), 'Per camera');
    await editor.getByRole('button', {name: 'Cancel'}).click();
    await stubFolderPicker(page, 'load', path.join(projectRoot, 'jet-experiment'));
    await openMenuCommand(page, 'Projects', 'Load Project…');
    await page.waitForURL('**/?project=jet-experiment');
    assert.equal(new URL(page.url()).searchParams.get('project'), 'jet-experiment');

    for (const [item, profile, filename] of [
        ['Camera Profiles…', 'a2a1920-160um', 'camera-profiles'],
        ['Synchronizer Profiles…', 'OpenSync lab', 'sync-profiles']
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
            deviceId: 'camera-device-02',
            profileId: 'camera-ace2',
            slot: 'cam1'
        }
    );
    await verifyPreviewCameras(page);
    await verifyAssignedIllumination(page);
    assert.deepEqual(errors, []);
    assert.deepEqual(remoteRequests, []);
}

test('projects persist and a rejected save keeps the Arcane assignment draft and focus', verifyWorkspace);
