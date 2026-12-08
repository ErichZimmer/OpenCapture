import {loadAdapterLibrary} from './adapters.js';
import {button, element, field, input, region, select} from './controls.js';
import {addSaveActions, createDialog, holdDialog, showError} from './dialog.js';

function profileName(label, value) {
    const control = input(value);
    control.required = true;
    control.maxLength = 120;
    control.dataset.key = 'name';
    return field(label, control);
}

function numericControl(value, key, placeholder = '—') {
    const control = input(value ?? '', 'number');
    control.dataset.key = key;
    control.min = key === 'outputChannels' ? '1' : '0';
    control.step = key.endsWith('Channels') ? '1' : 'any';
    if (key.endsWith('Channels')) {
        control.max = '256';
        control.required = true;
    }

    if (key.endsWith('ExposureUs')) {
        control.min = '1';
        control.step = '1';
        if (key === 'defaultExposureUs') {
            control.required = true;
            control.value = value ?? 300;
        }
    }

    if (key.endsWith('GainDb')) {
        control.removeAttribute('min');
        control.required = true;
        control.value = value ?? 0;
    }

    control.placeholder = placeholder;
    return control;
}

function adapterField(adapters, selectedId) {
    const control = select(adapters, selectedId, 'Adapters');
    control.dataset.key = 'adapter';
    control.required = true;

    if (!control.value) {
        const message = adapters.length ? 'Choose an adapter…' : 'No adapters installed';
        const prompt = new Option(message, '', true, true);
        prompt.disabled = true;
        control.prepend(prompt);
    }

    const group = field('Adapters', control);
    group.classList.add('oc-profile-adapter');
    return group;
}

function numericFields(fields, profile, className) {
    const group = element('div', className);
    for (const [key, label, placeholder] of fields) {
        const control = numericControl(profile[key], key, placeholder);
        group.append(field(label, control));
    }

    return group;
}

function section(title, fields, profile, className = 'oc-two-columns') {
    const block = region(title);
    block.append(numericFields(fields, profile, className));
    return block;
}

function capability(label, key, enabled) {
    const control = input(label, 'checkbox');
    control.dataset.key = key;
    control.checked = enabled;
    control.disabled = label === 'Mono8';

    const choice = element('label', 'oc-camera-choice');
    choice.append(control, label);
    return choice;
}

function shutterTiming(profile, depth) {
    const group = region('PIV shutter');
    const choices = element('div', 'oc-two-columns');
    const piv = capability('PIV Shutter', 'pivShutter', profile.pivShutter);
    const fixed = capability('Fixed Exposures', 'fixedExposures', profile.fixedExposures);
    choices.append(piv, fixed);
    group.append(choices);

    const adjustment = section(
        'Adjustable Exposure 1',
        [
            ['minExposureUs', 'Min Exposure 1 (µs)'],
            ['maxExposureUs', 'Max Exposure 1 (µs)'],
            ['defaultExposureUs', 'Default Exposure 1 (µs)']
        ],
        profile.pivExposure ?? {},
        'oc-three-columns'
    );
    for (const control of adjustment.querySelectorAll('input')) {
        control.dataset.pivExposure = '';
        control.required = true;
    }

    const scroller = element('div', 'oc-profile-table-scroll');
    const table = element('table', 'oc-oscillators');
    table.setAttribute('aria-label', 'Shutter timing by bit depth');
    const header = table.createTHead().insertRow();
    const parameter = element('th', '', 'Parameter');
    parameter.scope = 'col';
    header.append(parameter);

    const formats = depth.querySelectorAll('input');
    for (const format of formats) {
        const heading = element('th', '', format.value);
        heading.scope = 'col';
        header.append(heading);
    }

    const rows = table.createTBody();
    const fields = [
        ['minInterframeUs', 'Min interframe time (µs)'],
        ['maxFrameRateHz', 'Max FPS · Single shutter'],
        ['maxPivRateHz', 'Max FPS · Double shutter'],
        ['exposure1Us', 'Exposure 1 · Double shutter (μs)']
    ];
    for (const [key, label] of fields) {
        const row = rows.insertRow();
        const heading = element('th', '', label);
        heading.scope = 'row';
        row.append(heading);

        for (const format of formats) {
            const timing = profile.timingByDepth ? profile.timingByDepth[format.value] : profile;
            const control = numericControl(format.checked ? timing?.[key] : null, key, '');
            control.dataset.depth = format.value;
            control.required = true;
            control.setAttribute('aria-label', format.value + ', ' + label);
            row.insertCell().append(control);
        }
    }

    function updateTiming() {
        const native = piv.querySelector('input').checked;
        const fixedControl = fixed.querySelector('input');
        fixedControl.disabled = !native;
        const adjustable = native && !fixedControl.checked;
        adjustment.hidden = !adjustable;
        for (const control of adjustment.querySelectorAll('input')) {
            control.disabled = !adjustable;
        }

        for (const [index, format] of formats.entries()) {
            for (const row of rows.rows) {
                const control = row.cells[index + 1].firstChild;
                const key = control.dataset.key;
                const nativeRate = key === 'maxPivRateHz' && !native;
                const fixedLength = key === 'exposure1Us' && !(native && fixedControl.checked);
                control.disabled = !format.checked || nativeRate || fixedLength;
            }
        }
    }

    depth.addEventListener('change', updateTiming);
    piv.addEventListener('change', updateTiming);
    fixed.addEventListener('change', updateTiming);
    updateTiming();

    scroller.append(table);
    group.append(adjustment);

    const byDepth = region('Timing by bit depth');
    byDepth.append(scroller);
    return [group, byDepth];
}

function cameraDetails(profile, adapters) {
    const depth = region('Supported bit depths');
    const formats = profile.bitDepths ?? [profile.bitDepth];
    for (const format of ['Mono8', 'Mono10', 'Mono12']) {
        const enabled = format === 'Mono8' || formats.includes(format);
        depth.append(capability(format, 'bitDepths', enabled));
    }

    const binning = region('2×2 Binning');
    const sensor = capability('Sensor Binning', 'sensorBinning', profile.sensorBinning);
    binning.append(sensor);

    const triggerInput = document.createElement('select');
    triggerInput.dataset.key = 'triggerInput';
    for (let line = 0; line <= 7; line++) {
        triggerInput.add(new Option(String(line), String(line)));
    }

    triggerInput.value = String(profile.triggerInput ?? '');
    const width = numericControl(profile.triggerTtlWidthUs, 'triggerTtlWidthUs', '1');
    const trigger = region('Trigger');
    trigger.append(
        field('Trigger input', triggerInput),
        field('Trigger TTL width (µs)', width),
        field(
            'Trigger-to-exposure delay (µs)',
            numericControl(profile.triggerDelayUs, 'triggerDelayUs')
        )
    );

    const hardware = element('div', 'oc-camera-profile-column');
    hardware.append(
        depth,
        binning,
        section(
            'Gain',
            [
                ['minGainDb', 'Min gain (dB)'],
                ['maxGainDb', 'Max gain (dB)']
            ],
            profile,
            'oc-camera-field-rows'
        ),
        trigger
    );

    const shutter = element('div', 'oc-camera-profile-column oc-shutter-column');
    shutter.append(
        section(
            'Single shutter',
            [
                ['minExposureUs', 'Min exposure (µs)'],
                ['maxExposureUs', 'Max exposure (µs)'],
                ['defaultExposureUs', 'Default exposure (µs)']
            ],
            profile,
            'oc-three-columns'
        ),
        ...shutterTiming(profile, depth)
    );

    const columns = element('div', 'oc-camera-profile-columns');
    columns.append(hardware, shutter);
    return [adapterField(adapters, profile.adapter), columns];
}

function oscillatorTable(oscillators) {
    const scroller = element('div', 'oc-profile-table-scroll');
    const table = element('table', 'oc-oscillators');
    table.setAttribute('aria-label', 'Oscillator timing');

    const header = table.createTHead().insertRow();
    header.insertCell();

    for (const [index] of oscillators.entries()) {
        const heading = element('th', '', `Oscillator ${index + 1}`);
        heading.scope = 'col';
        header.append(heading);
    }

    const rows = table.createTBody();
    const fields = [
        ['flashlampWidthUs', 'Flashlamp TTL pulse width (µs)'],
        ['qSwitchWidthUs', 'Q-switch TTL pulse width (µs)'],
        ['qSwitchToLightDelayUs', 'Q-switch to light delay (µs)'],
        ['fullPowerDelayUs', 'Lamp-to-Q-switch delay at full output (µs)'],
        ['lowPowerDelayUs', 'Lamp-to-Q-switch delay at low output (µs)']
    ];

    for (const [key, label] of fields) {
        const row = rows.insertRow();
        const heading = element('th', '', label);
        heading.scope = 'row';
        row.append(heading);

        for (const [index, oscillator] of oscillators.entries()) {
            const control = numericControl(oscillator[key], key);
            control.dataset.oscillator = String(index);
            control.setAttribute('aria-label', `Oscillator ${index + 1}, ${label}`);
            row.insertCell().append(control);
        }
    }

    scroller.append(table);
    return scroller;
}

function laserType(kind, selectKind) {
    const group = element('div', 'oc-profile-laser-type');
    group.setAttribute('role', 'radiogroup');
    group.setAttribute('aria-label', 'Laser type');

    for (const [value, label] of [['flashlamp', 'Flashlamp'], ['diode', 'Diode']]) {
        const radio = input(value, 'radio');
        radio.name = 'profile-laser-type';
        radio.checked = kind === value;
        radio.addEventListener(
            'change',
            function changeLaserType() {
                selectKind(value);
            }
        );

        const choice = element('label');
        choice.append(radio, element('span', '', label));
        group.append(choice);
    }

    return group;
}

function laserFields(profile, kind) {
    const isFlashlamp = kind === 'flashlamp';
    const sections = [
        section(
            'Pulse separation',
            [
                ['minSeparationUs', 'Minimum separation (µs)'],
                ['maxSeparationUs', 'Maximum separation (µs)', isFlashlamp ? 'Automatic' : '—']
            ],
            profile
        )
    ];

    if (isFlashlamp) {
        const oscillators = profile.oscillators ?? [{}, {}];
        sections.push(oscillatorTable(oscillators));
    } else {
        sections.push(
            section(
                'Pulse duration',
                [
                    ['minDurationUs', 'Minimum duration (µs)'],
                    ['maxDurationUs', 'Maximum duration (µs)']
                ],
                profile
            )
        );
    }

    const upperFrequency = isFlashlamp
        ? ['fundamentalFrequencyHz', 'Fundamental frequency (Hz)']
        : ['maxFrequencyHz', 'Maximum frequency (Hz)'];
    sections.push(
        section(
            'Repetition frequency',
            [
                ['minFrequencyHz', 'Minimum frequency (Hz)'],
                upperFrequency
            ],
            profile
        )
    );

    return sections;
}

function laserDetails(profile = {}) {
    const fields = element('div', 'oc-laser-fields');

    const drafts = new Map([[profile.kind, profile]]);
    const originals = new Map();
    const changedKinds = new Set();

    function showKind(kind) {
        const previous = fields.dataset.kind;
        if (previous) {
            const values = readFields(fields);
            drafts.set(previous, values);

            if (JSON.stringify(values) === originals.get(previous)) {
                changedKinds.delete(previous);
            } else {
                changedKinds.add(previous);
            }
        }

        fields.dataset.kind = kind;
        fields.replaceChildren(...laserFields(drafts.get(kind) ?? {}, kind));

        if (!originals.has(kind)) {
            originals.set(kind, JSON.stringify(readFields(fields)));
        }

        fields.dataset.otherEdits = String(Array.from(changedKinds).some(function inactive(value) {
            return value !== kind;
        }));
    }

    if (profile.kind) {
        showKind(profile.kind);
    }

    return [laserType(profile.kind, showKind), fields];
}

function triggerRateLimits(profile) {
    const block = region('Trigger rate limits');
    const scroller = element('div', 'oc-profile-table-scroll');
    const table = element('table', 'oc-oscillators oc-trigger-rates');
    const header = table.createTHead().insertRow();
    header.insertCell();

    const bounds = [['min', 'Minimum (Hz)'], ['max', 'Maximum (Hz)']];
    for (const [, label] of bounds) {
        const heading = element('th', '', label);
        heading.scope = 'col';
        header.append(heading);
    }

    const rows = table.createTBody();
    for (const source of ['Internal', 'External']) {
        const row = rows.insertRow();
        const heading = element('th', '', `${source} Trigger`);
        heading.scope = 'row';
        row.append(heading);

        for (const [bound, label] of bounds) {
            const key = `${bound}${source}RateHz`;
            const control = numericControl(profile[key], key);
            control.setAttribute('aria-label', `${source} Trigger, ${label}`);
            row.insertCell().append(control);
        }
    }

    scroller.append(table);
    block.append(scroller);
    return block;
}

function syncDetails(profile, adapters) {
    const inputs = element('div', 'oc-two-columns');
    const trigger = profile.externalTrigger ?? Boolean(profile.triggerChannels);
    const gate = profile.externalGate ?? Boolean(profile.gateChannels);
    inputs.append(
        capability('External trigger', 'externalTrigger', trigger),
        capability('External gate', 'externalGate', gate)
    );

    if (profile.triggerChannels || profile.gateChannels) {
        const message = 'Saving this profile replaces its legacy counts with one channel per checked input.';
        inputs.append(element('p', 'oc-context-note', message));
    }

    return [
        adapterField(adapters, profile.adapter),
        field('Output channels', numericControl(profile.outputChannels, 'outputChannels')),
        inputs,
        triggerRateLimits(profile)
    ];
}

function readFields(form) {
    const result = {};

    for (const control of form.querySelectorAll('[data-key]')) {
        if (control.disabled && control.dataset.key !== 'bitDepths') {
            continue;
        }

        let target = result;
        if (control.dataset.depth) {
            result.timingByDepth ??= {};
            target = result.timingByDepth[control.dataset.depth] ??= {};
        } else if (control.dataset.pivExposure !== undefined) {
            target = result.pivExposure ??= {};
        } else if (control.dataset.oscillator !== undefined) {
            result.oscillators ??= [{}, {}];
            target = result.oscillators[Number(control.dataset.oscillator)];
        }

        const key = control.dataset.key;
        if (key === 'triggerInput' || key === 'triggerTtlWidthUs') {
            if (control.value !== '') {
                target[key] = Number(control.value);
            }
        } else if (key === 'bitDepths') {
            target.bitDepths ??= [];
            if (control.checked) {
                target.bitDepths.push(control.value);
            }
        } else if (control.type === 'checkbox') {
            target[key] = control.checked;
        } else if (control.type === 'number') {
            target[key] = control.value === '' ? null : control.valueAsNumber;
        } else {
            target[key] = control.value.trim();
        }
    }

    return result;
}

export async function showProfiles(kind, library, project, commit, trigger) {
    const configs = {
        'camera-profiles': ['Camera Profiles', 'cameraProfiles', cameraDetails, {adapter: 'genicam'}],
        'sync-profiles': ['Synchronizer Profiles', 'profiles', syncDetails, {
            adapter: 'opensync',
            outputChannels: 8,
            externalTrigger: true,
            externalGate: true
        }],
        'laser-profiles': ['Laser Profiles', 'laserProfiles', laserDetails, {}]
    };
    const [title, category, details, defaults] = configs[kind];
    const records = library[category];
    let adapters = [];

    if (category !== 'laserProfiles') {
        const catalog = await loadAdapterLibrary();
        adapters = catalog.adapters;
    }

    const dialog = await createDialog(title, 'profiles', trigger);
    dialog.host.dataset.profileDialog = kind;

    const split = element('div', 'oc-profile-split');
    const side = element('aside', 'oc-profiles-side');
    const items = element('div', 'oc-profile-list');
    items.setAttribute('role', 'group');
    items.setAttribute('aria-label', 'Available profiles');

    const form = element('section', 'oc-profile-form');
    form.dataset.kind = kind;

    let selected;
    let identifier;
    let baseline;

    function draft() {
        const value = readFields(form);
        if (category === 'laserProfiles') {
            value.kind = form.querySelector('[name="profile-laser-type"]:checked')?.value;
        }

        return value;
    }

    function markEdited() {
        const invalidTiming = form.querySelector(
            '.oc-trigger-rates input:invalid, [data-key="triggerTtlWidthUs"]:invalid'
        );
        const legacyInputs = selected?.triggerChannels || selected?.gateChannels;
        const unchanged = JSON.stringify(draft()) === baseline;
        save.disabled = unchanged && !legacyInputs && !invalidTiming;
    }

    function display(record) {
        selected = record;
        identifier = record?.id ?? 'profile-' + crypto.randomUUID();

        for (const item of items.children) {
            item.setAttribute('aria-pressed', String(item.dataset.profile === record?.id));
        }

        form.replaceChildren(
            profileName('Profile name', record?.name ?? ''),
            ...details(record ?? defaults, adapters)
        );

        baseline = JSON.stringify(draft());
        remove.disabled = !record;
        markEdited();
    }

    async function selectDraft(record, origin) {
        if (dialog.body.inert || (record && selected?.id === record.id)) {
            return;
        }

        const values = draft();
        const hasValues = selected || category !== 'laserProfiles' || values.name
            || Array.from(form.querySelectorAll('input[type="number"]')).some(function entered(control) {
                return control.value !== '';
            });
        const inactiveEdits = form.querySelector('.oc-laser-fields')?.dataset.otherEdits === 'true';

        if (inactiveEdits || (hasValues && JSON.stringify(values) !== baseline)) {
            const release = holdDialog(dialog);
            let discard = false;
            try {
                const prompt = await createDialog('Discard changes?', 'message');
                prompt.body.append(element('p', 'oc-message', 'Discard the unsaved changes to this profile?'));

                const keep = button('Keep editing', prompt.close);
                prompt.footer.append(keep, button('Discard', function confirmDiscard() {
                    discard = true;
                    prompt.close();
                }, 'oc-button oc-danger'));
                await prompt.showUntilClosed(keep);
            } catch (error) {
                await showError('Profile selection failed', error);
            } finally {
                release();
            }

            if (!discard) {
                origin.focus({preventScroll: true});
                return;
            }
        }

        display(record);
        form.querySelector('input').focus();
    }

    async function deleteProfile() {
        if (!selected || dialog.body.inert) {
            return;
        }

        const release = holdDialog(dialog);
        try {
            const prompt = await createDialog('Delete Profile', 'message');
            prompt.body.append(element('p', 'oc-message',
                'Delete ' + selected.name + ' from the shared profile library? Projects using it retain a saved copy.'));

            let confirmed = false;
            const cancel = button('Cancel', prompt.close);
            const accept = button('Delete', function acceptDeletion() {
                confirmed = true;
                prompt.close();
            }, 'oc-button oc-danger');
            prompt.footer.append(cancel, accept);
            await prompt.showUntilClosed(cancel);

            if (confirmed) {
                await commit(category, identifier, null, library.revision);
                await dialog.close();
            }
        } catch (error) {
            await showError('Profile could not be deleted', error);
        } finally {
            if (dialog.host.opened) {
                release();
                remove.focus();
            }
        }
    }

    const create = button('New Profile', function newProfile(event) {
        return selectDraft(undefined, event.currentTarget);
    }, 'oc-button oc-profile-new');

    if (category === 'cameraProfiles') {
        create.classList.add('oc-primary');
    }

    for (const record of records) {
        const item = button(record.name, function chooseProfile(event) {
            return selectDraft(record, event.currentTarget);
        }, 'oc-profile-item');
        item.dataset.profile = record.id;
        items.append(item);
    }

    side.append(create, items);
    split.append(side, form);
    dialog.body.append(split);

    const remove = button('Delete Profile...', deleteProfile, 'oc-button oc-profile-delete');
    dialog.footer.append(remove);
    addSaveActions(dialog, 'Save Changes', async function saveProfile() {
        for (const control of form.querySelectorAll('input, select')) {
            if (!control.reportValidity()) {
                throw new Error(control.validationMessage);
            }
        }

        await commit(category, identifier, draft(), library.revision);
    }, 'Profile could not be saved');

    const save = dialog.footer.querySelector('.oc-primary');
    form.addEventListener('input', markEdited);
    form.addEventListener('change', markEdited);

    let initial;
    if (category !== 'laserProfiles') {
        const active = category === 'profiles' ? project?.synchronizer.profileId : project?.cameras[0]?.profileId;
        initial = records.find(function matches(record) {
            return record.id === active;
        }) ?? records[0];
    }

    display(initial);
    await dialog.show(items.querySelector('[aria-pressed="true"]') ?? create);
}
