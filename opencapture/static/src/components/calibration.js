import {request} from '../api.js';
import {button, element} from './controls.js';
import {createDialog, showError} from './dialog.js';

function captureLabel(number) {
    return 'Capture ' + String(number).padStart(5, '0');
}

async function confirmAction(label, prompt, trigger) {
    const dialog = await createDialog(label + ' calibration images', 'message', trigger);
    const cancel = button('Cancel', dialog.close);
    let confirmed = false;
    const accept = button(
        label,
        function confirm() {
            confirmed = true;
            dialog.close();
        },
        label === 'Save' ? 'oc-button oc-primary' : 'oc-button oc-danger'
    );

    dialog.body.append(element('p', 'oc-message', prompt));
    dialog.footer.append(cancel, accept);
    await dialog.showUntilClosed(cancel);
    return confirmed;
}

export async function showCalibration(projectId, trigger) {
    const dialog = await createDialog('Capture Calibration Images', 'calibration', trigger);
    dialog.host.configure({dismissible: false});
    dialog.body.append(document.querySelector('#calibration-window').content.cloneNode(true));

    const utility = '/api/projects/' + encodeURIComponent(projectId) + '/calibration/';
    const base = utility + crypto.randomUUID();
    const saved = utility + 'saved';

    const timings = dialog.body.querySelectorAll('[name="cal-timing"]');
    const retain = dialog.body.querySelector('#cal-retain');
    const rate = dialog.body.querySelector('#cal-rate');
    const z = dialog.body.querySelector('#cal-z');
    const units = dialog.body.querySelector('#cal-units');
    const camera = dialog.body.querySelector('#cal-camera');
    const image = dialog.body.querySelector('[data-role="image"]');
    const imageStatus = dialog.body.querySelector('[data-role="image-status"]');
    const title = dialog.body.querySelector('[data-role="frame-title"]');
    const groups = dialog.body.querySelector('.cal-groups');
    const softwareTrigger = dialog.body.querySelector('[data-action="software-trigger"]');
    const remove = dialog.body.querySelector('[data-action="remove"]');

    const status = element('span', 'cal-status', 'Opening…');
    status.setAttribute('role', 'status');

    let snapshot;
    let savedGroups = [];
    let timing = 'timed';

    let selected = null;
    let reviewingSaved = false;
    let offline = false;
    let replaced = false;
    let signature;
    let loadedImage = '';
    let imageUrl;
    let version = 0;

    let closed = false;
    let busy = false;
    let reportedError = 0;

    let timer;
    let nextStatus = 0;
    let nextFrame = 0;
    let polling = false;

    let settingsWrite = Promise.resolve();

    function post(action, data = {}) {
        return request(base + '/' + action, 'POST', data);
    }

    function unload() {
        navigator.sendBeacon(base + '/close', new Blob(['{}'], {type: 'application/json'}));
    }

    function invalidateFrame() {
        version++;
        nextFrame = 0;
        loadedImage = '';
        URL.revokeObjectURL(imageUrl);
        imageUrl = undefined;
        image.hidden = true;
        image.removeAttribute('src');
        imageStatus.hidden = false;
    }

    function displayFrame(url) {
        URL.revokeObjectURL(imageUrl);
        imageUrl = url;
        image.src = imageUrl;
        image.hidden = false;
        imageStatus.hidden = true;
    }

    function currentGroup() {
        const list = reviewingSaved ? savedGroups : snapshot.groups;
        return list.find(function matches(group) {
            return group.number === selected;
        });
    }

    function matchesCamera(item) {
        return item.slot === camera.value;
    }

    function showCamera() {
        const group = currentGroup();
        const entries = group ? group.frames : snapshot.cameras;
        const slot = camera.value;
        const entry = entries.find(matchesCamera);

        title.textContent = group ? captureLabel(group.number) : 'Preview';
        const source = dialog.body.querySelector('[data-role="source"]');
        source.textContent = entry?.path?.split('/').pop() ?? snapshot.source;
        source.title = source.textContent;
        image.alt = group ? captureLabel(group.number) + ' from ' + slot : 'Calibration plate from ' + slot;
        imageStatus.textContent = entry ? 'Waiting for a frame' : 'No camera assigned';
        invalidateFrame();

        if (entry && !group && snapshot.state === 'idle') {
            imageStatus.textContent = 'Click Software Trigger to preview this camera.';
        }
    }

    function setCameraList() {
        const group = currentGroup();
        const entries = group ? group.frames : snapshot.cameras;
        const previous = entries.find(matchesCamera);
        const slots = new Set();
        for (const frame of group?.frames ?? []) {
            slots.add(frame.slot);
        }
        for (const assigned of snapshot.cameras) {
            slots.add(assigned.slot);
        }

        camera.replaceChildren();
        for (const slot of slots) {
            camera.add(new Option(slot, slot));
        }

        if (previous) {
            camera.value = previous.slot;
        }

        camera.disabled = slots.size === 0;
        showCamera();
    }

    function drawGroups() {
        const key = JSON.stringify([snapshot.groups.length, savedGroups.length, selected, reviewingSaved]);
        if (signature === key) {
            return;
        }

        signature = key;
        const list = document.createDocumentFragment();
        appendGroups(list, snapshot.groups, false);
        appendGroups(list, savedGroups, true);
        groups.replaceChildren(list);
    }

    function appendGroups(list, entries, savedSet) {
        list.append(element('strong', '', savedSet ? 'Saved' : 'Unsaved'));
        for (const group of entries) {
            const row = element('button', '', captureLabel(group.number));
            row.type = 'button';
            row.dataset.number = group.number;
            row.dataset.saved = String(savedSet);
            const active = reviewingSaved === savedSet && selected === group.number;
            row.setAttribute('aria-pressed', String(active));

            const details = [group.frames.map(function cameraSlot(frame) {
                return frame.slot;
            }).join(', ')];
            if (group.z !== null) {
                details.push('Z ' + group.z + ' ' + group.units);
            }

            row.append(element('small', '', details.join(' · ')));
            list.append(row);
        }

        if (!entries.length) {
            list.append(element('p', 'oc-empty', 'None'));
        }
    }

    function updateSoftwareTrigger() {
        const assigned = snapshot?.cameras.some(matchesCamera);
        softwareTrigger.disabled = busy || !assigned || snapshot.state !== 'idle';
    }

    function render() {
        const running = snapshot.state !== 'idle';

        for (const radio of timings) {
            radio.checked = radio.value === timing;
        }

        retain.checked = snapshot.retain;
        rate.closest('label').hidden = timing === 'triggered';
        rate.disabled = running;

        updateSoftwareTrigger();
        remove.disabled = running || selected === null || reviewingSaved;
        save.disabled = running || !snapshot.groups.length;
        clear.disabled = save.disabled;
        start.disabled = running || !snapshot.canAcquire;
        stop.disabled = !running;
        fire.hidden = timing !== 'triggered';
        fire.disabled = snapshot.state !== 'triggered' || !snapshot.supportsTrigger;
        fire.title = snapshot.supportsTrigger ? '' : 'The connected firmware does not support *TRG.';

        status.textContent = {idle: 'Ready', timed: 'Acquiring', triggered: 'Armed', fault: 'Stop required'}[snapshot.state];
        if (snapshot.state === 'idle' && !snapshot.canAcquire) {
            status.textContent = 'Assign cameras and a synchronizer to start.';
        }

        if (offline) {
            status.textContent = 'Saved images only';
        }

        drawGroups();
    }

    function settings() {
        if (z.validity.badInput || (z.value !== '' && !Number.isFinite(z.valueAsNumber))) {
            throw new Error('Enter a numeric Z position or leave it blank.');
        }

        return {
            z: z.value === '' ? null : z.valueAsNumber,
            units: units.value
        };
    }

    async function applySettings() {
        const draft = settings();
        const saved = settingsWrite.then(function saveInOrder() {
            return post('settings', draft);
        });

        settingsWrite = saved.catch(function allowNextEdit() {
            // The caller reports this failure. A corrected draft can still be saved.
        });

        return saved;
    }

    async function run(action, focus) {
        if (busy || closed) {
            return;
        }

        busy = true;
        softwareTrigger.disabled = true;
        version++;
        dialog.body.inert = true;
        dialog.footer.inert = true;

        // Keep RAM captures alive while a modal suspends normal polling.
        const heartbeat = setInterval(
            async function keepSessionOpen() {
                if (!snapshot || offline || closed) {
                    return;
                }

                try {
                    await request(base);
                } catch (error) {
                    if (busy && !closed) {
                        status.textContent = error.message;
                    }
                }
            },
            30000
        );

        try {
            await action();
        } catch (error) {
            if (snapshot && !offline) {
                try {
                    const latest = await request(base);
                    if (latest.error === error.message) {
                        reportedError = latest.errorId;
                    }

                    snapshot = latest;
                } catch {
                    // Keep the last confirmed state if the host is unavailable.
                }

                render();
            }

            await showError('Calibration action failed', error, focus);
        } finally {
            clearInterval(heartbeat);
            busy = false;

            if (!closed) {
                updateSoftwareTrigger();
                dialog.body.inert = false;
                dialog.footer.inert = false;
                nextStatus = 0;
                focus?.focus({preventScroll: true});
            }
        }
    }

    async function poll() {
        if (closed || busy || !snapshot || polling) {
            return;
        }

        polling = true;
        const revision = version;

        try {
            const now = performance.now();
            if (!offline && now >= nextStatus) {
                const fresh = await request(base);
                if (revision !== version || closed) {
                    return;
                }

                snapshot = fresh;
                nextStatus = now + (snapshot.state === 'idle' ? 3000 : 300);
                render();

                if (snapshot.errorId > reportedError) {
                    reportedError = snapshot.errorId;
                    throw new Error(snapshot.error);
                }
            }

            const group = currentGroup();
            const slot = camera.value;
            const acquiring = snapshot.state === 'timed' || snapshot.state === 'triggered';
            if (!group && !acquiring) {
                return;
            }

            const key = String(selected) + '/' + slot;
            if (!slot || (group ? loadedImage === key : now < nextFrame)) {
                return;
            }

            const endpoint = reviewingSaved ? saved : base;
            const url = new URL(endpoint + '/frame/' + encodeURIComponent(slot), location.origin);
            if (group) {
                url.searchParams.set('group', group.number);
            }

            if (reviewingSaved) {
                const frame = group.frames.find(function matchesSlot(entry) {
                    return entry.slot === slot;
                });
                url.searchParams.set('path', frame.path);
                url.searchParams.set('setId', group.setId);
            }

            const response = await fetch(url, {cache: 'no-store'});
            if (revision !== version || closed) {
                return;
            }

            if (reviewingSaved && response.status === 409) {
                const files = await request(saved);
                if (revision === version && !closed) {
                    reviewSaved(files.groups, selected);
                }
                return;
            }

            if (!response.ok) {
                const result = await response.json();
                throw new Error(result.error ?? 'Could not load the camera frame.');
            }

            const blob = response.status === 204 ? null : await response.blob();
            if (revision !== version || closed) {
                return;
            }

            nextFrame = now + 250;

            if (blob) {
                displayFrame(URL.createObjectURL(blob));
                loadedImage = key;
            }
        } catch (error) {
            if (revision === version && !closed) {
                await run(async function report() {
                    throw error;
                });

                nextStatus = performance.now() + 2000;
                nextFrame = nextStatus;
            }
        } finally {
            polling = false;
        }
    }

    async function stopAcquisition() {
        snapshot = await post('stop');
        if (snapshot.state !== 'idle') {
            throw new Error('The capture host has not confirmed that acquisition stopped.');
        }

        if (selected === null && loadedImage !== 'preview') {
            showCamera();
        }
    }

    retain.addEventListener('change', function toggleRetention() {
        const enabled = retain.checked;
        run(async function changeRetention() {
            snapshot = await post('retain', {retain: enabled});
            render();
        }, retain);
    });

    for (const radio of timings) {
        radio.addEventListener('change', function switchTiming() {
            run(async function changeTiming() {
                if (snapshot.state !== 'idle') {
                    await stopAcquisition();
                }

                timing = radio.value;
                render();
            }, radio);
        });
    }

    camera.addEventListener(
        'change',
        function selectCamera() {
            const group = currentGroup();
            if (group && !group.frames.some(matchesCamera)) {
                returnToPreview();
                return;
            }

            showCamera();
            render();
        }
    );

    async function persistField(control) {
        const revision = version;
        try {
            const fresh = await applySettings();
            if (!busy && !closed && revision === version) {
                snapshot = fresh;
                nextFrame = 0;
            }
        } catch (error) {
            if (!busy && !closed) {
                await run(async function reportInvalidSetting() {
                    throw error;
                }, control);
            }
        }
    }

    function changePosition() {
        persistField(this);
    }

    z.addEventListener('change', changePosition);
    units.addEventListener('change', changePosition);

    groups.addEventListener('click', function review(event) {
        const row = event.target.closest('button[data-number]');
        if (row) {
            run(async function reviewGroup() {
                if (snapshot.state !== 'idle') {
                    await stopAcquisition();
                }

                reviewingSaved = row.dataset.saved === 'true';
                selected = Number(row.dataset.number);
                setCameraList();
                render();
                groups.querySelector('[aria-pressed="true"]')?.focus();
            }, row);
        }
    });

    function returnToPreview() {
        reviewingSaved = false;
        selected = null;
        setCameraList();
        render();
    }

    function reviewSaved(entries, previous = null) {
        savedGroups = entries;
        signature = null;
        if (!savedGroups.length) {
            returnToPreview();
            return;
        }

        reviewingSaved = true;
        selected = previous;
        if (!currentGroup()) {
            selected = savedGroups[0].number;
        }

        setCameraList();
        render();
    }

    async function requestPreview() {
        const revision = version;
        const slot = camera.value;
        const response = await fetch(
            base + '/preview/' + encodeURIComponent(slot),
            {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: '{}',
                cache: 'no-store'
            }
        );
        if (!response.ok) {
            const result = await response.json();
            throw new Error(result.error ?? 'Could not preview the selected camera.');
        }

        const url = URL.createObjectURL(await response.blob());
        try {
            const frame = new Image();
            frame.src = url;
            await frame.decode();
            if (revision !== version || closed) {
                return;
            }

            returnToPreview();
            displayFrame(url);
            loadedImage = 'preview';
        } finally {
            if (url !== imageUrl) {
                URL.revokeObjectURL(url);
            }
        }
    }

    softwareTrigger.addEventListener(
        'click',
        function previewSelectedCamera() {
            run(requestPreview, softwareTrigger);
        }
    );

    remove.addEventListener('click', function removeGroup() {
        run(async function removeConfirmed() {
            const prompt = 'Remove ' + captureLabel(selected).toLowerCase() + ' from all cameras?';
            if (await confirmAction('Remove', prompt, remove)) {
                snapshot = await post('remove', {number: selected});
                returnToPreview();
            }
        }, remove);
    });

    async function discard() {
        if (await confirmAction('Clear', 'Discard all unsaved groups?', clear)) {
            snapshot = await post('clear');
            if (selected !== null && !reviewingSaved) {
                returnToPreview();
            } else {
                render();
            }
        }
    }

    async function publish() {
        const prompt = 'Save all unsaved groups as TIFFs and archive any previous set?';
        if (await confirmAction('Save', prompt, save)) {
            snapshot = await post('save');
            replaced = true;
            reviewSaved(snapshot.savedGroups);
        }
    }

    const clear = button(
        'Clear…',
        function clearGroups() {
            run(discard, clear);
        }
    );

    const save = button(
        'Save',
        function saveGroups() {
            run(publish, save);
        }
    );

    const start = button('Start', function startCapture() {
        run(async function begin() {
            const frequency = timing === 'timed' ? rate.valueAsNumber : null;
            if (timing === 'timed' && (!Number.isFinite(frequency) || frequency <= 0)) {
                throw new Error('Choose a positive, finite acquisition rate.');
            }

            await applySettings();
            snapshot = await post(
                'start',
                {
                    mode: timing,
                    rate: frequency
                }
            );

            returnToPreview();
        }, start);
    }, 'oc-button oc-primary');

    const stop = button('Stop', function stopCapture() {
        run(async function end() {
            await stopAcquisition();
            render();
        }, stop);
    });

    const fire = button('Trigger', function triggerGroup() {
        run(async function triggerFresh() {
            await applySettings();
            snapshot = await post('trigger');
            render();
        }, fire);
    });

    const exit = button('Exit', function exitWindow() {
        run(async function finish() {
            if (snapshot?.groups.length || (snapshot?.retain && snapshot.state !== 'idle')) {
                if (!await confirmAction('Exit', 'Exit and discard unsaved groups?', exit)) {
                    return;
                }
            }

            const result = await post('close');
            if (result.state !== 'closed') {
                throw new Error('The capture host has not confirmed that the utility closed.');
            }

            closed = true;
            clearInterval(timer);
            window.removeEventListener('pagehide', unload);
            URL.revokeObjectURL(imageUrl);
            await dialog.close();
        }, exit);
    });

    dialog.host.querySelector('.oc-dialog-title').append(exit);
    dialog.footer.append(status, clear, save, start, fire, stop);
    dialog.host.shadowRoot.querySelector('dialog').addEventListener('cancel', function escape(event) {
        event.preventDefault();
        exit.click();
    });

    dialog.body.inert = true;
    dialog.footer.inert = true;
    const dismissed = new Promise(function waitForExit(resolve) {
        dialog.host.addEventListener('modal-closed', resolve, {once: true});
    });
    await dialog.show(exit);
    window.addEventListener('pagehide', unload);

    await run(async function openSession() {
        try {
            snapshot = await request(base, 'POST', {});
        } catch (error) {
            const files = await request(saved);
            if (!files.groups.length) {
                throw error;
            }

            offline = true;
            snapshot = {
                state: 'idle',
                groups: [],
                cameras: []
            };
            dialog.body.querySelector('.cal-settings').inert = true;
            reviewSaved(files.groups);
            await showError('Acquisition unavailable', error, exit);
            return;
        }

        rate.min = snapshot.rateLimits[0] ?? '';
        rate.max = snapshot.rateLimits[1] ?? '';
        reviewSaved(snapshot.savedGroups);
    }, exit);

    if (!snapshot) {
        clear.hidden = true;
        save.hidden = true;
        start.hidden = true;
        stop.hidden = true;
        fire.hidden = true;
        dialog.body.inert = true;
        status.textContent = 'Unable to open the calibration session.';
    }

    timer = setInterval(poll, 40);
    await poll();
    await dismissed;
    return replaced;
}
