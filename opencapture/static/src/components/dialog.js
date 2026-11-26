import '../../vendor/arcane-os/runtime/arcane/modules/HTMLImport.js';
import {button, element} from './controls.js';

const modalUrl = '/static/vendor/arcane-os/runtime/arcane/components/modal.html';

export async function createDialog(title, variant, trigger) {
    const host = document.createElement('html-import');
    host.className = `oc-dialog oc-${variant}`;
    host.setAttribute('href', modalUrl);
    host.setAttribute('data-once', '');
    host.dataset.label = title;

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

        const closed = new Promise(
            function observeDismissal(resolve) {
                dialog.host.addEventListener('modal-closed', resolve, {once: true});
            }
        );
        await dialog.show(dismiss);
        await closed;
    } catch (componentError) {
        window.alert(`${title}\n\n${message}\n\n${componentError.message}`);
    }
}

export function addSaveActions(dialog, label, commit, errorTitle) {
    let saving = false;
    const cancel = button('Cancel', dialog.close);
    const save = button(label, saveDraft, 'oc-button oc-primary');
    dialog.footer.append(cancel, save);

    async function saveDraft() {
        if (saving) {
            return;
        }

        saving = true;
        dialog.host.configure({dismissible: false});
        dialog.body.inert = true;
        save.disabled = true;
        cancel.disabled = true;

        try {
            await commit();
        } catch (error) {
            // The parent stays locked while Arcane loads, shows and dismisses the error.
            await showError(errorTitle, error);

            saving = false;
            dialog.host.configure({dismissible: true});
            dialog.body.inert = false;
            save.disabled = false;
            cancel.disabled = false;
            save.focus({preventScroll: true});
            return;
        }

        await dialog.close();
    }
}
