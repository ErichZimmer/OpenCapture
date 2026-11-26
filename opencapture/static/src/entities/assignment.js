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
        } else {
            available.push(device);
        }
    }

    return {
        registered,
        available
    };
}
