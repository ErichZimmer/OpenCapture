import '../../vendor/arcane-os/runtime/arcane/modules/HTMLImport.js';
import {button, element} from './controls.js';

const modalUrl = '/static/vendor/arcane-os/runtime/arcane/components/modal.html';

export async function createDialog(title, variant, trigger) {
    const host = document.createElement('html-import');
    host.className = `oc-dialog oc-${variant}`;
    host.setAttribute('href', modalUrl);
    host.setAttribute('data-once', '');
    host.dataset.label = title;

    const folder = trigger?.closest('#project-tree details');
    if (folder) {
        host.addEventListener('modal-closed', function returnToFolder() {
            if (!trigger.isConnected && folder.isConnected) {
                folder.querySelector('summary').focus({preventScroll: true});
            }
        }, {once: true});
    }

    const heading = element('h2', 'oc-dialog-title', title);
    heading.slot = 'header';

    const body = element('div', 'oc-dialog-body');
    body.slot = 'body';

    const footer = element('div', 'oc-dialog-actions');
    footer.slot = 'footer';

    host.append(heading, body, footer);

    const ready = new Promise(
        function loadModal(resolve, reject) {
            host.addEventListener('html-import-ready', resolve, {once: true});
            host.addEventListener(
                'html-import-error',
                function componentFailed() {
                    host.remove();
                    reject(new Error('The local Arcane dialog component could not be loaded.'));
                },
                {once: true}
            );
        }
    );
    document.body.append(host);
    await ready;

    host.shadowRoot.querySelector('dialog').setAttribute('aria-label', title);

    async function show(firstControl) {
        if (trigger?.isConnected) {
            trigger.focus({preventScroll: true});
        }

        await host.open();
        firstControl?.focus({preventScroll: true});
    }

    return {
        host,
        body,
        footer,
        show,
        showUntilClosed: async function showUntilClosed(firstControl) {
            const closed = new Promise(
                function observeDismissal(resolve) {
                    host.addEventListener('modal-closed', resolve, {once: true});
                }
            );
            await show(firstControl);
            await closed;
        },
        close: function closeDialog() {
            return host.close();
        }
    };
}

export async function showError(title, error, trigger) {
    const message = error instanceof Error ? error.message : String(error);

    try {
        const dialog = await createDialog(title, 'error', trigger);
        const text = element('p', 'oc-message', message);
        const dismiss = button('OK', dialog.close, 'oc-button oc-primary');
        dialog.body.append(text);
        dialog.footer.append(dismiss);

        await dialog.showUntilClosed(dismiss);
    } catch (componentError) {
        window.alert(`${title}\n\n${message}\n\n${componentError.message}`);
    }
}

export function holdDialog(dialog) {
    const buttons = dialog.footer.querySelectorAll('button:enabled');
    dialog.host.configure({dismissible: false});
    dialog.body.inert = true;

    for (const control of buttons) {
        control.disabled = true;
    }

    return function releaseDialog() {
        dialog.host.configure({dismissible: true});
        dialog.body.inert = false;

        for (const control of buttons) {
            control.disabled = false;
        }
    };
}

export function addSaveActions(dialog, label, commit, errorTitle) {
    const cancel = button(
        'Cancel',
        function cancelDraft() {
            if (!dialog.body.inert) {
                return dialog.close();
            }
        }
    );
    const save = button(label, saveDraft, 'oc-button oc-primary');
    dialog.footer.append(cancel, save);

    async function saveDraft() {
        if (dialog.body.inert) {
            return;
        }

        const release = holdDialog(dialog);
        try {
            await commit();
        } catch (error) {
            // The parent stays locked while Arcane loads, shows and dismisses the error.
            try {
                await showError(errorTitle, error);
            } finally {
                release();
                save.focus({preventScroll: true});
            }

            return;
        }

        await dialog.close();
    }
}
