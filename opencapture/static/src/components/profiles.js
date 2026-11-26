import {button, element, field, input, region} from './controls.js';
import {createDialog} from './dialog.js';

function detail(label, value) {
    const control = input(value ?? '—');
    control.readOnly = true;
    return field(label, control);
}

function details(title, fields, profile, className = 'oc-two-columns') {
    const section = region(title);
    const group = element('div', className);
    for (const [key, label] of fields) {
        group.append(detail(label, profile[key]));
    }
    section.append(group);
    return section;
}

function cameraDetails(profile) {
    return [
        detail('Adapter', profile.adapter),
        details(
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
        details(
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
    const table = element('table', 'oc-oscillators');
    const header = table.createTHead().insertRow();
    header.append(element('th', '', 'Timing (µs)'));
    for (const [index] of oscillators.entries()) {
        header.append(element('th', '', `Oscillator ${index + 1}`));
    }

    const rows = table.createTBody();
    const fields = [
        ['flashlampWidthUs', 'Flashlamp TTL pulse width'],
        ['qSwitchWidthUs', 'Q-switch TTL pulse width'],
        ['fullPowerDelayUs', 'Lamp-to-Q-switch delay at full output'],
        ['lowPowerDelayUs', 'Lamp-to-Q-switch delay at low output']
    ];
    for (const [key, label] of fields) {
        const row = rows.insertRow();
        row.append(element('th', '', label));
        for (const oscillator of oscillators) {
            row.insertCell().textContent = oscillator[key] ?? '—';
        }
    }
    return table;
}

function laserDetails(profile) {
    const isFlashlamp = profile.kind === 'flashlamp';
    const kind = isFlashlamp ? 'Flashlamp' : 'Diode';
    const sections = [
        detail('Laser type', kind),
        details(
            'Pulse separation',
            [
                ['minSeparationUs', 'Minimum separation (µs)'],
                ['maxSeparationUs', 'Maximum separation (µs)']
            ],
            profile
        )
    ];

    if (isFlashlamp) {
        sections.push(oscillatorTable(profile.oscillators));
    } else {
        sections.push(
            details(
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
        details(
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

function syncDetails(profile) {
    return [
        detail('Adapter', profile.adapter),
        detail('Output channels', profile.outputChannels),
        details(
            'Input channels',
            [
                ['triggerChannels', 'Trigger channels'],
                ['gateChannels', 'Gate channels']
            ],
            profile
        )
    ];
}

export async function showProfiles(kind, snapshot, trigger) {
    const catalog = snapshot.opensync;
    let title = 'Laser Profiles';
    let records = catalog.laserProfiles;
    let showDetails = laserDetails;
    let initial = snapshot.project.synchronizer.laserProfileId;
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
    } else {
        const laserKind = kind === 'diode-profiles' ? 'diode' : 'flashlamp';
        initial = records.find(
            function matchesType(profile) {
                return profile.kind === laserKind;
            }
        )?.id;
    }

    const dialog = await createDialog(title, 'profiles', trigger);
    const split = element('div', 'oc-profile-split');
    const side = element('aside', 'oc-profiles-side');
    const items = element('div', 'oc-profile-list');
    items.setAttribute('aria-label', 'Available profiles');
    const form = element('section', 'oc-profile-form');

    function selectProfile(profile) {
        for (const item of items.children) {
            item.setAttribute('aria-pressed', String(item.dataset.profile === profile.id));
        }
        form.replaceChildren(detail('Profile name', profile.name), ...showDetails(profile));
    }

    for (const record of records) {
        const item = button(
            record.name,
            function inspectProfile() {
                selectProfile(record);
            },
            'oc-profile-item'
        );
        item.dataset.profile = record.id;
        items.append(item);
    }

    const selected = records.find(
        function isInitial(record) {
            return record.id === initial;
        }
    ) ?? records[0];
    if (selected) {
        selectProfile(selected);
    } else {
        form.append(element('p', 'oc-empty', 'No sample profiles are defined.'));
    }

    side.append(element('h3', '', 'Available profiles'), items);
    split.append(side, form);
    dialog.body.append(split);
    dialog.footer.append(element('small', 'oc-profile-note', 'Read-only sample definitions · opensync.json'));
    dialog.footer.append(button('Close', dialog.close, 'oc-button oc-primary'));
    await dialog.show(items.querySelector('[aria-pressed="true"]'));
}
