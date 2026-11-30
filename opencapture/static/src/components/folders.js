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

export function releasePicker(id) {
    const options = {
        method: 'DELETE',
        keepalive: true
    };
    fetch('/api/folders/pick/' + id, options).catch(function hostDisconnected() {
        // The capture host expires tickets abandoned by a disconnected browser.
    });
}

export async function chooseDirectory(purpose, owner) {
    const selection = await chooseHostPath(purpose, owner);
    return selection?.path ?? null;
}

export function chooseAdapterFile(owner) {
    return chooseHostPath('adapter', owner);
}

async function chooseHostPath(purpose, owner) {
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
        releasePicker(id);
    }

    owner?.addEventListener('modal-closed', cancelPicker);
    window.addEventListener('pagehide', cancelPicker);

    try {
        await request('/api/folders/pick', 'POST', {id, purpose}, controller.signal);

        while (!controller.signal.aborted) {
            const selection = await request(url, 'GET', undefined, controller.signal);
            if (!selection.pending) {
                completed = true;
                if (controller.signal.aborted || !selection.path) {
                    return null;
                }

                return {id, path: selection.path};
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
