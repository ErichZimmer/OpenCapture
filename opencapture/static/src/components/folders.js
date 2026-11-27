import {request} from '../api.js';
import {button, element, field, icon, input} from './controls.js';
import {createDialog, holdDialog, showError} from './dialog.js';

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

export async function chooseParentFolder(root, initial, trigger, owner) {
    const dialog = await createDialog('Choose Parent Folder', 'library', trigger);
    if (!owner.opened) {
        dialog.host.remove();
        return;
    }
    dialog.host.querySelector('.oc-dialog-title').prepend(icon('folder'));
    const address = input(initial);
    address.setAttribute('aria-label', 'Folder location');
    address.classList.add('oc-library-location');
    const list = element('div', 'oc-folder-list');
    const history = [];
    let current;
    let result;
    let sequence = 0;
    let activePicker;

    function dismissNative(attempt = activePicker) {
        if (!attempt) {
            return;
        }
        attempt.cancelled = true;
        if (attempt.id) {
            const url = '/api/folders/pick/' + encodeURIComponent(attempt.id);
            attempt.id = null;
            // A tab can be closing while the capture host still owns the native window.
            fetch(url, {method: 'DELETE', keepalive: true}).catch(function hostDisconnected() {});
        }
    }

    async function navigate(path, direction = 'forward') {
        dismissNative();
        const requestNumber = ++sequence;
        accept.disabled = true;
        try {
            const data = await request('/api/folders/browse', 'POST', {path, initial: direction === 'initial'});
            if (requestNumber !== sequence || !dialog.host.isConnected) {
                return;
            }
            if (direction === 'back') {
                history.pop();
            } else if (current && current.path !== data.path) {
                history.push(current.path);
            }
            current = data;
            address.value = data.path ?? '';
            address.placeholder = 'This PC';
            back.disabled = !history.length;
            up.disabled = data.path === null;
            list.replaceChildren(element('h3', '', 'Name'));
            for (const name of data.folders) {
                const row = button(name, function enterFolder() {
                    navigate(data.path ? hostPath(data.path, name) : name);
                }, 'oc-folder-row oc-directory-row');
                row.prepend(icon('folder'));
                list.append(row);
            }
            accept.disabled = !data.path;
            return data;
        } catch (error) {
            if (requestNumber === sequence && dialog.host.isConnected) {
                address.value = current?.path ?? '';
                accept.disabled = !current?.path;
                await showError('Folder could not be opened', error, address);
            }
        }
    }

    function enteredPath() {
        const typed = address.value;
        if (!typed) {
            return null;
        }
        return hostPath(current?.path ?? root.path, typed);
    }

    const back = button('Back', function goBack() {
        if (history.length) {
            navigate(history.at(-1), 'back');
        }
    });
    const up = button('↑', function goUp() {
        if (current) {
            navigate(current.parent);
        }
    });
    back.disabled = up.disabled = true;
    up.setAttribute('aria-label', 'Up one folder');
    const go = button('Go', function openAddress() {
        navigate(enteredPath());
    });
    address.addEventListener('keydown', function submitAddress(event) {
        if (event.key === 'Enter') {
            event.preventDefault();
            navigate(enteredPath());
        }
    });
    const toolbar = element('div', 'oc-library-toolbar');
    toolbar.append(back, up, address, go);
    const places = element('aside', 'oc-browser-side');
    for (const [label, destination, symbol] of [['This PC', null, 'monitor'], [root.name, root.path, 'folder']]) {
        const place = button(label, function openPlace() {
            navigate(destination);
        }, 'oc-place');
        place.prepend(icon(symbol));
        places.append(place);
    }
    const pane = element('div', 'oc-browser');
    pane.append(places, list);
    dialog.body.append(toolbar, pane);

    const desktop = button('Open File Explorer…', async function nativePicker() {
        desktop.disabled = true;
        const attempt = {cancelled: false, id: null};
        activePicker = attempt;
        try {
            const started = await request('/api/folders/pick', 'POST', {initial: current ? current.path ?? root.path : initial});
            attempt.id = started.id;
            while (!attempt.cancelled && dialog.host.opened) {
                const response = await request('/api/folders/pick/' + encodeURIComponent(attempt.id));
                if (!response.pending) {
                    attempt.id = null;
                    if (response.path && !attempt.cancelled && dialog.host.opened) {
                        result = response.path;
                        await dialog.close();
                    }
                    break;
                }
                await new Promise(function waitForSelection(resolve) {
                    window.setTimeout(resolve, 220);
                });
            }
        } catch (error) {
            if (!attempt.cancelled && dialog.host.opened) {
                await showError('Desktop folder picker could not be opened', error, desktop);
            }
        } finally {
            dismissNative(attempt);
            activePicker = null;
            desktop.disabled = false;
        }
    });
    if (root.path.startsWith('/')) {
        desktop.textContent = 'Open System Picker…';
    }
    const accept = button('Select Folder', async function selectDirectory() {
        let directory = current;
        if (address.value !== (current?.path ?? '')) {
            directory = await navigate(enteredPath());
        }
        if (directory?.path && dialog.host.opened) {
            result = directory.path;
            await dialog.close();
        }
    }, 'oc-button oc-primary');
    accept.disabled = true;
    dialog.footer.append(desktop, button('Cancel', dialog.close), accept);
    function closeWithEditor() {
        dialog.close();
    }
    function endDesktopPicker() {
        dismissNative();
    }
    owner.addEventListener('modal-closed', closeWithEditor);
    window.addEventListener('pagehide', endDesktopPicker);
    try {
        const closed = dialog.showUntilClosed(address);
        void navigate(initial, 'initial');
        await closed;
        return result;
    } finally {
        sequence++;
        dismissNative();
        owner.removeEventListener('modal-closed', closeWithEditor);
        window.removeEventListener('pagehide', endDesktopPicker);
    }
}

export async function showHostProjectList(library, currentId, openProject, trigger) {
    const {root, projects} = library;
    const dialog = await createDialog('Load Project', 'library', trigger);
    const location = element('span', 'oc-library-location');
    const list = element('div', 'oc-folder-list');
    const chosen = input('');
    chosen.readOnly = true;
    const history = [];
    const current = projects.find(function isCurrent(project) {
        return project.id === currentId;
    });
    let relative = current?.folder?.split('/').slice(0, -1).join('/') ?? '';
    let selected;
    let currentRequest = 0;

    function addProject(project) {
        const row = element('label', 'oc-folder-row');
        const radio = input(project.id, 'radio');
        radio.name = 'open-project-folder';
        radio.setAttribute('aria-label', project.name);
        radio.checked = currentId === project.id;
        function selectProject() {
            selected = project;
            chosen.value = project.projectPath ?? project.name;
            accept.disabled = false;
        }
        radio.addEventListener('change', selectProject);
        if (radio.checked) {
            selectProject();
        }
        row.append(radio, icon('folder'), element('span', '', project.name));
        if (project.projectPath) {
            row.append(element('small', 'oc-project-location', project.projectPath));
        }
        list.append(row);
    }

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
            chosen.value = '';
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
            for (const project of projects) {
                if (project.folder?.split('/').slice(0, -1).join('/') === path) {
                    addProject(project);
                }
            }
            if (!path) {
                const elsewhere = projects.filter(function hasHostPath(project) {
                    return Boolean(project.projectPath);
                });
                if (elsewhere.length) {
                    list.append(element('h3', '', 'Other locations'));
                    elsewhere.forEach(addProject);
                }
            }
        } catch (error) {
            if (sequence === currentRequest) {
                accept.disabled = !selected;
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
            await openProject(selected.id);
            await dialog.close();
        } catch (error) {
            await showError('Project could not be opened', error);
            release();
        }
    }, 'oc-button oc-primary');
    dialog.footer.append(field('Folder', chosen), button('Cancel', dialog.close), accept);
    accept.disabled = true;
    await navigate(relative, false);
    await dialog.showUntilClosed(list.querySelector('input:checked') ?? list.querySelector('button') ?? accept);
}
