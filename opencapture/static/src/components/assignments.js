import {splitDevices} from '../entities/assignment.js';
import {button, element, field, region, select} from './controls.js';
import {addSaveActions, createDialog} from './dialog.js';

function deviceRow(device, group, selectedId, detail, onChange) {
    const row = element('label', 'oc-device-row');
    const radio = document.createElement('input');
    radio.type = 'radio';
    radio.name = group;
    radio.value = device.id;
    radio.checked = device.id === selectedId;
    radio.addEventListener('change', onChange);

    const text = element('span', 'oc-row-description');
    text.append(element('strong', '', device.name), element('small', '', detail));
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

function addDeviceSelection(parent, draft, catalog) {
    const columns = element('div', 'oc-two-columns oc-device-columns');
    const availablePanel = region('Unregistered devices');
    const registeredPanel = region('Registered devices');
    const availableList = element('div', 'oc-device-list');
    const registeredList = element('div', 'oc-device-list');
    const newProfile = select(catalog.profiles, catalog.profiles[0].id, 'Registration profile');
    const activeProfile = select(catalog.profiles, draft.profileId, 'Assigned device profile');
    let availableId;

    function drawDevices() {
        const groups = splitDevices(catalog.devices, draft.registrations);
        availableId = groups.available[0]?.id ?? null;
        availableList.replaceChildren();
        for (const device of groups.available) {
            const row = deviceRow(device, 'available-device', availableId, device.port, function selectAvailable() {
                availableId = device.id;
            });
            availableList.append(row);
        }
        if (!groups.available.length) {
            availableList.append(element('p', 'oc-empty', 'All sample devices are registered.'));
        }
        register.disabled = !availableId;
        newProfile.disabled = !availableId;

        registeredList.replaceChildren();
        for (const device of groups.registered) {
            const row = deviceRow(device, 'selected-device', draft.deviceId, device.port, function selectRegistered() {
                draft.deviceId = device.id;
                draft.profileId = registeredProfile(draft, device.id).profileId;
                activeProfile.value = draft.profileId;
            });
            registeredList.append(row);
        }
        activeProfile.value = draft.profileId;
    }

    const register = button('Register', function registerSample() {
        draft.registrations.push({
            deviceId: availableId,
            profileId: newProfile.value
        });
        draft.deviceId = availableId;
        draft.profileId = newProfile.value;
        drawDevices();
        registeredList.querySelector('input:checked')?.focus();
    });
    activeProfile.addEventListener('change', function assignProfile() {
        draft.profileId = activeProfile.value;
        registeredProfile(draft, draft.deviceId).profileId = activeProfile.value;
    });

    const registration = element('div', 'oc-registration');
    registration.append(field('Device profile', newProfile), register);
    availablePanel.append(availableList, registration);
    registeredPanel.append(registeredList, field('Assigned profile', activeProfile));
    columns.append(availablePanel, registeredPanel);
    parent.append(columns);
    drawDevices();
}

function outputAssignments(draft, catalog) {
    const section = region('Output assignments');
    const table = element('table', 'oc-outputs');
    const head = table.createTHead().insertRow();
    for (const title of ['Channel', 'Function']) {
        const th = element('th', '', title);
        th.scope = 'col';
        head.append(th);
    }

    const rows = table.createTBody();
    for (const [index, id] of draft.outputs.entries()) {
        const row = rows.insertRow();
        const label = `Channel ${index + 1}`;
        const th = element('th', '', label);
        th.scope = 'row';
        row.append(th);

        const control = select(catalog.outputFunctions, id, `${label} function`);
        control.addEventListener('change', function chooseFunction() {
            draft.outputs[index] = control.value;
        });
        row.insertCell().append(control);
    }

    section.append(table);
    return section;
}

export async function showSynchronizer(snapshot, save, trigger) {
    const dialog = await createDialog('Assign Synchronizer', 'sync', trigger);
    const catalog = snapshot.opensync;
    const draft = structuredClone(snapshot.project.synchronizer);
    dialog.body.append(element('p', 'oc-context-note', 'Sample device inventory'));
    addDeviceSelection(dialog.body, draft, catalog);

    const laserPanel = element('div', 'oc-laser-row');
    const laser = select(catalog.laserProfiles, draft.laserProfileId, 'Laser profile');
    laserPanel.append(field('Laser profile', laser), element('small', '', 'Pulse widths from profile'));
    const inputs = region('Input assignments');
    const inputGrid = element('div', 'oc-two-columns');
    const triggerInput = select(catalog.triggerFunctions, draft.trigger, 'Trigger channel 1');
    const gateInput = select(catalog.gateFunctions, draft.gate, 'Gate channel 1');
    inputGrid.append(field('Trigger channel 1', triggerInput), field('Gate channel 1', gateInput));
    inputs.append(inputGrid);
    dialog.body.append(laserPanel, outputAssignments(draft, catalog), inputs);

    addSaveActions(dialog, 'Save Assignment', async function saveAssignment() {
        draft.laserProfileId = laser.value;
        draft.trigger = triggerInput.value;
        draft.gate = gateInput.value;
        await save('synchronizer', draft);
    }, 'Assignment could not be saved');
    await dialog.show(dialog.body.querySelector('[name="selected-device"]:checked'));
}

function cameraSlots(count) {
    const slots = [{id: '', name: 'Unassigned'}];
    for (let index = 0; index < count; index++) {
        const id = `cam${index}`;
        slots.push({id, name: id});
    }
    return slots;
}

export async function showCameras(snapshot, save, trigger) {
    const dialog = await createDialog('Assign Cameras', 'cameras', trigger);
    const catalog = snapshot.opensync;
    const title = element('p', 'oc-inventory-count', `${catalog.cameraDevices.length} sample cameras`);
    const scroller = element('div', 'oc-camera-scroll');
    const table = element('table', 'oc-cameras-table');
    const heading = table.createTHead().insertRow();
    for (const text of ['Connection', 'Camera', 'Camera profile', 'Project slot']) {
        const th = element('th', '', text);
        th.scope = 'col';
        heading.append(th);
    }

    const rows = table.createTBody();
    const slots = cameraSlots(catalog.cameraDevices.length);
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
        controls.push({
            deviceId: device.id,
            profile,
            slot
        });
    }

    scroller.append(table);
    dialog.body.append(title, scroller);
    addSaveActions(dialog, 'Save Assignments', async function saveAssignments() {
        const cameras = [];
        for (const {deviceId, profile, slot} of controls) {
            if (slot.value) {
                cameras.push({
                    deviceId,
                    profileId: profile.value,
                    slot: slot.value
                });
            }
        }
        await save('cameras', cameras);
    }, 'Camera assignments could not be saved');
    await dialog.show(dialog.body.querySelector('select'));
}
