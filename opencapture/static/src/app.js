import {createProject, listProjects, readProject, saveProjectSection} from './api.js';
import {mountWorkspace} from './components/workspace.js';
import {showCameras, showSynchronizer} from './components/assignments.js';
import {button, element} from './components/controls.js';
import {createDialog, showError} from './components/dialog.js';
import {showProjectEditor, showProjectList} from './components/projects.js';
import {showProfiles} from './components/profiles.js';
import {showPreviewResult} from './components/preview-result.js';
import {showCalibration} from './components/calibration.js';

let library;
let snapshot;
let opening = false;
const workspaceElement = document.querySelector('#workspace');
workspaceElement.inert = true;
const render = mountWorkspace(workspaceElement, {open: openDialog});

function displayProject(workspace) {
    render(workspace);
    snapshot = workspace;

    const url = new URL(window.location.href);
    url.searchParams.set('project', workspace.project.id);
    history.replaceState(null, '', url);
    document.title = `${workspace.project.name} · OpenCapture`;
}

async function selectProject(id) {
    const workspace = await readProject(id);
    displayProject(workspace);
}

async function showAbout(trigger) {
    const dialog = await createDialog('About OpenCapture', 'message', trigger);
    const description = 'OpenCapture is the acquisition workspace for OpenPIV. '
        + 'This prototype saves project settings and assignments on the capture host and displays a sample device inventory.';
    dialog.body.append(element('p', 'oc-message', description));
    const close = button('Close', dialog.close, 'oc-button oc-primary');
    dialog.footer.append(close);
    await dialog.show(close);
}

async function openDialog(name, trigger, summary) {
    if (opening) {
        return;
    }

    opening = true;
    try {
        if (name === 'about') {
            await showAbout(trigger);
            return;
        }
        if (name === 'sample-result') {
            await showPreviewResult(summary, trigger);
            return;
        }
        if (name === 'load' || name === 'create' || !library) {
            library = await listProjects();
        }
        if (name === 'load') {
            await showProjectList(library, snapshot?.project.id, selectProject, trigger);
            return;
        }
        if (name === 'create') {
            const creationId = crypto.randomUUID();
            await showProjectEditor(
                null,
                library.root,
                async function create(properties) {
                    const request = {
                        ...properties,
                        creationId
                    };
                    const saved = await createProject(request);
                    displayProject(saved);
                },
                trigger
            );
            return;
        }
        if (!snapshot) {
            throw new Error('Open a project from the Projects menu first.');
        }

        const current = await readProject(snapshot.project.id);
        if (current.project.revision !== snapshot.project.revision) {
            displayProject(current);
        }

        async function save(section, draft) {
            const saved = await saveProjectSection(current.project, section, draft);
            displayProject(saved);
        }

        if (name === 'settings' || name === 'notes') {
            await showProjectEditor(
                current.project,
                library.root,
                async function saveSettings(settings) {
                    await save('settings', settings);
                },
                trigger,
                name === 'notes'
            );
        } else if (name === 'calibration') {
            await showCalibration(current.project.id, trigger, document.querySelector('#preview-camera').value);
        } else if (name === 'cameras') {
            await showCameras(current, save, trigger);
        } else if (name === 'synchronizer') {
            await showSynchronizer(current, save, trigger);
        } else if (name.endsWith('-profiles')) {
            await showProfiles(name, current, trigger);
        }
    } catch (error) {
        await showError('Window could not be opened', error, trigger);
    } finally {
        opening = false;
    }
}

async function start() {
    library = await listProjects();
    const requested = new URL(window.location.href).searchParams.get('project');
    await selectProject(requested ?? library.defaultId);
}

start().catch(
    async function startupFailed(error) {
        render(null);
        await showError('Project could not be opened', error);
    }
).finally(
    function enableProjectMenus() {
        workspaceElement.inert = false;
    }
);
