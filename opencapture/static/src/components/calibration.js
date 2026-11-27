import {request} from '../api.js';
import {button, element} from './controls.js';
import {createDialog, showError} from './dialog.js';

function captureLabel(number) {
    return 'Capture ' + String(number).padStart(5, '0');
}

async function confirmRemoval(number, trigger) {
    const dialog = await createDialog('Remove capture', 'message', trigger);
    const prompt = 'Remove capture ' + String(number).padStart(5, '0') + ' from all cameras?';
    const cancel = button('Cancel', dialog.close);
    let confirmed = false;
    const remove = button('Remove', function confirm() {
        confirmed = true;
        dialog.close();
    }, 'oc-button oc-danger');
    dialog.body.append(element('p', 'oc-message', prompt));
    dialog.footer.append(cancel, remove);
    await dialog.showUntilClosed(cancel);
    return confirmed;
}

export async function showCalibration(projectId, trigger, preferredCamera) {
    const dialog = await createDialog('Capture Calibration Images', 'calibration', trigger);
    dialog.host.configure({dismissible: false});
    dialog.body.append(document.querySelector('#calibration-window').content.cloneNode(true));
    const base = '/api/projects/' + encodeURIComponent(projectId) + '/calibration/' + crypto.randomUUID();
    const viewButtons = dialog.body.querySelectorAll('[data-view]');
    const timings = dialog.body.querySelectorAll('[name="cal-timing"]');
    const timingBox = dialog.body.querySelector('.cal-kinds');
    const rate = dialog.body.querySelector('#cal-rate');
    const exposure = dialog.body.querySelector('#cal-exposure');
    const z = dialog.body.querySelector('#cal-z');
    const units = dialog.body.querySelector('#cal-units');
    const camera = dialog.body.querySelector('#cal-camera');
    const image = dialog.body.querySelector('[data-role="image"]');
    const imageStatus = dialog.body.querySelector('[data-role="image-status"]');
    const title = dialog.body.querySelector('[data-role="frame-title"]');
    const groups = dialog.body.querySelector('.cal-groups');
    const back = dialog.body.querySelector('[data-action="live"]');
    const remove = dialog.body.querySelector('[data-action="remove"]');
    const status = element('span', 'cal-status', 'Opening…');
    status.setAttribute('role', 'status');

    let snapshot;
    let view = 'preview';
    let timing = 'timed';
    let liveSlot;
    let selected = null;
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
    const rates = {preview: '1', acquisition: '1'};
    const exposures = {};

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
        image.hidden = true;
        imageStatus.hidden = false;
    }

    function currentGroup() {
        return snapshot.groups.find(function matches(group) {
            return group.number === selected;
        });
    }

    function showCamera() {
        const group = currentGroup();
        const entries = group ? group.frames : snapshot.cameras;
        const slot = camera.value;
        const entry = entries.find(function matches(item) {
            return item.slot === slot;
        });
        const bounds = entry && snapshot.limits[entry.deviceId];
        if (bounds) {
            [exposure.min, exposure.max] = bounds;
        }
        exposure.value = group ? entry?.exposureUs ?? '' : exposures[entry?.deviceId] ?? '';
        title.textContent = group ? captureLabel(group.number) : 'Live Preview';
        image.alt = group ? captureLabel(group.number) + ' from ' + slot : 'Calibration plate from ' + slot;
        imageStatus.textContent = entry ? 'Waiting for a frame' : 'No camera assigned';
        invalidateFrame();
    }

    function setCameraList() {
        const group = currentGroup();
        const entries = group ? group.frames : snapshot.cameras;
        const previous = group ? camera.value : liveSlot;
        const options = entries.map(function makeOption(item) {
            return new Option(item.slot, item.slot);
        });
        camera.replaceChildren(...options);
        if (entries.some(function hasPrevious(item) {
            return item.slot === previous;
        })) {
            camera.value = previous;
        }
        camera.disabled = entries.length < 1;
        showCamera();
    }

    function drawGroups() {
        const key = snapshot.groups.map(function groupNumber(group) {
            return group.number;
        }).join(',') + '/' + selected;
        if (signature === key) {
            return;
        }
        signature = key;
        const list = document.createDocumentFragment();
        for (const group of snapshot.groups) {
            const row = element('button', '', captureLabel(group.number));
            row.type = 'button';
            row.dataset.number = group.number;
            row.setAttribute('aria-pressed', String(selected === group.number));
            const details = [group.frames.map(function cameraSlot(frame) {
                return frame.slot;
            }).join(', ')];
            if (group.z !== null) {
                details.push('Z ' + group.z + ' ' + group.units);
            }
            row.append(element('small', '', details.join(' · ')));
            list.append(row);
        }
        if (!snapshot.groups.length) {
            list.append(element('p', 'oc-empty', 'No saved groups'));
        }
        groups.replaceChildren(list);
    }

    function render() {
        const acquiring = view === 'acquisition';
        const running = snapshot.state !== 'idle';
        for (const control of viewButtons) {
            control.setAttribute('aria-pressed', String(control.dataset.view === view));
        }
        for (const radio of timings) {
            radio.checked = radio.value === timing;
        }
        timingBox.hidden = !acquiring;
        rate.closest('label').hidden = acquiring && timing === 'triggered';
        rate.disabled = acquiring && running;
        exposure.disabled = running || selected !== null || !camera.value;
        back.disabled = selected === null;
        remove.disabled = selected === null;
        start.hidden = !acquiring;
        start.disabled = running || !snapshot.canAcquire;
        stop.hidden = !acquiring;
        stop.disabled = !running;
        fire.hidden = !acquiring || timing !== 'triggered';
        fire.disabled = snapshot.state !== 'triggered' || !snapshot.supportsTrigger;
        fire.title = snapshot.supportsTrigger ? '' : 'The connected firmware does not support *TRG.';
        status.textContent = {idle: 'Ready', timed: 'Acquiring', triggered: 'Armed', fault: 'Stop required'}[snapshot.state];
        if (acquiring && !snapshot.canAcquire) {
            status.textContent = 'Assign cameras and a synchronizer to start.';
        }
        drawGroups();
    }

    function settings() {
        if (z.validity.badInput || (z.value !== '' && !Number.isFinite(z.valueAsNumber))) {
            throw new Error('Enter a numeric Z position or leave it blank.');
        }
        return {exposures, z: z.value === '' ? null : z.valueAsNumber, units: units.value};
    }

    async function applySettings() {
        const draft = structuredClone(settings());
        const saved = settingsWrite.then(function saveInOrder() {
            return post('settings', draft);
        });
        settingsWrite = saved.catch(function allowNextEdit() {
            // The caller reports this failure. A corrected draft can still be saved.
        });
        const fresh = await saved;
        for (const [device, requested] of Object.entries(draft.exposures)) {
            if (exposures[device] === requested) {
                exposures[device] = fresh.exposures[device];
            }
        }
        return fresh;
    }

    async function run(action, focus) {
        if (busy || closed) {
            return;
        }
        busy = true;
        version++;
        dialog.body.inert = true;
        dialog.footer.inert = true;
        try {
            await action();
        } catch (error) {
            if (snapshot) {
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
            busy = false;
            if (!closed) {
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
            if (now >= nextStatus) {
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
            const key = String(selected) + '/' + slot;
            if (!slot || (group ? loadedImage === key : now < nextFrame)) {
                return;
            }
            const url = base + '/frame/' + encodeURIComponent(slot) + (group ? '?group=' + group.number : '');
            const response = await fetch(url, {cache: 'no-store'});
            if (!response.ok) {
                const result = await response.json();
                throw new Error(result.error ?? 'Could not load the camera frame.');
            }
            const blob = response.status === 204 ? null : await response.blob();
            if (revision !== version || closed) {
                return;
            }
            nextFrame = now + 1000 / (view === 'preview' ? Number(rates.preview) || 1 : 4);
            if (blob) {
                URL.revokeObjectURL(imageUrl);
                imageUrl = URL.createObjectURL(blob);
                image.src = imageUrl;
                image.hidden = false;
                imageStatus.hidden = true;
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
    }

    for (const control of viewButtons) {
        control.addEventListener('click', function switchView() {
            if (control.dataset.view !== view) {
                run(async function changeMode() {
                    if (view === 'acquisition') {
                        await stopAcquisition();
                    }
                    view = control.dataset.view;
                    rate.value = rates[view];
                    selected = null;
                    setCameraList();
                    render();
                }, control);
            }
        });
    }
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

    rate.addEventListener('change', function changeRate() {
        if (!rate.checkValidity()) {
            run(async function invalidRate() {
                throw new Error('Choose a rate within the displayed range.');
            }, rate);
            return;
        }
        rates[view] = rate.value;
        nextFrame = 0;
    });
    camera.addEventListener('change', function selectCamera() {
        if (selected === null) {
            liveSlot = camera.value;
        }
        showCamera();
        render();
    });
    exposure.addEventListener('change', function changeExposure() {
        const item = snapshot.cameras.find(function forSlot(entry) {
            return entry.slot === camera.value;
        });
        exposures[item.deviceId] = exposure.valueAsNumber;
        persistField(exposure);
    });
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
                selected = Number(row.dataset.number);
                setCameraList();
                render();
                groups.querySelector('[aria-pressed="true"]')?.focus();
            }, row);
        }
    });
    back.addEventListener('click', function returnLive() {
        selected = null;
        setCameraList();
        render();
    });
    remove.addEventListener('click', function removeGroup() {
        run(async function removeConfirmed() {
            if (await confirmRemoval(selected, remove)) {
                snapshot = await post('remove', {number: selected});
                selected = null;
                setCameraList();
                render();
            }
        }, remove);
    });

    const start = button('Start', function startCapture() {
        run(async function begin() {
            if (timing === 'timed' && !rate.checkValidity()) {
                throw new Error('Choose a valid acquisition rate.');
            }
            await applySettings();
            snapshot = await post('start', {mode: timing, rate: Number(rates.acquisition)});
            selected = null;
            setCameraList();
            render();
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
    dialog.footer.append(status, start, fire, stop);
    dialog.host.shadowRoot.querySelector('dialog').addEventListener('cancel', function escape(event) {
        event.preventDefault();
        exit.click();
    });

    await dialog.show(exit);
    window.addEventListener('pagehide', unload);
    await run(async function openSession() {
        snapshot = await request(base, 'POST', {});
        Object.assign(exposures, snapshot.exposures);
        const preferred = snapshot.cameras.find(function sameCamera(item) {
            return item.deviceId === preferredCamera;
        });
        liveSlot = preferred?.slot ?? snapshot.cameras[0]?.slot;
        [rate.min, rate.max] = snapshot.rateLimits;
        dialog.body.querySelector('[data-role="source"]').textContent = snapshot.source;
        setCameraList();
        render();
    }, exit);
    if (!snapshot) {
        start.hidden = true;
        stop.hidden = true;
        fire.hidden = true;
        dialog.body.inert = true;
        status.textContent = 'Unable to open the calibration session.';
    }
    timer = setInterval(poll, 40);
    await poll();
}
