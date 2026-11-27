import {button, element, field, icon, input, select} from './controls.js';
import {chooseHostLocation, hostPath} from './folders.js';
import {addSaveActions, createDialog, holdDialog, showError} from './dialog.js';

function choices(values) {
    return values.map(
        function namedChoice(value) {
            return {
                id: value,
                name: value
            };
        }
    );
}

function addTabs(parent, properties, notes, openNotes) {
    const bar = element('div', 'oc-tabs');
    bar.setAttribute('role', 'tablist');
    bar.setAttribute('aria-label', 'Project information');
    const panels = [properties, notes];
    const tabs = [];

    function activate(index) {
        for (const [position, tab] of tabs.entries()) {
            const active = position === index;
            tab.setAttribute('aria-selected', String(active));
            tab.tabIndex = active ? 0 : -1;
            panels[position].hidden = !active;
        }
    }

    for (const [index, label] of ['Properties', 'Notes'].entries()) {
        const tab = button(
            label,
            function chooseTab() {
                activate(index);
            },
            'oc-tab'
        );
        tab.id = `project-tab-${index}`;
        tab.setAttribute('role', 'tab');
        const panel = panels[index];
        panel.id = `project-panel-${index}`;
        panel.setAttribute('role', 'tabpanel');
        panel.setAttribute('aria-labelledby', tab.id);
        tab.setAttribute('aria-controls', panel.id);

        tab.addEventListener(
            'keydown',
            function navigateTabs(event) {
                const targets = {
                    ArrowLeft: 1 - index,
                    ArrowRight: 1 - index,
                    Home: 0,
                    End: 1
                };
                const target = targets[event.key];
                if (target === undefined) {
                    return;
                }

                event.preventDefault();
                activate(target);
                tabs[target].focus();
            }
        );
        tabs.push(tab);
        bar.append(tab);
    }

    activate(openNotes ? 1 : 0);
    parent.append(bar, ...panels);
}

async function chooseRoot(root, parent) {
    const chooser = await createDialog('Choose Parent Folder', 'message');
    if (!parent.host.isConnected || !parent.host.opened) {
        await chooser.close();
        return;
    }

    const location = element('label', 'oc-folder-row');
    const radio = input(root.id, 'radio');
    radio.name = 'capture-host-root';
    radio.checked = true;
    const icon = element('span', 'oc-folder-icon');
    icon.setAttribute('aria-hidden', 'true');
    location.append(radio, icon, element('span', '', root.name));
    chooser.body.append(element('p', 'oc-context-note', 'Available on the capture host'), location);

    let selected;
    const selectRoot = button(
        'Select Folder',
        async function acceptRoot() {
            if (radio.checked) {
                selected = root;
                await chooser.close();
            }
        },
        'oc-button oc-primary'
    );
    chooser.footer.append(button('Cancel', chooser.close), selectRoot);
    parent.host.addEventListener('modal-closed', chooser.close, {once: true});
    try {
        await chooser.showUntilClosed(radio);
    } finally {
        parent.host.removeEventListener('modal-closed', chooser.close);
    }

    return selected;
}

export async function showProjectEditor(project, root, commit, trigger, openNotes = false) {
    const creating = !project;
    const heading = creating ? 'Create Project' : 'Project Settings';
    const dialog = await createDialog(heading, 'project', trigger);
    const properties = element('div', 'oc-project-fields');
    const notesPanel = element('div', 'oc-project-notes');
    const name = input(project?.name);
    name.maxLength = 120;
    name.required = true;
    name.placeholder = 'Jet experiment';
    properties.append(field('Project name', name));

    let parentRoot = root;
    if (creating) {
        const folder = element('div', 'oc-folder-field');
        const path = input(root.path ?? root.name);
        path.readOnly = true;
        const browse = button(
            'Browse...',
            async function browseRoots() {
                if (dialog.body.inert || !dialog.host.opened) {
                    return;
                }

                const release = holdDialog(dialog);
                try {
                    const selected = root.path
                        ? await chooseHostLocation(root, dialog, {initial: parentRoot.relative ?? ''})
                        : await chooseRoot(root, dialog);
                    if (selected) {
                        parentRoot = selected;
                        path.value = selected.name;
                        updatePath();
                    }
                } catch (error) {
                    if (dialog.host.opened) {
                        await showError('Parent folder could not be opened', error);
                    }
                } finally {
                    if (dialog.host.opened) {
                        release();
                        browse.focus({preventScroll: true});
                    }
                }
            }
        );
        folder.append(field('Parent folder', path), browse);
        properties.append(folder);
    }

    const pathRow = element('p', 'oc-path-row');
    const pathValue = creating ? `${root.name} / assigned on creation` : `${root.name} / ${project.id}`;
    pathRow.append(element('strong', '', 'Project path'), element('span', '', pathValue));
    function updatePath() {
        if (!root.path) {
            return;
        }
        const base = parentRoot.relative ? parentRoot.relative + '/' : '';
        pathRow.lastElementChild.textContent = creating
            ? hostPath(root.path, base + name.value.trim())
            : root.projectPath;
    }
    name.addEventListener('input', updatePath);
    updatePath();
    properties.append(pathRow);

    const type = select(choices(['Planar', 'Stereo']), project?.projectType ?? 'Planar', 'Project type');
    const layout = select(
        choices(['Single folder', 'Per camera']),
        project?.imageLayout ?? 'Single folder',
        'Image layout'
    );
    layout.disabled = !creating;

    const layoutRow = element('div', 'oc-two-columns');
    layoutRow.append(field('Project type', type), field('Image layout', layout));

    const zone = input(project?.timeZone ?? 'America/Chicago');
    zone.setAttribute('list', 'capture-time-zones');
    const zones = element('datalist');
    zones.id = 'capture-time-zones';
    for (const value of ['UTC', 'America/Chicago', 'America/New_York', 'America/Los_Angeles', 'Europe/London', 'Asia/Tokyo']) {
        const option = element('option');
        option.value = value;
        zones.append(option);
    }

    const experimentId = input(project?.experimentId);
    const operator = input(project?.operator);
    const identityRow = element('div', 'oc-two-columns');
    identityRow.append(field('Experiment ID (optional)', experimentId), field('Operator (optional)', operator));
    properties.append(layoutRow, field('Time zone', zone), zones, identityRow);

    const notes = document.createElement('textarea');
    notes.rows = 11;
    notes.value = project?.notes ?? '';
    notesPanel.append(field('Project notes', notes));
    addTabs(dialog.body, properties, notesPanel, openNotes);
    addSaveActions(
        dialog,
        creating ? 'Create Project' : 'Save Changes',
        async function saveProperties() {
            const values = {
                name: name.value,
                projectType: type.value,
                timeZone: zone.value,
                experimentId: experimentId.value,
                operator: operator.value,
                notes: notes.value
            };
            if (creating) {
                values.imageLayout = layout.value;
                values.rootId = parentRoot.id;
                if (parentRoot.relative) {
                    values.parent = parentRoot.relative;
                }
            }

            await commit(values);
        },
        creating ? 'Project could not be created' : 'Project settings could not be saved'
    );
    await dialog.show(openNotes ? notes : name);
}

export async function showProjectList(library, currentId, openProject, trigger) {
    if (library.root.path) {
        const current = library.projects.find(function selected(project) {
            return project.id === currentId;
        });
        const initial = current?.folder.split('/').slice(0, -1).join('/') ?? '';
        await chooseHostLocation(library.root, null, {projects: library.projects, current: currentId, initial, openProject, trigger});
        return;
    }
    const dialog = await createDialog('Load Project', 'library', trigger);
    dialog.host.querySelector('.oc-dialog-title').prepend(icon('folder'));
    const toolbar = element('div', 'oc-library-toolbar');
    const breadcrumb = element('div', 'oc-library-location');
    const locationName = element('span');
    breadcrumb.append(element('span', 'oc-folder-icon'), locationName);
    const pane = element('div', 'oc-browser');
    const nav = element('aside', 'oc-browser-side');
    const list = element('div', 'oc-folder-list');
    list.append(element('h3', '', 'Name'));
    const projects = element('div');
    let selected = null;
    const folder = input('');
    folder.readOnly = true;
    let atProjects = true;
    const history = [];

    function navigate(next) {
        if (next !== atProjects) {
            history.push(atProjects);
            atProjects = next;
            drawLocation();
        }
    }

    function openProjects() {
        navigate(true);
    }

    function openHost() {
        navigate(false);
    }

    const back = button(
        'Back',
        function previousLocation() {
            if (history.length) {
                atProjects = history.pop();
                drawLocation();
            }
        }
    );
    back.prepend(icon('back'));
    const up = button('', openHost);
    up.setAttribute('aria-label', 'Up one folder');
    up.append(icon('up'));
    toolbar.append(back, up, breadcrumb);

    for (const [label, symbol, action] of [
        ['Home', 'home', openProjects],
        ['Desktop', 'monitor', null],
        ['Documents', 'file', null],
        ['This PC', 'monitor', openHost]
    ]) {
        const place = element('button', 'oc-place', label);
        place.type = 'button';
        place.prepend(icon(symbol));
        if (action) {
            place.addEventListener('click', action);
        } else {
            place.disabled = true;
            place.title = 'Outside the configured capture-host project root';
        }
        nav.append(place);
    }
    const rootFolder = button(library.root.name, openProjects, 'oc-folder-row oc-root-folder');
    rootFolder.prepend(element('span', 'oc-folder-icon'));
    list.append(rootFolder, projects);

    for (const project of library.projects) {
        const row = element('label', 'oc-folder-row');
        const radio = document.createElement('input');
        radio.type = 'radio';
        radio.name = 'open-project-folder';
        radio.value = project.id;
        radio.checked = project.id === currentId;
        if (radio.checked) {
            selected = project.id;
            folder.value = project.name;
        }
        radio.addEventListener(
            'change',
            function chooseFolder() {
                selected = project.id;
                drawLocation();
            }
        );

        const icon = element('span', 'oc-folder-icon');
        icon.setAttribute('aria-hidden', 'true');
        row.append(radio, icon, element('span', '', project.name));
        projects.append(row);
    }

    pane.append(nav, list);
    dialog.body.append(toolbar, pane);
    dialog.footer.append(field('Folder', folder));
    addSaveActions(
        dialog,
        'Select Folder',
        async function loadSelected() {
            if (!selected) {
                throw new Error('Select a project folder.');
            }
            await openProject(selected);
        },
        'Project could not be opened'
    );
    function drawLocation() {
        locationName.textContent = atProjects ? library.root.name : 'Capture host';
        projects.hidden = !atProjects;
        rootFolder.hidden = atProjects;
        back.disabled = !history.length;
        up.disabled = !atProjects;
        folder.value = atProjects ? projects.querySelector(':checked')?.parentElement.textContent ?? '' : '';
        dialog.footer.querySelector('.oc-primary').disabled = !atProjects || !selected;
        nav.lastElementChild.setAttribute('aria-current', 'location');
    }

    drawLocation();
    await dialog.show(projects.querySelector('input:checked') ?? projects.querySelector('input') ?? rootFolder);
}
