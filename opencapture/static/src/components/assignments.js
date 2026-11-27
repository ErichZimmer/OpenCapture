import {assignedChannels, cameraSlots, channelDraft, includeProfileChannels, splitDevices} from '../entities/assignment.js';
import {button, element, field, region, select} from './controls.js';
import {addSaveActions, createDialog} from './dialog.js';

function deviceRow(device, group, selectedId, name, detail, onChange) {
    const row = element('label', 'oc-device-row');
    const radio = document.createElement('input');
    radio.type = 'radio';
    radio.name = group;
    radio.value = device.id;
    radio.checked = device.id === selectedId;
    radio.addEventListener('change', onChange);

    const text = element('span', 'oc-row-description');
    text.append(element('strong', '', name), element('small', '', detail));
    row.append(radio, text);
    return row;
}

function registeredProfile(draft, deviceId) {
    return draft.registrations.find(
        function forDevice(registration) {
            return registration.deviceId === deviceId;
        }
    );
}

function addDeviceSelection(parent, draft, catalog, showProfile) {
    const columns = element('div', 'oc-two-columns oc-device-columns');
    const availablePanel = region('Unregistered Devices');
    const registeredPanel = region('Registered Devices');
    const availableList = element('div', 'oc-device-list');
    const registeredList = element('div', 'oc-device-list');
    const registrationProfile = draft.deviceId === null ? draft.profileId : catalog.profiles[0].id;
    const newProfile = select(catalog.profiles, registrationProfile, 'Registration profile');
    const activeProfile = select(catalog.profiles, draft.profileId, 'Assigned device profile');
    const unassigned = new Option('Unassigned', '');
    unassigned.disabled = true;
    unassigned.hidden = true;
    activeProfile.prepend(unassigned);
    let availableId;

    function chooseDevice(deviceId, profileId) {
        draft.deviceId = deviceId;
        activeProfile.disabled = deviceId === null;
        activeProfile.value = deviceId === null ? '' : profileId;
        showProfile(profileId);
    }

    function unregisterDevice(device) {
        newProfile.value = registeredProfile(draft, device.id).profileId;
        draft.registrations = draft.registrations.filter(
            function keepRegistration(registration) {
                return registration.deviceId !== device.id;
            }
        );
        if (draft.deviceId === device.id) {
            chooseDevice(null, draft.profileId);
        }

        drawDevices(device.id);
        availableList.querySelector('input:checked')?.focus();
    }

    function drawDevices(preferredAvailableId) {
        const groups = splitDevices(catalog.devices, draft.registrations);
        availableId = preferredAvailableId ?? groups.available[0]?.id ?? null;
        availableList.replaceChildren();
        for (const device of groups.available) {
            const row = deviceRow(
                device,
                'available-device',
                availableId,
                device.port,
                device.name,
                function selectAvailable() {
                    availableId = device.id;
                }
            );
            availableList.append(row);
        }

        if (!groups.available.length) {
            const empty = catalog.devices.length ? 'All sample devices are registered.' : 'No devices detected.';
            availableList.append(element('p', 'oc-empty', empty));
        }

        register.disabled = !availableId;
        newProfile.disabled = !availableId;

        registeredList.replaceChildren();
        for (const device of groups.registered) {
            const row = deviceRow(
                device,
                'selected-device',
                draft.deviceId,
                device.name,
                device.port,
                function selectRegistered() {
                    const registration = registeredProfile(draft, device.id);
                    chooseDevice(device.id, registration.profileId);
                }
            );
            const remove = button(
                'Unregister',
                function removeRegistration() {
                    unregisterDevice(device);
                },
                'oc-button oc-unregister'
            );
            remove.setAttribute('aria-label', `Unregister ${device.name} (${device.port ?? device.id})`);
            const entry = element('div', 'oc-registered-row');
            entry.append(row, remove);
            registeredList.append(entry);
        }
        if (!groups.registered.length) {
            registeredList.append(element('p', 'oc-empty', 'No registered devices.'));
        }
    }

    const register = button(
        'Register',
        function registerSample() {
            draft.registrations.push(
                {
                    deviceId: availableId,
                    profileId: newProfile.value
                }
            );
            chooseDevice(availableId, newProfile.value);
            drawDevices();
            registeredList.querySelector('input:checked')?.focus();
        }
    );
    activeProfile.addEventListener(
        'change',
        function assignProfile() {
            registeredProfile(draft, draft.deviceId).profileId = activeProfile.value;
            chooseDevice(draft.deviceId, activeProfile.value);
        }
    );

    const registration = element('div', 'oc-registration');
    registration.append(field('Device profile', newProfile), register);
    availablePanel.append(availableList, registration);
    registeredPanel.append(registeredList, field('Assigned profile', activeProfile));
    columns.append(availablePanel, registeredPanel);
    parent.append(columns);
    drawDevices();
    chooseDevice(draft.deviceId, draft.profileId);
}

function outputRows(section) {
    const table = element('table', 'oc-outputs');
    const head = table.createTHead().insertRow();
    for (const title of ['Channel', 'Function']) {
        const th = element('th', '', title);
        th.scope = 'col';
        head.append(th);
    }

    section.append(table);
    return table.createTBody();
}

function channelControl(functions, values, index, label) {
    const control = select(functions, values[index], label);
    if (values[index] === '') {
        const choose = new Option('Choose a function…', '', true, true);
        choose.disabled = true;
        control.prepend(choose);
    }

    control.addEventListener(
        'change',
        function updateChannel() {
            values[index] = control.value;
        }
    );
    return control;
}

function showOutputs(rows, values, count, functions) {
    rows.replaceChildren();
    for (let index = 0; index < count; index++) {
        const row = rows.insertRow();
        const label = `Channel ${index + 1}`;
        const th = element('th', '', label);
        th.scope = 'row';
        row.append(th);

        const control = channelControl(functions, values, index, `${label} function`);
        row.insertCell().append(control);
    }
}

function addInputs(grid, type, values, count, functions) {
    for (let index = 0; index < count; index++) {
        const label = `${type} channel ${index + 1}`;
        const control = channelControl(functions, values, index, label);
        grid.append(field(label, control));
    }
}

export async function showSynchronizer(snapshot, save, trigger) {
    const dialog = await createDialog('Assign Synchronizer', 'sync', trigger);
    const catalog = snapshot.opensync;
    const savedAssignment = snapshot.project.synchronizer;
    const draft = structuredClone(savedAssignment);
    const profiles = new Map();
    for (const profile of catalog.profiles) {
        profiles.set(profile.id, profile);
    }

    let profile = profiles.get(draft.profileId);
    const channels = channelDraft(draft, profile);
    const outputs = region('Output assignments');
    const rows = outputRows(outputs);
    const inputs = region('Input assignments');
    const inputGrid = element('div', 'oc-two-columns');
    inputs.append(inputGrid);

    function showProfile(profileId) {
        // An unassigned project uses its saved channel plan even after inspecting another device.
        draft.profileId = draft.deviceId === null ? savedAssignment.profileId : profileId;
        profile = profiles.get(draft.profileId);
        includeProfileChannels(channels, profile, catalog);
        showOutputs(rows, channels.outputs, profile.outputChannels, catalog.outputFunctions);

        inputGrid.replaceChildren();
        addInputs(inputGrid, 'Trigger', channels.trigger, profile.triggerChannels, catalog.triggerFunctions);
        addInputs(inputGrid, 'Gate', channels.gate, profile.gateChannels, catalog.gateFunctions);
        if (profile.triggerChannels === 0 && profile.gateChannels === 0) {
            inputGrid.append(element('p', 'oc-empty', 'This profile has no input channels.'));
        }
    }

    dialog.host.querySelector('.oc-dialog-title').append(element('small', 'oc-sample-tag', 'Sample inventory'));
    addDeviceSelection(dialog.body, draft, catalog, showProfile);
    const initialChannels = assignedChannels(channels, profile);

    const laserPanel = element('div', 'oc-laser-row');
    const laser = select(catalog.laserProfiles, draft.laserProfileId, 'Laser profile');
    laserPanel.append(field('Laser profile', laser), element('small', '', 'TTL widths applied from profile'));
    dialog.body.append(laserPanel, outputs, inputs);

    addSaveActions(
        dialog,
        'Save Assignment',
        async function saveAssignment() {
            const devicesChanged = draft.registrations.length !== savedAssignment.registrations.length
                || draft.registrations.some(
                    function differentDevice(registration, index) {
                        return registration.deviceId !== savedAssignment.registrations[index].deviceId;
                    }
                );
            const membershipOnly = draft.deviceId === null
                || (devicesChanged && draft.deviceId === savedAssignment.deviceId);
            const routing = assignedChannels(channels, profile);
            const sameRouting = draft.profileId === savedAssignment.profileId
                && laser.value === savedAssignment.laserProfileId
                && JSON.stringify(routing) === JSON.stringify(initialChannels);
            if (membershipOnly && sameRouting) {
                await save(
                    'synchronizer',
                    {
                        deviceId: draft.deviceId,
                        registrations: draft.registrations
                    }
                );
                return;
            }

            await save(
                'synchronizer',
                {
                    ...draft,
                    ...routing,
                    laserProfileId: laser.value
                }
            );
        },
        'Assignment could not be saved'
    );
    const firstDevice = dialog.body.querySelector('[name="selected-device"]:checked')
        ?? dialog.body.querySelector('.oc-device-list input');
    await dialog.show(firstDevice ?? dialog.footer.querySelector('button'));
}

export async function showCameras(snapshot, save, trigger) {
    const dialog = await createDialog('Assign Cameras', 'cameras', trigger);
    const catalog = snapshot.opensync;
    dialog.host.querySelector('.oc-dialog-title').append(element('small', 'oc-sample-tag', 'Sample inventory'));
    const inventory = element('div', 'oc-inventory-toolbar');
    const title = element('p', 'oc-inventory-count', `${catalog.cameraDevices.length} devices detected`);
    const refresh = element('button', 'oc-button', 'Refresh');
    refresh.type = 'button';
    refresh.disabled = true;
    refresh.title = 'Hardware discovery is unavailable for this sample inventory';
    inventory.append(title, refresh);
    const scroller = element('div', 'oc-camera-scroll');
    const table = element('table', 'oc-cameras-table');
    const heading = table.createTHead().insertRow();
    for (const text of ['Connection', 'Camera', 'Camera profile', 'Project slot']) {
        const th = element('th', '', text);
        th.scope = 'col';
        heading.append(th);
    }

    const rows = table.createTBody();
    const slots = cameraSlots();
    const controls = [];
    for (const device of catalog.cameraDevices) {
        const assignment = snapshot.project.cameras.find(
            function forDevice(camera) {
                return camera.deviceId === device.id;
            }
        );
        const row = rows.insertRow();
        row.insertCell().append(element('strong', '', device.connection), element('small', '', device.port));
        row.insertCell().append(element('span', '', device.name), element('small', '', device.serial));

        const profileId = assignment?.profileId ?? device.defaultProfileId;
        const profile = select(catalog.cameraProfiles, profileId, `Camera profile for ${device.serial}`);
        const slot = select(slots, assignment?.slot ?? '', `Project slot for ${device.serial}`);
        row.insertCell().append(profile);
        row.insertCell().append(slot);
        controls.push(
            {
                deviceId: device.id,
                profile,
                slot
            }
        );
    }

    scroller.append(table);
    dialog.body.append(inventory, scroller);
    addSaveActions(
        dialog,
        'Save Assignments',
        async function saveAssignments() {
            const cameras = [];
            for (const {deviceId, profile, slot} of controls) {
                if (slot.value) {
                    cameras.push(
                        {
                            deviceId,
                            profileId: profile.value,
                            slot: slot.value
                        }
                    );
                }
            }

            await save('cameras', cameras);
        },
        'Camera assignments could not be saved'
    );
    await dialog.show(dialog.body.querySelector('select'));
}
