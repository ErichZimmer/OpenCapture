export function splitDevices(devices, registrations) {
    const registeredIds = new Set(
        registrations.map(
            function registeredId(registration) {
                return registration.deviceId;
            }
        )
    );

    const registered = [];
    const available = [];

    for (const device of devices) {
        if (registeredIds.has(device.id)) {
            registered.push(device);
        } else if (device.connected !== false) {
            available.push(device);
        }
    }

    return {
        registered,
        available
    };
}

export function cameraSlots() {
    const slots = [
        {
            id: '',
            name: 'Unassigned'
        }
    ];

    for (let index = 0; index < 8; index++) {
        const id = `cam${index}`;
        slots.push(
            {
                id,
                name: id
            }
        );
    }

    return slots;
}

function inputChannels(value, count) {
    if (count === 0) {
        return [];
    }

    return Array.isArray(value) ? [...value] : [value];
}

export function channelDraft(assignment, profile) {
    return {
        outputs: [...assignment.outputs],
        trigger: inputChannels(assignment.trigger, profile.triggerChannels),
        gate: inputChannels(assignment.gate, profile.gateChannels)
    };
}

function extendChannels(values, count, choices, inactiveId) {
    if (values.length >= count) {
        return;
    }

    const hasInactive = choices.some(
        function isInactive(choice) {
            return choice.id === inactiveId;
        }
    );
    const initial = hasInactive ? inactiveId : '';

    while (values.length < count) {
        values.push(initial);
    }
}

export function includeProfileChannels(channels, profile, catalog) {
    // Keep hidden suffixes in this draft so switching back restores edits made in the same dialog.
    extendChannels(channels.outputs, profile.outputChannels, catalog.outputFunctions, 'unassigned');
    extendChannels(channels.trigger, profile.triggerChannels, catalog.triggerFunctions, 'disabled');
    extendChannels(channels.gate, profile.gateChannels, catalog.gateFunctions, 'disabled');
}

function savedInputs(values, count) {
    return count === 1 ? values[0] : values.slice(0, count);
}

export function assignedChannels(channels, profile) {
    return {
        outputs: channels.outputs.slice(0, profile.outputChannels),
        trigger: savedInputs(channels.trigger, profile.triggerChannels),
        gate: savedInputs(channels.gate, profile.gateChannels)
    };
}
