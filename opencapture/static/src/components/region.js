import {button, element, field, input, region} from './controls.js';
import {addSaveActions, createDialog} from './dialog.js';

const bounds = [
    ['xStart', 'X start'],
    ['yStart', 'Y start'],
    ['xEnd', 'X end'],
    ['yEnd', 'Y end']
];

function parameter(title, control, resetValue) {
    const section = region(title);
    section.classList.add('oc-camera-parameter');
    control.setAttribute('aria-label', title);

    function reset() {
        if (control.type === 'checkbox') {
            control.checked = resetValue;
        } else {
            control.value = resetValue;
        }

        if (!control.disabled) {
            control.focus();
        }
    }

    if (control.type === 'checkbox') {
        const label = element('label', 'oc-camera-choice');
        label.append(control, '2×2');
        section.append(label);
    } else {
        section.append(control);
    }

    section.append(button('Reset', reset));
    return section;
}

export async function showRegion(workspace, slot, save, trigger) {
    const camera = workspace.project.cameras.find(
        function matchesSlot(row) {
            return row.slot === slot;
        }
    );
    if (!camera) {
        throw new Error('This camera is no longer assigned.');
    }

    const profile = workspace.opensync.cameraProfiles.find(
        function matchesProfile(row) {
            return row.id === camera.profileId;
        }
    );
    let limits = profile;
    const mode = workspace.project.acquisition?.mode ?? 'double_exposure_ab';
    if (mode === 'double_exposure_ab' && profile.pivShutter) {
        limits = profile.pivExposure ?? {};
    }

    const defaultExposure = limits.defaultExposureUs ?? profile.defaultExposureUs ?? 300;
    const record = workspace.cameraFiles[slot];
    const {roi, exposureUs} = record;
    const dialog = await createDialog(`Camera Parameters · ${slot}`, 'roi', trigger);
    const exposure = input(exposureUs, 'number');
    exposure.min = Math.max(1, Math.ceil(limits.minExposureUs ?? 1));
    if (limits.maxExposureUs !== null && limits.maxExposureUs !== undefined) {
        exposure.max = Math.floor(limits.maxExposureUs);
    }
    exposure.step = '1';
    exposure.required = true;

    const depth = element('select');
    const formats = profile.bitDepths ?? ['Mono8', profile.bitDepth ?? 'Mono8'];
    for (const format of new Set(formats)) {
        depth.add(new Option(format, format));
    }

    if (!formats.includes(record.bitDepth)) {
        const unavailable = new Option(`${record.bitDepth} (unsupported)`, record.bitDepth);
        unavailable.disabled = true;
        depth.add(unavailable);
    }
    depth.value = record.bitDepth;

    const gain = input(record.gainDb, 'number');
    gain.min = profile.minGainDb ?? 0;
    gain.max = profile.maxGainDb ?? 0;
    gain.step = 'any';
    gain.required = true;

    const sensor = input('', 'checkbox');
    sensor.checked = record.sensorBinning;
    sensor.disabled = !profile.sensorBinning;

    const grid = element('div', 'oc-two-columns');
    const controls = {};
    for (const [key, label] of bounds) {
        const control = input(roi?.[key], 'number');
        control.min = '0';
        control.step = '1';
        controls[key] = control;
        grid.append(field(label, control));
    }

    const section = region('Region of interest');
    const header = element('div', 'oc-roi-header');
    header.append(section.querySelector('h3'), button('Reset', clearRegion));

    const hint = 'Coordinates start at zero in the top-left corner. Leave all four blank for the full frame.';
    section.append(header, grid, element('p', 'oc-message', hint));
    dialog.body.append(
        element('p', 'oc-message', camera.deviceId),
        parameter('Exposure (µs)', exposure, defaultExposure),
        parameter('Bit Depth', depth, 'Mono8'),
        parameter('Gain (dB)', gain, 0),
        parameter('Sensor Binning', sensor, false),
        section
    );

    function clearRegion() {
        for (const control of Object.values(controls)) {
            control.value = '';
        }
        controls.xStart.focus();
    }

    async function saveParameters() {
        if (!exposure.validity.valid) {
            const range = exposure.max
                ? `from ${exposure.min} to ${exposure.max}`
                : `of at least ${exposure.min}`;
            throw new Error(`${slot} · Exposure (µs) must be a whole number ${range}.`);
        }

        if (!gain.validity.valid) {
            throw new Error(`${slot} · Gain (dB) must be from ${gain.min} to ${gain.max}.`);
        }

        const values = {};
        for (const [key, label] of bounds) {
            const value = controls[key].value.trim();
            if (!value && !controls[key].validity.badInput) {
                continue;
            }

            if (!/^\d+$/.test(value) || !Number.isSafeInteger(Number(value))) {
                throw new Error(`${slot} · ${label} must be a nonnegative integer.`);
            }
            values[key] = Number(value);
        }

        const draft = {
            slot,
            deviceId: camera.deviceId,
            exposureUs: exposure.valueAsNumber,
            bitDepth: depth.value,
            gainDb: gain.valueAsNumber,
            sensorBinning: sensor.checked,
            bounds: Object.keys(values).length ? values : null
        };
        await save('roi', draft);
    }

    addSaveActions(dialog, 'Save', saveParameters, 'Camera Parameters could not be saved');
    await dialog.showUntilClosed(exposure);
}
