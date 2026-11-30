import {request} from '../api.js';
import {button, element, field, input} from './controls.js';
import {addSaveActions, createDialog, holdDialog, showError} from './dialog.js';
import {chooseAdapterFile, releasePicker} from './folders.js';

const libraryPath = '/api/adapters/library';
const adapterMenu = document.querySelector('#menu-adapters');
let menuRevision = 0;

function displayAdapterCommands(library) {
    if (library.revision <= menuRevision) {
        return;
    }

    const focusedId = document.activeElement?.dataset.adapterId;
    let focus;

    for (const button of adapterMenu.querySelectorAll('[data-adapter-id]')) {
        button.remove();
    }

    for (const record of library.adapters) {
        const item = element('button', '', record.name);
        item.type = 'button';
        item.setAttribute('role', 'menuitem');
        item.dataset.command = 'edit-adapter:' + record.id;
        item.dataset.adapterId = record.id;
        adapterMenu.append(item);
        if (record.id === focusedId) {
            focus = item;
        }
    }

    menuRevision = library.revision;
    focus?.focus({preventScroll: true});
}

export async function loadAdapterLibrary() {
    const library = await request(libraryPath);
    displayAdapterCommands(library);
    return library;
}

export async function showAdapterLibrary(trigger, selectedId) {
    const library = await loadAdapterLibrary();
    let initial = library.adapters[0];

    if (selectedId) {
        initial = library.adapters.find(function isSelectedAdapter(record) {
            return record.id === selectedId;
        });
        if (!initial) {
            throw new Error('The selected adapter is no longer installed.');
        }
    }

    const dialog = await createDialog('Adapters', 'profiles', trigger);
    dialog.host.dataset.profileDialog = 'adapters';

    const split = element('div', 'oc-profile-split');
    const side = element('aside', 'oc-profiles-side');
    const items = element('div', 'oc-profile-list');
    items.setAttribute('role', 'group');
    items.setAttribute('aria-label', 'Installed adapters');

    const form = element('section', 'oc-profile-form');
    const name = input();
    name.maxLength = 120;

    const installed = input();
    installed.readOnly = true;
    const installedRow = field('Installed path', installed);

    const importPath = input();
    importPath.readOnly = true;
    importPath.placeholder = 'Choose a Python adapter file (.py)';

    let selected;
    let identifier;
    let source;

    function clearImport() {
        if (source) {
            releasePicker(source.id);
            source = undefined;
        }
    }

    function hasChanges() {
        return Boolean(source || name.value.trim() !== (selected?.name ?? ''));
    }

    function markEdited() {
        const hasFile = selected || source;
        save.disabled = !name.value.trim() || !hasFile || !hasChanges();
    }

    function display(record) {
        clearImport();
        selected = record;
        identifier = record?.id ?? 'adapter-' + crypto.randomUUID().replaceAll('-', '');
        name.value = record?.name ?? '';
        installed.value = record?.path ?? '';
        installedRow.hidden = !record;
        importPath.value = '';

        for (const item of items.children) {
            item.setAttribute('aria-pressed', String(item.dataset.adapter === record?.id));
        }

        markEdited();
    }

    async function selectDraft(record, origin) {
        if (dialog.body.inert || selected?.id === record?.id) {
            return;
        }

        if (hasChanges()) {
            const release = holdDialog(dialog);
            let discard = false;

            try {
                const prompt = await createDialog('Discard changes?', 'message');
                prompt.body.append(element('p', 'oc-message', 'Discard the unsaved adapter changes?'));
                const keep = button('Keep editing', prompt.close);
                const confirm = button('Discard', function discardDraft() {
                    discard = true;
                    prompt.close();
                }, 'oc-button oc-danger');
                prompt.footer.append(keep, confirm);

                await prompt.showUntilClosed(keep);
            } catch (error) {
                await showError('Adapter selection failed', error);
            } finally {
                release();
            }

            if (!discard) {
                origin.focus({preventScroll: true});
                return;
            }
        }

        display(record);
        name.focus();
    }

    const create = button('New Adapter', function newAdapter(event) {
        return selectDraft(undefined, event.currentTarget);
    }, 'oc-button oc-profile-new');

    for (const record of library.adapters) {
        const item = button(record.name, function chooseAdapter(event) {
            return selectDraft(record, event.currentTarget);
        }, 'oc-profile-item');
        item.dataset.adapter = record.id;
        items.append(item);
    }

    const browse = button('Browse...', async function browseAdapter() {
        const release = holdDialog(dialog);

        try {
            const selection = await chooseAdapterFile(dialog.host);
            if (selection && dialog.host.opened) {
                clearImport();
                source = selection;
                importPath.value = selection.path;
            }
        } catch (error) {
            if (dialog.host.opened) {
                await showError('Adapter file picker could not open', error);
            }
        } finally {
            if (dialog.host.opened) {
                release();
                markEdited();
                browse.focus({preventScroll: true});
            }
        }
    });

    const importRow = element('div', 'oc-folder-field');
    importRow.append(field('Adapter file', importPath), browse);
    form.append(field('Adapter name', name), installedRow, importRow);
    side.append(create, items);
    split.append(side, form);
    dialog.body.append(split);
    dialog.host.addEventListener('modal-closed', clearImport, {once: true});

    addSaveActions(dialog, 'Save Changes', async function saveAdapter() {
        const saved = await request(
            libraryPath + '/' + identifier,
            'PUT',
            {
                name: name.value.trim(),
                revision: library.revision,
                fileSelection: source?.id
            }
        );
        source = undefined;
        displayAdapterCommands(saved);
    }, 'Adapter could not be saved');

    const save = dialog.footer.querySelector('.oc-primary');
    name.addEventListener('input', markEdited);
    display(initial);

    await dialog.show(items.querySelector('[aria-pressed="true"]') ?? create);
}

export async function showDeviceDiscovery(trigger) {
    const initial = await request('/api/adapters');
    const dialog = await createDialog('Device Discovery', 'message', trigger);

    function render(snapshot) {
        const rows = [...snapshot.cameraDevices, ...snapshot.devices];
        dialog.body.replaceChildren(element('p', 'oc-inventory-count', rows.length + ' devices detected'));

        for (const row of rows) {
            dialog.body.append(element('p', '', row.name + ' · ' + row.serial + ' · ' + row.port));
        }

        dialog.body.append(element('h3', '', 'GenTL producers'));
        for (const path of snapshot.producers) {
            dialog.body.append(element('p', 'oc-context-note', path));
        }

        for (const issue of snapshot.issues) {
            dialog.body.append(element('p', 'oc-context-note', issue));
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
