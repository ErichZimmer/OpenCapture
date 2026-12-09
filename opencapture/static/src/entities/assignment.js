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

export function channelDraft(assignment) {
    return {
        outputs: [...assignment.outputs],
        outputLevels: [...(assignment.outputLevels ?? [])],
        gated: [...(assignment.gated ?? [])],
        triggerVoltages: [...(assignment.triggerVoltages ?? [3.3])],
        gateVoltages: [...(assignment.gateVoltages ?? [3.3])],
        trigger: assignment.trigger,
        gate: assignment.gate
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

    fillChannels(values, count, initial);
}

function fillChannels(values, count, initial) {
    while (values.length < count) {
        values.push(initial);
    }
}

export function includeProfileChannels(channels, profile, catalog) {
    // Keep hidden suffixes in this draft so switching back restores edits made in the same dialog.
    extendChannels(channels.outputs, profile.outputChannels, catalog.outputFunctions, 'unassigned');
    fillChannels(channels.outputLevels, profile.outputChannels, 'LVTTL');
    fillChannels(channels.gated, profile.outputChannels, null);
}

export function assignedChannels(channels, profile) {
    return {
        outputs: channels.outputs.slice(0, profile.outputChannels),
        gated: channels.gated.slice(0, profile.outputChannels),
        outputLevels: channels.outputLevels.slice(0, profile.outputChannels),
        triggerVoltages: [...channels.triggerVoltages],
        gateVoltages: [...channels.gateVoltages],
        trigger: channels.trigger,
        gate: channels.gate
    };
}
