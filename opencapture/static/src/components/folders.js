import {request} from '../api.js';
import {button, element, field, icon, input} from './controls.js';
import {createDialog, holdDialog, showError} from './dialog.js';

export function hostPath(root, relative) {
    const separator = root.includes('\\') ? '\\' : '/';
    return relative ? root.replace(/[\\/]$/, '') + separator + relative.split('/').join(separator) : root;
}

export async function chooseHostLocation(root, parent, options = {}) {
    const loading = Boolean(options.projects);
    const dialog = await createDialog(loading ? 'Load Project' : 'Choose Parent Folder', 'library', options.trigger);
    const location = element('span', 'oc-library-location');
    const list = element('div', 'oc-folder-list');
    const chosen = input('');
    chosen.readOnly = true;
    const history = [];
    let relative = options.initial ?? '';
    let selected;
    let result;
    let currentRequest = 0;

    async function navigate(path, remember) {
        const sequence = ++currentRequest;
        accept.disabled = true;
        try {
            const data = await request('/api/folders?path=' + encodeURIComponent(path));
            if (sequence !== currentRequest || !dialog.host.isConnected) {
                return;
            }
            if (remember) {
                history.push(relative);
            }
            relative = path;
            selected = null;
            chosen.value = loading ? '' : hostPath(root.path, path);
            accept.disabled = loading;
            back.disabled = !history.length;
            up.disabled = !relative;
            location.textContent = hostPath(root.path, path);
            list.replaceChildren(element('h3', '', 'Name'));
            for (const folder of data.folders) {
                const row = button(folder, function openFolder() {
                    navigate(path ? path + '/' + folder : folder, true);
                }, 'oc-folder-row');
                row.prepend(icon('folder'));
                list.append(row);
            }
            for (const project of options.projects ?? []) {
                const parts = project.folder.split('/');
                parts.pop();
                if (parts.join('/') !== path) {
                    continue;
                }
                const row = element('label', 'oc-folder-row');
                const radio = input(project.id, 'radio');
                radio.name = 'open-project-folder';
                radio.checked = options.current === project.id;
                function selectProject() {
                    selected = project;
                    chosen.value = project.name;
                    accept.disabled = false;
                }
                radio.addEventListener('change', selectProject);
                if (radio.checked) {
                    selectProject();
                }
                row.append(radio, icon('folder'), element('span', '', project.name));
                list.append(row);
            }
        } catch (error) {
            if (sequence === currentRequest) {
                accept.disabled = loading && !selected;
                await showError('Folder could not be opened', error);
            }
        }
    }

    const up = button('↑', function goUp() {
        navigate(relative.split('/').slice(0, -1).join('/'), true);
    });
    up.setAttribute('aria-label', 'Up one folder');
    const back = button('Back', function goBack() {
        navigate(history.pop() ?? '', false);
    });
    const toolbar = element('div', 'oc-library-toolbar');
    toolbar.append(back, up, location);
    dialog.body.append(toolbar, list);
    const accept = button('Select Folder', async function selectFolder() {
        const release = holdDialog(dialog);
        try {
            if (loading) {
                await options.openProject(selected.id);
            }
            result = {id: root.id, relative, name: hostPath(root.path, relative)};
            await dialog.close();
        } catch (error) {
            await showError('Project could not be opened', error);
            release();
        }
    }, 'oc-button oc-primary');
    dialog.footer.append(field('Folder', chosen), button('Cancel', dialog.close), accept);
    accept.disabled = true;
    await navigate(relative, false);
    if (parent && !parent.host.opened) {
        await dialog.close();
        return;
    }
    await dialog.showUntilClosed(list.querySelector('input:checked') ?? list.querySelector('button') ?? accept);
    return result;
}
