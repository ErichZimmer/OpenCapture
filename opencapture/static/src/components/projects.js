import {button, element, field, input, select} from './controls.js';
import {chooseDirectory, hostPath} from './folders.js';
import {addSaveActions, createDialog, holdDialog, showError} from './dialog.js';

const commonTimeZones = [
    'UTC',
    'America/Chicago',
    'America/New_York',
    'America/Denver',
    'America/Los_Angeles',
    'America/Toronto',
    'America/Vancouver',
    'America/Mexico_City',
    'Europe/London',
    'Europe/Paris',
    'Europe/Berlin',
    'Asia/Kolkata',
    'Asia/Shanghai',
    'Asia/Singapore',
    'Asia/Tokyo',
    'Australia/Sydney',
    'Pacific/Auckland'
];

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

    const parentPath = input(root.path);
    if (creating) {
        const folder = element('div', 'oc-folder-field');
        parentPath.required = true;
        parentPath.addEventListener('input', updatePath);

        const browse = button(
            'Browse...',
            async function browseRoots() {
                if (dialog.body.inert || !dialog.host.opened) {
                    return;
                }

                const release = holdDialog(dialog);
                try {
                    const selected = await chooseDirectory('parent', dialog.host);
                    if (selected && dialog.host.opened) {
                        parentPath.value = selected;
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

        folder.append(field('Parent folder', parentPath), browse);
        properties.append(folder);
    }

    const pathRow = element('p', 'oc-path-row');
    pathRow.append(element('strong', '', 'Project path'), element('span'));

    function updatePath() {
        if (!creating) {
            pathRow.lastElementChild.textContent = root.projectPath;
            return;
        }

        const parent = parentPath.value;
        pathRow.lastElementChild.textContent = parent ? hostPath(hostPath(root.path, parent), name.value.trim()) : '';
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

    const selectedZone = project?.timeZone ?? 'America/Chicago';
    const browserZones = Intl.supportedValuesOf?.('timeZone') ?? [];
    const timeZones = new Set([...commonTimeZones, ...browserZones, selectedZone]);
    const zone = select(choices([...timeZones]), selectedZone, 'Time zone');

    const experimentId = input(project?.experimentId);
    const operator = input(project?.operator);
    const identityRow = element('div', 'oc-two-columns');
    identityRow.append(field('Experiment ID (optional)', experimentId), field('Operator (optional)', operator));

    properties.append(layoutRow, field('Time zone', zone), identityRow);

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

                if (!parentPath.value.trim()) {
                    throw new Error('Enter a parent folder or choose Browse.');
                }

                values.rootId = root.id;
                values.parent = parentPath.value;
            }

            await commit(values);
        },
        creating ? 'Project could not be created' : 'Project settings could not be saved'
    );

    await dialog.show(openNotes ? notes : name);
}
