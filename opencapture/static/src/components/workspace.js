import { sampleCaptureSummary } from '../entities/capture.js';
import { element as htmlElement } from './controls.js';
import { bindWorkspaceMenus } from './menus.js';
import { drawSampleFrame } from './sample-preview.js';

const sampleFiles = [
    'pair_000001_a.tif',
    'pair_000001_b.tif',
    'pair_000002_a.tif',
    'pair_000002_b.tif'
];

function icon(name, extraClass) {
    const image = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    image.classList.add('ws-icon');
    if (extraClass) {
        image.classList.add(extraClass);
    }

    image.setAttribute('viewBox', '0 0 24 24');
    image.setAttribute('aria-hidden', 'true');
    const symbol = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    symbol.setAttribute('href', `#icon-${name}`);
    image.append(symbol);
    return image;
}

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

function renderTree(container, project) {
    container.replaceChildren();
    const contents = treeFolder(container, project.name, true);
    const frames = treeFolder(contents, 'Sample frames', true);
    if (project.sampleFrames) {
        const run = treeFolder(frames, 'run_sample_001', true);
        for (const [index, name] of sampleFiles.entries()) {
            const button = treeFile(run, name);
            button.dataset.frame = String(index);
        }
    } else {
        const empty = htmlElement('p', 'ws-tree-empty', 'No example dataset');
        frames.append(empty);
    }

    const profiles = treeFolder(contents, 'Device profiles', false);
    treeFile(profiles, 'Camera profiles', 'camera-profiles');
    treeFile(profiles, 'Synchronizer profiles', 'sync-profiles');
    treeFile(profiles, 'Flashlamp laser profiles', 'flashlamp-profiles');
    treeFile(profiles, 'Diode laser profiles', 'diode-profiles');
    treeFile(contents, 'opensync.json', 'synchronizer');
    treeFile(contents, 'project.json', 'settings');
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

function renderDevices(container, project, definitions) {
    const cards = [];
    for (const assignment of project.cameras) {
        const device = findDevice(definitions.cameraDevices, assignment.deviceId);
        const card = deviceCard(assignment.slot, 'cameras', 'camera', assignment.slot, device.name);
        const meta = htmlElement('span', 'ws-device-meta');
        meta.append(`${device.connection} · `);

        const status = htmlElement('span', 'ws-assigned', 'Profile assigned');
        meta.append(status);
        card.querySelector('.ws-device-copy').append(meta);
        cards.push(card);
    }

    if (!cards.length) {
        cards.push(deviceCard('camera', 'cameras', 'camera', 'Assign cameras…', 'No sample cameras assigned'));
    }

    const synchronizer = findDevice(definitions.devices, project.synchronizer?.deviceId);
    const description = synchronizer ? `${synchronizer.name} · ${synchronizer.port}` : 'No sample synchronizer assigned';
    const title = synchronizer ? 'Synchronizer' : 'Assign synchronizer…';
    cards.push(deviceCard('synchronizer', 'synchronizer', 'sync', title, description));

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
    const submit = element.querySelector('#sample-result-button');
    const resultItem = nav.querySelector('[data-command="sample-result"]');
    const panelToggle = element.querySelector('.ws-project-toggle');
    let snapshot = null;
    let activeFrame = 0;
    let drawnFrame = '';
    let showFilename = true;

    function updateFrame() {
        const hasCamera = Boolean(camera.value);
        canvas.hidden = !hasCamera;
        empty.hidden = hasCamera;
        filename.hidden = !hasCamera || !showFilename;
        filename.textContent = snapshot.project.sampleFrames ? sampleFiles[activeFrame] : 'Synthetic preview';

        for (const button of tree.querySelectorAll('[data-frame]')) {
            const selected = hasCamera && Number(button.dataset.frame) === activeFrame;
            button.setAttribute('aria-current', String(selected));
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
        const mode = controls.namedItem('mode').value;
        const timing = controls.namedItem('spacing');
        const paired = mode === 'double_exposure_ab';
        timing.disabled = mode === 'single_exposure';
        element.querySelector('#spacing-label').textContent = paired ? 'Programmed A–B time (µs)' : 'Programmed pulse spacing (µs)';

        const triggered = controls.namedItem('trigger-mode').value === 'triggered';
        controls.namedItem('frequency').disabled = triggered;
        controls.namedItem('skips').disabled = !triggered;
        controls.namedItem('delay').disabled = !triggered;

        const exposure = controls.namedItem('exposure').valueAsNumber;
        const energy = controls.namedItem('energy').valueAsNumber;
        if (Number.isFinite(exposure) && exposure > 0 && Number.isFinite(energy) && energy >= 0) {
            const gain = Math.min(2.8, Math.sqrt(exposure / 300) * Math.sqrt(energy / 25));
            canvas.style.filter = `brightness(${gain})`;
        }
    }

    function showSampleResult(trigger) {
        if (!snapshot || !snapshot.project.cameras.length || !form.reportValidity()) {
            return;
        }

        const mode = controls.namedItem('mode').value;
        const samples = controls.namedItem('samples').valueAsNumber;
        const summary = sampleCaptureSummary(mode, samples, snapshot.project.cameras);

        actions.open('sample-result', trigger, summary);
    }

    function activate(command, trigger) {
        if (command === 'frame-label') {
            showFilename = !showFilename;
            nav.querySelector('[data-command="frame-label"]').setAttribute('aria-checked', String(showFilename));
            if (snapshot) {
                updateFrame();
            }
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
    form.addEventListener('input', syncCaptureControls);
    form.addEventListener(
        'reset',
        function refreshDefaults() {
            requestAnimationFrame(syncCaptureControls);
        }
    );
    form.addEventListener(
        'submit',
        function previewCapture(event) {
            event.preventDefault();
            showSampleResult(submit);
        }
    );

    syncCaptureControls();
    return function renderWorkspace(next) {
        layout.inert = !next;
        if (!next) {
            element.querySelector('#workspace-status').textContent = 'No project open';
            element.querySelector('.ws-status').classList.remove('is-loaded');
            return;
        }

        const changed = snapshot?.project.id !== next.project.id;
        const renamed = snapshot?.project.name !== next.project.name;
        snapshot = next;
        if (changed) {
            activeFrame = 0;
            drawnFrame = '';
            form.reset();
            renderTree(tree, next.project);
        } else if (renamed) {
            tree.querySelector('summary span').textContent = next.project.name;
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

        const hasCamera = next.project.cameras.length > 0;
        camera.disabled = !hasCamera;
        submit.disabled = !hasCamera;
        submit.title = hasCamera ? 'View an illustrative capture result' : 'Assign a sample camera to preview a capture.';
        resultItem.setAttribute('aria-disabled', String(!hasCamera));
        resultItem.title = submit.title;

        renderDevices(devices, next.project, next.opensync);
        updateFrame();
        element.querySelector('#workspace-status').textContent = 'Project loaded';
        element.querySelector('.ws-status').classList.add('is-loaded');
    };
}
