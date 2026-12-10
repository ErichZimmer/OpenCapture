import {request} from '../api.js';
import {button, element, input} from './controls.js';
import {createDialog, holdDialog, showError} from './dialog.js';

async function confirmRemoval(projects, removeData) {
    const prompt = await createDialog('Remove Projects', 'remove-confirm');
    const names = projects.map(function projectName(project) {
        return project.name;
    });
    const subject = new Intl.ListFormat('en').format(names);
    const message = element('p', 'oc-message');
    message.append(`Remove ${subject} from OpenCapture`);

    if (removeData) {
        const folders = names.length === 1 ? 'the project folder' : 'the selected project folders';
        const target = names.length === 2 ? 'both project folders' : folders;
        message.append(' and ', element('strong', '', 'permanently delete'), ` ${target}?`);
    } else {
        const folders = names.length === 1 ? 'Its folder' : 'Their folders';
        message.append(`? ${folders} will be kept.`);
    }

    let confirmed = false;
    const cancel = button('Cancel', prompt.close);
    const style = removeData ? 'oc-button oc-remove-data-ok' : 'oc-button oc-primary';
    const ok = button('OK', function confirmSelection() {
        confirmed = true;
        return prompt.close();
    }, style);

    prompt.body.append(message);
    prompt.footer.append(cancel, ok);
    await prompt.showUntilClosed(cancel);
    return confirmed;
}

export async function showRemoveProjects(trigger, onRemoved) {
    const {projects} = await request('/api/projects/registry/entries');
    const dialog = await createDialog('Remove Projects', 'remove-projects', trigger);
    const exit = button('Exit', dialog.close);
    const heading = dialog.host.querySelector('.oc-dialog-title');
    heading.append(exit);

    const list = element('div', 'oc-remove-list');
    const table = list.appendChild(element('table'));
    table.setAttribute('aria-label', 'Registered projects');
    const header = table.createTHead().insertRow();
    for (const title of ['Project name', 'Directory']) {
        const column = element('th', '', title);
        column.scope = 'col';
        header.append(column);
    }

    const rows = table.createTBody();
    const empty = element('p', 'oc-empty', 'No registered projects.');
    const selected = new Set();
    for (const project of projects) {
        const row = rows.insertRow();
        const choice = element('label', 'oc-remove-choice');
        const check = input('', 'checkbox');
        choice.append(check, project.name);
        row.insertCell().append(choice);
        row.insertCell().textContent = project.path;

        check.addEventListener('change', function selectProject() {
            if (check.checked) {
                selected.add(project.id);
            } else {
                selected.delete(project.id);
            }

            remove.disabled = !selected.size;
        });
        row.dataset.projectId = project.id;
    }

    empty.hidden = projects.length > 0;
    list.append(empty);
    dialog.body.append(list);

    const option = element('div', 'oc-remove-option');
    const choice = element('label', 'oc-remove-choice');
    const removeData = input('', 'checkbox');
    choice.append(removeData, 'Remove data');
    const hint = element('small', '', 'Also delete the selected project folders and their contents.');
    hint.id = 'remove-data-hint';
    removeData.setAttribute('aria-describedby', hint.id);
    option.append(choice, hint);

    const remove = button('Remove', removeSelected, 'oc-button oc-primary');
    remove.disabled = true;
    dialog.footer.append(option, remove);

    async function removeSelected() {
        if (dialog.body.inert || !selected.size) {
            return;
        }

        const pending = projects.filter(function isSelected(project) {
            return selected.has(project.id);
        });
        const deleteFolders = removeData.checked;
        const release = holdDialog(dialog);
        exit.disabled = true;
        removeData.disabled = true;

        try {
            if (!await confirmRemoval(pending, deleteFolders)) {
                return;
            }

            const removal = {
                ids: [...selected],
                removeData: deleteFolders
            };
            if (deleteFolders) {
                removal.paths = {};
                for (const project of pending) {
                    removal.paths[project.id] = project.path;
                }
            }

            const result = await request('/api/projects/remove', 'POST', removal);

            for (const row of Array.from(rows.rows)) {
                const id = row.dataset.projectId;
                if (result.removed.includes(id)) {
                    row.remove();
                    selected.delete(id);
                }
            }

            empty.hidden = rows.rows.length > 0;
            onRemoved(result.removed);

            if (result.errors.length) {
                const messages = result.errors.map(function describeFailure(error) {
                    return `${error.path}\n${error.message}`;
                });
                await showError('Could not remove projects', messages.join('\n\n'));
            } else {
                removeData.checked = false;
            }
        } catch (error) {
            await showError('Could not remove projects', error);
        } finally {
            release();
            exit.disabled = false;
            removeData.disabled = false;
            remove.disabled = !selected.size;
            const next = remove.disabled ? (rows.querySelector('input') ?? exit) : remove;
            next.focus({preventScroll: true});
        }
    }

    await dialog.showUntilClosed(rows.querySelector('input') ?? exit);
}
