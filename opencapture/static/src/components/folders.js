import {request} from '../api.js';

export function hostPath(root, value) {
    if (!value) {
        return root;
    }
    const windows = !root.startsWith('/');
    const separator = windows ? '\\' : '/';
    const path = windows ? value.replace(/^"(.*)"$/, '$1').replaceAll('/', separator) : value;
    if (windows ? /^(?:[a-z]:\\|\\\\)/i.test(path) : path.startsWith('/')) {
        return path;
    }
    return (root.endsWith(separator) ? root : root + separator) + path;
}

export async function chooseDirectory(purpose, initial, owner) {
    if (owner && !owner.opened) {
        return null;
    }

    const id = crypto.randomUUID();
    const url = '/api/folders/pick/' + id;
    const controller = new AbortController();
    let completed = false;

    function cancelPicker() {
        if (controller.signal.aborted || completed) {
            return;
        }
        controller.abort();
        fetch(url, {method: 'DELETE', keepalive: true}).catch(function hostDisconnected() {
            // The capture host also expires tickets abandoned by a disconnected browser.
        });
    }

    owner?.addEventListener('modal-closed', cancelPicker);
    window.addEventListener('pagehide', cancelPicker);
    try {
        await request('/api/folders/pick', 'POST', {id, purpose, initial}, controller.signal);
        while (!controller.signal.aborted) {
            const selection = await request(url, 'GET', undefined, controller.signal);
            if (!selection.pending) {
                completed = true;
                return controller.signal.aborted ? null : selection.path;
            }
            await new Promise(function waitForSelection(resolve) {
                window.setTimeout(resolve, 220);
            });
        }
        return null;
    } catch (error) {
        if (controller.signal.aborted) {
            return null;
        }
        throw error;
    } finally {
        cancelPicker();
        owner?.removeEventListener('modal-closed', cancelPicker);
        window.removeEventListener('pagehide', cancelPicker);
    }
}
