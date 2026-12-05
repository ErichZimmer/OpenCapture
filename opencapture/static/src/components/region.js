import {button, element, field, input} from './controls.js';
import {addSaveActions, createDialog} from './dialog.js';

const bounds = [
    ['xStart', 'X start'],
    ['yStart', 'Y start'],
    ['xEnd', 'X end'],
    ['yEnd', 'Y end']
];

export async function showRegion(workspace, slot, save, trigger) {
    const camera = workspace.project.cameras.find(
        function matchesSlot(row) {
            return row.slot === slot;
        }
    );
    if (!camera) {
        throw new Error('This camera is no longer assigned.');
    }

    const roi = workspace.cameraFiles[slot]?.roi;
    const dialog = await createDialog(`Region of interest · ${slot}`, 'roi', trigger);
    const grid = element('div', 'oc-two-columns');
    const controls = {};
    for (const [key, label] of bounds) {
        const control = input(roi?.[key], 'number');
        control.min = '0';
        control.step = '1';
        controls[key] = control;
        grid.append(field(label, control));
    }

    const hint = 'Coordinates start at zero in the top-left corner. Ends are exclusive. '
        + 'Leave all four blank for the full frame.';
    dialog.body.append(element('p', 'oc-message', camera.deviceId), grid, element('p', 'oc-message', hint));

    function clearRegion() {
        for (const control of Object.values(controls)) {
            control.value = '';
        }
        controls.xStart.focus();
    }

    async function saveRegion() {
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
            bounds: Object.keys(values).length ? values : null
        };
        await save('roi', draft);
    }

    dialog.footer.append(button('Clear', clearRegion));
    addSaveActions(dialog, 'Save', saveRegion, 'Region of interest could not be saved');
    await dialog.showUntilClosed(controls.xStart);
}
