import {button, element, field, input, region} from './controls.js';
import {createDialog} from './dialog.js';

function profileName(label, value) {
    const control = input(value);
    control.readOnly = true;
    return field(label, control);
}

function numericControl(value, placeholder = '—') {
    const control = input(value ?? '', 'number');
    control.readOnly = true;
    control.placeholder = placeholder;
    return control;
}

function adapterField(adapter) {
    const control = document.createElement('select');
    control.add(new Option(adapter, adapter));
    control.disabled = true;
    const group = field('Adapters', control);
    group.classList.add('oc-profile-adapter');
    return group;
}

function numericFields(fields, profile, className) {
    const group = element('div', className);
    for (const [key, label, placeholder] of fields) {
        const control = numericControl(profile[key], placeholder);
        group.append(field(label, control));
    }

    return group;
}

function section(title, fields, profile, className = 'oc-two-columns') {
    const block = region(title);
    block.append(numericFields(fields, profile, className));
    return block;
}

function cameraDetails(profile) {
    return [
        adapterField(profile.adapter),
        section(
            'Measured timing',
            [
                ['triggerDelayUs', 'Trigger-to-exposure delay (µs)'],
                ['triggerJitterUs', 'Trigger jitter (µs)'],
                ['exposureJitterUs', 'Exposure jitter (µs)'],
                ['blindTimeUs', 'Blind time (µs)'],
                ['minInterframeUs', 'Minimum interframe time (µs)']
            ],
            profile,
            'oc-timing-list'
        ),
        section(
            'Camera limits',
            [
                ['minExposureUs', 'Minimum exposure (µs)'],
                ['maxExposureUs', 'Maximum exposure (µs)'],
                ['maxFrameRateHz', 'Maximum frame rate (fps)']
            ],
            profile,
            'oc-three-columns'
        )
    ];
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
        ['fullPowerDelayUs', 'Lamp-to-Q-switch delay at full output (µs)'],
        ['lowPowerDelayUs', 'Lamp-to-Q-switch delay at low output (µs)']
    ];
    for (const [key, label] of fields) {
        const row = rows.insertRow();
        const heading = element('th', '', label);
        heading.scope = 'row';
        row.append(heading);
        for (const [index, oscillator] of oscillators.entries()) {
            const control = numericControl(oscillator[key]);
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

    function showKind(kind) {
        const values = kind === profile.kind ? profile : {};
        fields.dataset.kind = kind;
        fields.replaceChildren(...laserFields(values, kind));
    }

    if (profile.kind) {
        showKind(profile.kind);
    }

    return [laserType(profile.kind, showKind), fields];
}

function syncDetails(profile) {
    return [
        adapterField(profile.adapter),
        field('Output channels', numericControl(profile.outputChannels)),
        numericFields(
            [
                ['triggerChannels', 'Trigger channels'],
                ['gateChannels', 'Gate channels']
            ],
            profile,
            'oc-two-columns'
        )
    ];
}

function unavailableAction(label, className) {
    const control = element('button', `oc-button ${className}`, label);
    control.type = 'button';
    control.disabled = true;
    control.title = 'Sample profiles are read-only.';
    return control;
}

export async function showProfiles(kind, snapshot, trigger) {
    const catalog = snapshot.opensync;
    let title = 'Laser Profiles';
    let records = catalog.laserProfiles;
    let showDetails = laserDetails;
    let initial;
    if (kind === 'camera-profiles') {
        title = 'Camera Profiles';
        records = catalog.cameraProfiles;
        showDetails = cameraDetails;
        initial = snapshot.project.cameras[0]?.profileId;
    } else if (kind === 'sync-profiles') {
        title = 'Synchronizer Profiles';
        records = catalog.profiles;
        showDetails = syncDetails;
        initial = snapshot.project.synchronizer.profileId;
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

    function displayProfile(profile) {
        for (const item of items.children) {
            item.setAttribute('aria-pressed', String(item.dataset.profile === profile?.id));
        }

        const nameLabel = kind === 'camera-profiles' ? 'Profile Name' : 'Profile name';
        form.replaceChildren(profileName(nameLabel, profile?.name ?? ''), ...showDetails(profile));
    }

    for (const record of records) {
        const item = button(
            record.name,
            function inspectProfile() {
                displayProfile(record);
            },
            'oc-profile-item'
        );
        item.dataset.profile = record.id;
        items.append(item);
    }

    if (kind === 'laser-profiles') {
        displayProfile();
    } else if (records.length) {
        const selected = records.find(
            function isInitial(record) {
                return record.id === initial;
            }
        ) ?? records[0];
        displayProfile(selected);
    } else {
        form.append(element('p', 'oc-empty', 'No sample profiles are defined.'));
    }

    side.append(unavailableAction('New Profile', 'oc-profile-new'), items);
    split.append(side, form);
    dialog.body.append(split);

    const cancel = button('Cancel', dialog.close);
    dialog.footer.append(
        unavailableAction('Delete Profile...', 'oc-profile-delete'),
        element('small', 'oc-profile-note', 'Sample profiles are read-only.'),
        cancel,
        unavailableAction('Save Changes', 'oc-primary')
    );
    await dialog.show(items.querySelector('[aria-pressed="true"]') ?? items.firstElementChild ?? cancel);
}
