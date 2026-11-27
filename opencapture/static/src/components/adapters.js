import {request} from '../api.js';
import {button, element} from './controls.js';
import {createDialog, holdDialog, showError} from './dialog.js';

export async function showAdapter(kind, trigger) {
    const camera = kind === 'gentl-adapter';
    const title = camera ? 'GenICam' : 'OpenSync';

    const initial = await request('/api/adapters');
    const dialog = await createDialog(title, 'message', trigger);

    function render(snapshot) {
        const rows = camera ? snapshot.cameraDevices : snapshot.devices;
        dialog.body.replaceChildren(element('p', 'oc-inventory-count', rows.length + ' devices detected'));

        for (const row of rows) {
            dialog.body.append(element('p', '', row.name + ' · ' + row.serial + ' · ' + row.port));
        }

        if (camera) {
            dialog.body.append(element('h3', '', 'GenTL producers'));

            for (const path of snapshot.producers) {
                dialog.body.append(element('p', 'oc-context-note', path));
            }
        }

        for (const issue of snapshot.issues) {
            if (issue.startsWith(title + ':')) {
                dialog.body.append(element('p', 'oc-context-note', issue));
            }
        }
    }

    const refresh = button('Refresh', async function discover() {
        const release = holdDialog(dialog);

        try {
            render(await request('/api/adapters?refresh=1'));
        } catch (error) {
            await showError('Device discovery failed', error);
        } finally {
            release();
            refresh.focus();
        }
    });

    dialog.footer.append(refresh, button('Close', dialog.close, 'oc-button oc-primary'));

    render(initial);
    await dialog.show(refresh);
}
