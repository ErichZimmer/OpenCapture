import {request} from '../api.js';
import {bindCapture, showApply} from './acquisition.js';
import {showError} from './dialog.js';
import { sampleCaptureSummary } from '../entities/capture.js';
import {element as htmlElement, icon} from './controls.js';
import { bindWorkspaceMenus } from './menus.js';
import { drawSampleFrame } from './sample-preview.js';

const sampleExposures = ['00000a', '00000b', '00001a', '00001b'];

function treeFolder(list, title, expanded) {
    const folder = document.createElement('details');
    folder.open = expanded;

    const summary = document.createElement('summary');
    const label = htmlElement('span', '', title);
    summary.append(icon('right', 'ws-twisty'), icon('folder', 'ws-folder-icon'), label);

    const children = htmlElement('div', 'ws-tree-children');
    folder.append(summary, children);
    list.append(folder);
    return children;
}

function treeFile(list, label, command) {
    const button = htmlElement('button', 'ws-tree-file');
    button.type = 'button';
    if (command) {
        button.dataset.command = command;
    }

    const name = htmlElement('span', '', label);
    button.append(icon('file'), name);
    list.append(button);
    return button;
}

function renderDeviceFiles(list, cameras, synchronizer) {
    const existing = new Map();
    for (const item of list.children) {
        existing.set(item.dataset.entry, item);
    }

    const files = [];

    function addFile(key, label, command, title) {
        const item = existing.get(key) ?? treeFile(list, label, command);
        item.dataset.entry = key;
        item.querySelector('span').textContent = label;
        item.title = title;
        files.push(item);
    }

    for (const {slot} of cameras) {
        addFile(slot, `${slot}.json`, 'cameras', 'View the camera assignment stored in project.json');
    }

    if (synchronizer) {
        const name = synchronizer.name.trim() || 'Synchronizer';
        addFile('synchronizer', `${name.toLowerCase()}.json`, 'synchronizer', `View the assignment for ${name}`);
    }

    list.replaceChildren(...files);
}

function renderSampleFiles(list, cameras) {
    const files = document.createDocumentFragment();
    for (const {deviceId, slot} of cameras) {
        for (const [index, exposure] of sampleExposures.entries()) {
            const button = treeFile(files, `${slot}_img_${exposure}.tiff`);
            button.dataset.cameraId = deviceId;
            button.dataset.frame = String(index);
        }
    }

    list.replaceChildren(files);
}

function readFolderOnOpen(list, id, path) {
    const folder = list.parentElement;
    let version = 0;

    folder.addEventListener('toggle', async function readFolder() {
        const current = ++version;
        if (!folder.open) {
            return;
        }

        try {
            const base = '/api/projects/' + encodeURIComponent(id);
            const data = await request(base + '/files?path=' + encodeURIComponent(path));
            if (current !== version || !folder.isConnected) {
                return;
            }

            list.querySelector('.ws-disk-files')?.remove();
            const children = htmlElement('div', 'ws-disk-files');
            for (const entry of data.entries) {
                const relative = path + '/' + entry.name;
                if (entry.directory) {
                    readFolderOnOpen(treeFolder(children, entry.name, false), id, relative);
                } else {
                    const link = htmlElement('a', 'ws-tree-file', entry.name);
                    link.href = entry.view ?? (base + '/file?view=1&path=' + encodeURIComponent(relative));
                    link.target = '_blank';
                    link.rel = 'noopener';
                    link.prepend(icon('file'));
                    children.append(link);
                }
            }

            if (!children.childElementCount) {
                children.append(htmlElement('small', 'ws-tree-empty', 'Empty folder'));
            }

            list.append(children);
        } catch (error) {
            if (folder.isConnected && current === version) {
                await showError('Folder could not be opened', error);
            }
        }
    });
}

function renderTree(container, project, demo) {
    container.replaceChildren();
    const contents = treeFolder(container, project.name, true);
    const frames = treeFolder(contents, 'images', true);
    readFolderOnOpen(frames, project.id, 'images');
    if (demo && project.sampleFrames) {
        const run = treeFolder(frames, 'run_date_261123_time_093012', true);
        run.parentElement.title = 'Illustrative sample dataset';
        run.classList.add('ws-sample-images');
    }

    const calibration = treeFolder(contents, 'calibration', false);
    const openCalibration = htmlElement('button', 'ws-tree-file', 'Capture Calibration Images');
    openCalibration.type = 'button';
    openCalibration.dataset.command = 'calibration';
    calibration.append(openCalibration);
    if (!demo) {
        readFolderOnOpen(calibration, project.id, 'calibration');
    }

    const devices = treeFolder(contents, 'devices', true);
    devices.classList.add('ws-device-files');
    treeFile(contents, 'project.json', 'settings');
    treeFile(contents, 'notes.md', 'notes').title = 'Edit the notes stored in project.json';
}

function findDevice(records, id) {
    return records.find(
        function hasDeviceId(record) {
            return record.id === id;
        }
    );
}

function deviceCard(key, command, symbol, name, description) {
    const button = htmlElement('button', 'ws-device');
    button.type = 'button';
    button.dataset.deviceKey = key;
    button.dataset.command = command;

    const copy = htmlElement('span', 'ws-device-copy');
    const title = htmlElement('strong', '', name);
    const model = htmlElement('span', 'ws-device-model', description);
    copy.append(title, model);
    button.append(icon(symbol), copy);
    return button;
}

function renderDevices(container, cameras, cameraDevices, synchronizer) {
    const cards = [];
    for (const assignment of cameras) {
        const device = findDevice(cameraDevices, assignment.deviceId);
        const card = deviceCard(assignment.slot, 'cameras', 'camera', assignment.slot, device.name);
        const meta = htmlElement('span', 'ws-device-meta');
        meta.append(`${device.connection} · `);

        const match = assignment.profileId === device.defaultProfileId;
        const status = htmlElement('span', 'ws-assigned', match ? 'Profile matched' : 'Profile assigned');
        meta.append(device.connected === false ? htmlElement('span', '', 'Offline') : status);
        card.querySelector('.ws-device-copy').append(meta);
        cards.push(card);
    }

    if (!cards.length) {
        cards.push(deviceCard('camera', 'cameras', 'camera', 'Assign cameras…', 'No cameras assigned'));
    }

    let description = 'No synchronizer assigned';
    if (synchronizer) {
        description = synchronizer.connected ? 'Connected' : 'Offline';
    }

    const title = synchronizer ? 'Synchronizer' : 'Assign synchronizer…';
    const syncCard = deviceCard('synchronizer', 'synchronizer', 'sync', title, description);
    if (synchronizer) {
        syncCard.title = `${synchronizer.name} · ${synchronizer.port}`;
    }

    cards.push(syncCard);

    // Keep the original button as the return-focus target when a dialog saves.
    const existing = new Map();
    for (const card of container.children) {
        existing.set(card.dataset.deviceKey, card);
    }

    const updated = [];
    for (const card of cards) {
        const previous = existing.get(card.dataset.deviceKey);
        if (previous) {
            previous.replaceChildren(...card.childNodes);
            previous.title = card.title;
            updated.push(previous);
        } else {
            updated.push(card);
        }
    }

    container.replaceChildren(...updated);
}

export function mountWorkspace(element, actions) {
    const layout = element.querySelector('.ws-layout');
    const nav = element.querySelector('.ws-menubar');
    const tree = element.querySelector('#project-tree');
    const devices = element.querySelector('#assigned-devices');
    const camera = element.querySelector('#preview-camera');
    const canvas = element.querySelector('#preview-frame');
    const empty = element.querySelector('#preview-empty');
    const filename = element.querySelector('#frame-name');
    const form = element.querySelector('#sample-capture');
    const controls = form.elements;
    const acquisitionNumbers = {
        exposureUs: controls.namedItem('exposure'),
        interframeUs: controls.namedItem('spacing'),
        pulseEnergyPercent: controls.namedItem('energy'),
        sampleCount: controls.namedItem('samples'),
        repetitionFrequencyHz: controls.namedItem('frequency'),
        triggerSkips: controls.namedItem('skips'),
        triggerDelayUs: controls.namedItem('delay'),
        warmUpTriggers: controls.namedItem('warm-up')
    };
    const triggerMode = controls.namedItem('trigger-mode');
    const mode = controls.namedItem('mode');
    const saveTiffs = controls.namedItem('save-tiffs');
    const sendLive = controls.namedItem('send-live');
    const sampleCountLabel = element.querySelector('#samples-label');
    const submit = element.querySelector('#sample-result-button');
    const apply = element.querySelector('#capture-apply');
    const startMode = element.querySelector('#capture-start-mode');
    const continueOnFault = nav.querySelector('[data-command="continue-on-frame-fault"]');
    const capture = bindCapture(element);
    const resultItem = nav.querySelector('[data-command="sample-result"]');
    const status = element.querySelector('#workspace-status');
    const panelToggle = element.querySelector('.ws-project-toggle');

    let snapshot = null;
    let acquisitionProject;
    let acquisitionEdited = false;
    let savingAcquisition = false;
    let activeFrame = 0;
    let drawnFrame = '';
    let showFilename = false;

    function updateFrame() {
        const hasCamera = Boolean(camera.value) && Boolean(snapshot?.demo);
        canvas.hidden = !hasCamera;
        empty.hidden = hasCamera;
        filename.hidden = !hasCamera || !showFilename;
        filename.textContent = 'Synthetic preview';

        for (const button of tree.querySelectorAll('[data-frame]')) {
            const selected = button.dataset.cameraId === camera.value && Number(button.dataset.frame) === activeFrame;
            button.setAttribute('aria-current', String(selected));

            if (selected) {
                filename.textContent = button.textContent;
            }
        }

        if (!hasCamera) {
            drawnFrame = '';
            return;
        }

        const key = `${camera.value}:${activeFrame}`;
        if (drawnFrame !== key) {
            const index = snapshot.opensync.cameraDevices.findIndex(
                function isSelectedDevice(device) {
                    return device.id === camera.value;
                }
            );
            drawSampleFrame(canvas, activeFrame, index);
            drawnFrame = key;
        }
    }

    function syncCaptureControls() {
        acquisitionNumbers.interframeUs.disabled = mode.value === 'single_exposure';
        sampleCountLabel.textContent = mode.value === 'double_exposure_ab' ? 'Pair count' : 'Samples';

        const triggered = triggerMode.value === 'triggered';
        acquisitionNumbers.repetitionFrequencyHz.disabled = triggered;
        acquisitionNumbers.triggerSkips.disabled = !triggered;
        acquisitionNumbers.triggerDelayUs.disabled = !triggered;
    }

    function applySampleSettings() {
        const exposure = acquisitionNumbers.exposureUs.valueAsNumber;
        const energyInput = acquisitionNumbers.pulseEnergyPercent;
        const energy = energyInput.disabled ? 25 : energyInput.valueAsNumber;
        if (Number.isFinite(exposure) && exposure > 0 && Number.isFinite(energy) && energy >= 0) {
            const gain = Math.min(2.8, Math.sqrt(exposure / 300) * Math.sqrt(energy / 25));
            canvas.style.filter = `brightness(${gain})`;
        }
    }

    function restoreAcquisition(acquisition, selectedStart) {
        form.reset();
        startMode.value = selectedStart;
        const continueChecked = acquisition?.onOvertrigger === 'continue';
        continueOnFault.setAttribute('aria-checked', String(continueChecked));

        if (acquisition) {
            for (const [key, input] of Object.entries(acquisitionNumbers)) {
                input.value = acquisition[key] ?? '';
            }

            triggerMode.value = acquisition.triggerMode;
            mode.value = acquisition.mode;
            saveTiffs.checked = acquisition.saveTiffs;
        }

        sendLive.checked = false;
        sendLive.disabled = true;
        syncCaptureControls();
        applySampleSettings();
    }

    function readAcquisition() {
        const continueChecked = continueOnFault.getAttribute('aria-checked') === 'true';
        const draft = {
            triggerMode: triggerMode.value,
            mode: mode.value,
            onOvertrigger: continueChecked ? 'continue' : 'stop',
            saveTiffs: saveTiffs.checked,
            sendLive: false
        };

        for (const [key, input] of Object.entries(acquisitionNumbers)) {
            const invalid = input.validity.badInput || (input.value !== '' && !input.validity.valid);
            if (input.disabled && invalid) {
                draft[key] = acquisitionProject.acquisition?.[key] ?? null;
            } else {
                draft[key] = input.value === '' ? null : input.valueAsNumber;
            }
        }

        return draft;
    }

    async function saveAcquisition(trigger) {
        if (!acquisitionProject || savingAcquisition || !form.reportValidity()) {
            return;
        }

        const draft = readAcquisition();
        const selectedStart = startMode.value;
        const previousStatus = status.textContent;

        savingAcquisition = true;
        form.inert = true;
        continueOnFault.disabled = true;
        status.textContent = 'Saving acquisition settings…';

        try {
            await actions.saveAcquisition(acquisitionProject, draft);
            status.textContent = 'Acquisition settings saved';
        } catch (error) {
            status.textContent = previousStatus;
            await showError('Acquisition settings could not be saved', error);
            return;
        } finally {
            savingAcquisition = false;
            form.inert = !snapshot;
            continueOnFault.disabled = !snapshot;

            if (status.textContent === 'Saving acquisition settings…') {
                status.textContent = previousStatus;
            }

            trigger?.focus({preventScroll: true});
        }

        try {
            if (trigger === apply) {
                await showApply(acquisitionProject, selectedStart, trigger);
            } else if (trigger === submit && draft.saveTiffs) {
                await capture.start(acquisitionProject, selectedStart);
            } else if (trigger === submit) {
                await showSampleResult(trigger);
            }
        } catch (error) {
            await showError('Capture setup failed', error, trigger);
        }
    }

    function showSampleResult(trigger) {
        if (!snapshot?.demo || !snapshot.project.cameras.length || !form.reportValidity()) {
            return;
        }

        applySampleSettings();

        const samples = acquisitionNumbers.sampleCount.valueAsNumber;
        const summary = sampleCaptureSummary(mode.value, samples, snapshot.project.cameras);
        summary.modeLabel = mode.selectedOptions[0].label;
        summary.countLabel = sampleCountLabel.textContent;
        return actions.open('sample-result', trigger, summary);
    }

    function activate(command, trigger) {
        if (command === 'send-settings') {
            return saveAcquisition(trigger);
        }

        if (command === 'frame-label') {
            showFilename = !showFilename;
            nav.querySelector('[data-command="frame-label"]').setAttribute('aria-checked', String(showFilename));
            if (snapshot) {
                updateFrame();
            }

            return;
        }

        if (command === 'continue-on-frame-fault') {
            const checked = continueOnFault.getAttribute('aria-checked') === 'true';
            continueOnFault.setAttribute('aria-checked', String(!checked));
            editAcquisition();
            return;
        }

        if (command === 'sample-result') {
            showSampleResult(trigger);
            return;
        }

        actions.open(command, trigger);
    }

    bindWorkspaceMenus(nav, activate);
    layout.addEventListener(
        'click',
        function activateWorkspaceControl(event) {
            const button = event.target.closest('button');
            if (!button) {
                return;
            }

            if (button.dataset.command) {
                activate(button.dataset.command, button);
            } else if (button.dataset.frame !== undefined && snapshot) {
                camera.value = button.dataset.cameraId;
                activeFrame = Number(button.dataset.frame);
                updateFrame();
            } else if (button === panelToggle) {
                const open = layout.classList.toggle('is-panel-open');
                panelToggle.setAttribute('aria-expanded', String(open));

                if (open) {
                    tree.querySelector('summary')?.focus();
                }
            }
        }
    );

    camera.addEventListener('change', updateFrame);

    function editAcquisition() {
        acquisitionEdited = true;
        status.textContent = 'Unsaved acquisition settings';
        syncCaptureControls();
    }

    form.addEventListener('input', editAcquisition);

    form.addEventListener('submit', function preventImplicitCapture(event) {
        event.preventDefault();
    });

    apply.addEventListener('click', function applyOpenSync() {
        return saveAcquisition(apply);
    });

    submit.addEventListener('click', function startCapture(event) {
        // Keyboard activation synthesizes a click with no pointer click count.
        if (event.detail > 0) {
            return saveAcquisition(submit);
        }
    });

    syncCaptureControls();

    return function renderWorkspace(next, reloadAcquisition = false) {
        layout.inert = false;
        form.inert = !next || savingAcquisition;
        continueOnFault.disabled = !next || savingAcquisition;
        element.querySelector('.ws-sample-label').hidden = !next?.demo;
        element.querySelector('.ws-preview-source').hidden = !next?.demo;

        const emptyTitle = empty.querySelector('strong');
        const emptyAction = empty.querySelector('button');

        if (!next) {
            snapshot = null;
            acquisitionProject = undefined;

            canvas.hidden = true;
            empty.hidden = false;
            camera.disabled = true;
            emptyTitle.textContent = 'No project open';
            emptyAction.dataset.command = 'create';
            emptyAction.textContent = 'Create Project…';
            status.textContent = 'No project open';
            element.querySelector('.ws-status').classList.remove('is-loaded');
            return;
        }

        emptyAction.dataset.command = 'cameras';
        emptyAction.textContent = 'Assign cameras…';
        emptyTitle.textContent = next.project.cameras.length ? 'Camera assigned' : 'No camera assigned';

        const changed = snapshot?.project.id !== next.project.id || snapshot?.projectPath !== next.projectPath;
        const renamed = snapshot?.project.name !== next.project.name;
        const sampleFramesChanged = snapshot?.project.sampleFrames !== next.project.sampleFrames;
        snapshot = next;

        const fixedPulse = next.assignedLaser?.kind === 'diode';
        acquisitionNumbers.pulseEnergyPercent.disabled = fixedPulse;
        element.querySelector('#energy-label').textContent = fixedPulse
            ? 'Pulse energy (unsupported for diode)'
            : 'Pulse energy (%)';

        if (changed) {
            capture.select(next.project);
            activeFrame = 0;
            drawnFrame = '';
        }

        const acquisitionChanged = JSON.stringify(acquisitionProject?.acquisition)
            !== JSON.stringify(next.project.acquisition);
        const restore = changed || reloadAcquisition || (!acquisitionEdited && acquisitionChanged);
        if (restore) {
            restoreAcquisition(next.project.acquisition, changed ? 'software' : startMode.value);
            acquisitionEdited = false;
        }

        // Keep the original revision when another session changes the settings under a local draft.
        if (restore || !acquisitionChanged) {
            acquisitionProject = next.project;
        }

        if (changed || sampleFramesChanged) {
            renderTree(tree, next.project, next.demo);
        } else if (renamed) {
            tree.querySelector('summary span').textContent = next.project.name;
        }

        const synchronizer = findDevice(next.opensync.devices, next.project.synchronizer.deviceId);
        renderDeviceFiles(tree.querySelector('.ws-device-files'), next.project.cameras, synchronizer);

        if (next.demo && next.project.sampleFrames) {
            renderSampleFiles(tree.querySelector('.ws-sample-images'), next.project.cameras);
        }

        const previousCamera = camera.value;
        const options = [];
        for (const assignment of next.project.cameras) {
            options.push(new Option(assignment.slot, assignment.deviceId));
        }

        if (!options.length) {
            options.push(new Option('None', ''));
        }

        camera.replaceChildren(...options);
        if (!changed && options.some(
            function isPreviousCamera(option) {
                return option.value === previousCamera;
            }
        )) {
            camera.value = previousCamera;
        }

        const hasCamera = next.project.cameras.length > 0 && next.demo;
        camera.disabled = !hasCamera;
        submit.title = 'Save project settings and start a finite capture with Save TIFFs selected';
        resultItem.setAttribute('aria-disabled', String(!hasCamera));
        resultItem.title = hasCamera ? 'View an illustrative capture result' : 'Assign a sample camera to preview a capture.';

        renderDevices(devices, next.project.cameras, next.opensync.cameraDevices, synchronizer);
        updateFrame();

        status.textContent = acquisitionEdited ? 'Unsaved acquisition settings' : 'Ready';
        element.querySelector('.ws-status').classList.add('is-loaded');
    };
}
