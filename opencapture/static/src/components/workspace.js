import {request} from '../api.js';
import {bindCapture, showApply} from './acquisition.js';
import {showError} from './dialog.js';
import { sampleCaptureSummary } from '../entities/capture.js';
import {element as htmlElement, icon} from './controls.js';
import { bindWorkspaceMenus } from './menus.js';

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
        addFile(slot, `${slot}.json`, 'roi', `Open Camera Parameters for ${slot}`);
    }

    if (synchronizer) {
        const name = synchronizer.name.trim() || 'Synchronizer';
        addFile('synchronizer', `${name.toLowerCase()}.json`, 'synchronizer', `View the assignment for ${name}`);
    }

    list.replaceChildren(...files);
}

function readFolderOnOpen(list, id, path, clearImage) {
    const folder = list.parentElement;
    const contents = htmlElement('div', 'ws-disk-files');
    list.append(contents);

    let subfolders = new Map();
    let version = 0;

    async function readFolder() {
        const current = ++version;
        if (!folder.open || !folder.isConnected) {
            return;
        }

        try {
            const base = '/api/projects/' + encodeURIComponent(id);
            const data = await request(base + '/files?path=' + encodeURIComponent(path));
            if (current !== version || !folder.isConnected) {
                return;
            }

            const children = document.createDocumentFragment();
            const selected = folder.closest('#project-tree').dataset.selectedImage;
            const hadSelection = contents.querySelector('[aria-current="true"]');
            const nextFolders = new Map();

            for (const entry of data.entries) {
                const relative = path + '/' + entry.name;
                if (entry.directory) {
                    let child = subfolders.get(entry.name);
                    if (child) {
                        if (child.folder.open) {
                            void child.refresh();
                        }

                        children.append(child.folder);
                    } else {
                        const list = treeFolder(children, entry.name, false);
                        child = {
                            folder: list.parentElement,
                            refresh: readFolderOnOpen(list, id, relative, clearImage)
                        };
                    }

                    nextFolders.set(entry.name, child);
                    continue;
                }

                const source = entry.view ?? base + '/file?path=' + encodeURIComponent(relative);
                const original = new URL(source, document.baseURI);
                original.searchParams.delete('view');

                const button = treeFile(children, entry.name);
                button.dataset.image = original.href;
                if (original.href === selected) {
                    button.setAttribute('aria-current', 'true');
                }
            }

            if (!children.childElementCount) {
                children.append(htmlElement('small', 'ws-tree-empty', 'Empty folder'));
            }

            contents.replaceChildren(children);
            subfolders = nextFolders;

            if (hadSelection && !contents.querySelector('[aria-current="true"]')) {
                clearImage();
            }
        } catch (error) {
            if (folder.isConnected && current === version) {
                await showError('Folder could not be opened', error);
            }
        }
    }

    folder.addEventListener('toggle', readFolder);
    return readFolder;
}

function renderTree(container, project, clearImage) {
    container.replaceChildren();
    const contents = treeFolder(container, project.name, true);
    const frames = treeFolder(contents, 'images', true);
    const refreshImages = readFolderOnOpen(frames, project.id, 'images', clearImage);

    const calibration = treeFolder(contents, 'calibration', false);
    const openCalibration = htmlElement('button', 'ws-tree-file', 'Capture Calibration Images');
    openCalibration.type = 'button';
    openCalibration.dataset.command = 'calibration';
    calibration.append(openCalibration);
    const refreshCalibration = readFolderOnOpen(calibration, project.id, 'calibration', clearImage);

    const history = treeFolder(contents, 'calibration_history', false);
    const refreshHistory = readFolderOnOpen(history, project.id, 'calibration_history', clearImage);

    const devices = treeFolder(contents, 'devices', true);
    devices.classList.add('ws-device-files');
    treeFile(contents, 'project.json', 'settings');
    treeFile(contents, 'notes.md', 'notes').title = 'Edit the notes stored in project.json';

    return {
        images: refreshImages,
        calibration: refreshCalibration,
        history: refreshHistory
    };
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
    const image = element.querySelector('#project-image');
    const download = element.querySelector('#image-download');
    const empty = element.querySelector('#preview-empty');
    const imageStatus = empty.querySelector('strong');
    const createProject = empty.querySelector('button');
    const filename = element.querySelector('#frame-name');
    const form = document.querySelector('#sample-capture');
    const controls = form.elements;
    const acquisitionNumbers = {
        interframeUs: controls.namedItem('spacing'),
        diodePulseDurationUs: controls.namedItem('diode-duration'),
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
    const sampleCountLabel = form.querySelector('#samples-label');
    const primary = form.querySelector('#sample-result-button');
    const save = form.querySelector('#capture-save');
    const apply = form.querySelector('#capture-apply');
    const startMode = form.querySelector('#capture-start-mode');
    const continueOnFault = nav.querySelector('[data-command="continue-on-frame-fault"]');
    const keepIncomplete = nav.querySelector('[data-command="keep-incomplete-capture"]');
    const capture = bindCapture(
        element,
        primary,
        saveAcquisition,
        function refreshSavedImages() {
            return folders?.images();
        }
    );
    const resultItem = nav.querySelector('[data-command="sample-result"]');
    const status = element.querySelector('#workspace-status');
    const panelToggle = element.querySelector('.ws-project-toggle');

    let snapshot = null;
    let acquisitionProject;
    let acquisitionEdited = false;
    let savingAcquisition = false;
    let folders;
    let imageRequest = 0;
    let showFilename = false;

    function resetImage() {
        imageRequest++;
        delete tree.dataset.selectedImage;
        image.removeAttribute('src');
        image.hidden = true;
        image.alt = '';
        download.removeAttribute('href');
        download.hidden = true;
        filename.hidden = true;
        filename.textContent = '';

        empty.hidden = false;
        createProject.hidden = Boolean(snapshot);
        imageStatus.textContent = snapshot
            ? 'Select an image from images or calibration.'
            : 'No project open';
    }

    async function selectImage(button) {
        const version = ++imageRequest;
        const original = button.dataset.image;
        const name = button.textContent;
        tree.querySelector('[data-image][aria-current]')?.removeAttribute('aria-current');
        tree.dataset.selectedImage = original;
        button.setAttribute('aria-current', 'true');

        download.href = original;
        download.hidden = false;
        filename.textContent = name;
        filename.hidden = true;
        image.hidden = true;
        empty.hidden = false;
        imageStatus.textContent = 'Loading ' + name + '…';

        const preview = new URL(original);
        preview.searchParams.set('preview', '1');
        image.alt = name;
        image.src = preview.href;

        try {
            await image.decode();
        } catch {
            if (version === imageRequest) {
                imageStatus.textContent = 'Could not open ' + name + '.';
            }
            return;
        }

        if (version === imageRequest) {
            image.hidden = false;
            empty.hidden = true;
            filename.hidden = !showFilename;
        }
    }

    function syncCaptureControls() {
        acquisitionNumbers.interframeUs.disabled = mode.value === 'single_exposure';
        sampleCountLabel.textContent = mode.value === 'double_exposure_ab' ? 'Pair count' : 'Samples';

        const triggered = triggerMode.value === 'triggered';
        acquisitionNumbers.repetitionFrequencyHz.disabled = triggered;
        acquisitionNumbers.triggerSkips.disabled = !triggered;
        acquisitionNumbers.triggerDelayUs.disabled = !triggered;
        form.querySelector('#external-trigger-rate').hidden = !triggered;
    }

    function restoreAcquisition(acquisition) {
        form.reset();
        startMode.value = acquisition?.start ?? 'software';
        const continueChecked = acquisition?.onOvertrigger === 'continue';
        continueOnFault.setAttribute('aria-checked', String(continueChecked));
        const keepChecked = acquisition?.keepIncompleteCapture === true;
        keepIncomplete.setAttribute('aria-checked', String(keepChecked));

        if (acquisition) {
            const timingFields = ['repetitionFrequencyHz', 'triggerSkips', 'triggerDelayUs', 'warmUpTriggers'];
            for (const [key, input] of Object.entries(acquisitionNumbers)) {
                const fallback = timingFields.includes(key) ? input.defaultValue : '';
                input.value = acquisition[key] ?? fallback;
            }

            const delay = acquisitionNumbers.triggerDelayUs;
            if (delay.valueAsNumber === 0) {
                delay.value = delay.defaultValue;
            }

            triggerMode.value = acquisition.triggerMode;
            mode.value = acquisition.mode;
            saveTiffs.checked = acquisition.saveTiffs;
        }

        sendLive.checked = false;
        sendLive.disabled = true;
        syncCaptureControls();
    }

    function readAcquisition() {
        const continueChecked = continueOnFault.getAttribute('aria-checked') === 'true';
        const draft = {
            start: startMode.value,
            triggerMode: triggerMode.value,
            mode: mode.value,
            onOvertrigger: continueChecked ? 'continue' : 'stop',
            keepIncompleteCapture: keepIncomplete.getAttribute('aria-checked') === 'true',
            saveTiffs: saveTiffs.checked,
            sendLive: false
        };

        for (const [key, input] of Object.entries(acquisitionNumbers)) {
            const invalid = input.validity.badInput || (input.value !== '' && !input.validity.valid);
            const inactiveRate = key === 'repetitionFrequencyHz' && input.valueAsNumber <= 0;
            if (input.disabled && (invalid || inactiveRate)) {
                draft[key] = acquisitionProject.acquisition?.[key] ?? null;
            } else {
                draft[key] = input.value === '' ? null : input.valueAsNumber;
            }
        }

        return draft;
    }

    function setSavingAcquisition(saving) {
        savingAcquisition = saving;
        // Stop must stay reachable even if a settings or Start response stalls.
        for (const control of form.elements) {
            if (control !== primary) {
                control.inert = saving;
            }
        }

        continueOnFault.disabled = !snapshot || saving;
        keepIncomplete.disabled = !snapshot || saving;
    }

    async function saveAcquisition(trigger) {
        if (!acquisitionProject || savingAcquisition || !form.reportValidity()) {
            return;
        }

        const draft = readAcquisition();
        const previousStatus = status.textContent;

        setSavingAcquisition(true);
        status.textContent = 'Saving acquisition settings…';

        let saved;
        try {
            saved = await actions.saveAcquisition(acquisitionProject, draft);
            status.textContent = 'Acquisition settings saved';

            if (trigger === apply) {
                if (!saved.synchronizer.deviceId) {
                    status.textContent = 'Project saved. No synchronizer assigned.';
                    return;
                }

                status.textContent = 'Project saved. Sending to synchronizer…';
                const ready = await showApply(saved, draft.start, trigger);
                status.textContent = ready ? 'Project saved. Settings accepted.' : 'Project saved. Send failed.';
            } else if (trigger === primary) {
                if (draft.saveTiffs) {
                    await capture.start(saved, draft.start);
                } else {
                    await showSampleResult(trigger);
                }
            }
        } catch (error) {
            if (!saved) {
                status.textContent = previousStatus;
                await showError('Acquisition settings could not be saved', error, trigger);
            } else if (trigger === apply) {
                status.textContent = 'Project saved. Send failed.';
                await showError(status.textContent, error, trigger);
            } else {
                await showError('Capture setup failed', error, trigger);
            }
        } finally {
            setSavingAcquisition(false);
        }
    }

    function showSampleResult(trigger) {
        if (!snapshot?.demo || !snapshot.project.cameras.length || !form.reportValidity()) {
            return;
        }

        const samples = acquisitionNumbers.sampleCount.valueAsNumber;
        const summary = sampleCaptureSummary(mode.value, samples, snapshot.project.cameras);
        summary.modeLabel = mode.selectedOptions[0].label;
        summary.countLabel = sampleCountLabel.textContent;
        return actions.open('sample-result', trigger, summary);
    }

    async function activate(command, trigger) {
        if (command === 'frame-label') {
            showFilename = !showFilename;
            nav.querySelector('[data-command="frame-label"]').setAttribute('aria-checked', String(showFilename));
            filename.hidden = image.hidden || !showFilename;
            return;
        }

        if (command === 'continue-on-frame-fault' || command === 'keep-incomplete-capture') {
            const option = command === 'keep-incomplete-capture'
                ? keepIncomplete
                : continueOnFault;
            const checked = option.getAttribute('aria-checked') === 'true';
            option.setAttribute('aria-checked', String(!checked));
            editAcquisition();
            return;
        }

        if (command === 'sample-result') {
            if (!form.checkValidity()) {
                await actions.open('piv', trigger);
                form.reportValidity();
                return;
            }

            await showSampleResult(trigger);
            return;
        }

        const changed = await actions.open(command, trigger);
        if (command === 'calibration') {
            const selected = tree.dataset.selectedImage;
            if (changed && selected && new URL(selected).searchParams.get('path')?.startsWith('calibration/')) {
                resetImage();
            }

            await folders?.calibration();
            await folders?.history();
        }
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
            } else if (button.dataset.image) {
                void selectImage(button);
            } else if (button === panelToggle) {
                const open = layout.classList.toggle('is-panel-open');
                panelToggle.setAttribute('aria-expanded', String(open));

                if (open) {
                    tree.querySelector('summary')?.focus();
                }
            }
        }
    );

    function editAcquisition() {
        acquisitionEdited = true;
        status.textContent = 'Unsaved acquisition settings';
        syncCaptureControls();
    }

    form.addEventListener('input', editAcquisition);

    form.addEventListener('submit', function preventImplicitCapture(event) {
        event.preventDefault();
    });

    save.addEventListener(
        'click',
        function saveSettings() {
            return saveAcquisition(save);
        }
    );

    apply.addEventListener('click', function sendSettings() {
        return saveAcquisition(apply);
    });

    syncCaptureControls();

    return function renderWorkspace(next, reloadAcquisition = false) {
        layout.inert = false;
        form.inert = !next;
        continueOnFault.disabled = !next || savingAcquisition;
        keepIncomplete.disabled = !next || savingAcquisition;
        element.querySelector('.ws-sample-label').hidden = !next?.demo;

        if (!next) {
            capture.select(null);
            snapshot = null;
            acquisitionProject = undefined;
            folders = undefined;

            tree.replaceChildren();
            devices.replaceChildren();
            resetImage();
            status.textContent = 'No project open';
            status.parentElement.classList.remove('is-loaded');
            return;
        }

        const changed = snapshot?.project.id !== next.project.id || snapshot?.projectPath !== next.projectPath;
        const renamed = snapshot?.project.name !== next.project.name;
        snapshot = next;

        const profile = findDevice(next.opensync.profiles, next.project.synchronizer.profileId);
        const minimum = profile?.minExternalRateHz;
        const maximum = profile?.maxExternalRateHz;
        let range = 'unspecified (Hz)';
        if (minimum && maximum) {
            range = `${minimum} to ${maximum} Hz`;
        } else if (minimum) {
            range = `at least ${minimum} Hz`;
        } else if (maximum) {
            range = `at most ${maximum} Hz`;
        }

        form.querySelector('#external-trigger-rate').textContent = `External Trigger rate — ${range}`;

        const diode = next.assignedLaser?.kind === 'diode';
        const energy = acquisitionNumbers.pulseEnergyPercent;
        const duration = acquisitionNumbers.diodePulseDurationUs;
        energy.disabled = diode;
        energy.closest('label').hidden = diode;
        duration.disabled = !diode;
        duration.closest('label').hidden = !diode;
        duration.placeholder = 'Profile default';

        if (changed) {
            capture.select(next.project);
            resetImage();
        }

        const acquisitionChanged = JSON.stringify(acquisitionProject?.acquisition)
            !== JSON.stringify(next.project.acquisition);
        const restore = changed || reloadAcquisition || (!acquisitionEdited && acquisitionChanged);
        if (restore) {
            restoreAcquisition(next.project.acquisition);
            acquisitionEdited = false;
        }

        // Keep the original revision when another session changes the settings under a local draft.
        if (restore || !acquisitionChanged) {
            acquisitionProject = next.project;
        }

        if (changed) {
            folders = renderTree(tree, next.project, resetImage);
        } else if (renamed) {
            tree.querySelector('summary span').textContent = next.project.name;
        }

        const synchronizer = findDevice(next.opensync.devices, next.project.synchronizer.deviceId);
        renderDeviceFiles(tree.querySelector('.ws-device-files'), next.project.cameras, synchronizer);

        const hasCamera = next.project.cameras.length > 0 && next.demo;
        resultItem.setAttribute('aria-disabled', String(!hasCamera));
        resultItem.title = hasCamera ? 'View an illustrative capture result' : 'Assign a sample camera to preview a capture.';

        renderDevices(devices, next.project.cameras, next.opensync.cameraDevices, synchronizer);

        status.textContent = acquisitionEdited ? 'Unsaved acquisition settings' : 'Ready';
        status.parentElement.classList.add('is-loaded');
    };
}
