import {request} from '../api.js';
import {capturePath, progressText} from './acquisition.js';
import {button, element, field} from './controls.js';
import {createDialog, showError} from './dialog.js';

export async function showSharpness(workspace, trigger) {
    const project = workspace.project;
    const path = capturePath(project);
    const current = await request(path + '/current');
    const dialog = await createDialog('Sharpness', 'sharpness', trigger);
    dialog.host.configure({dismissible: false});

    const camera = document.createElement('select');
    for (const assignment of project.cameras) {
        camera.add(new Option(assignment.slot, assignment.slot));
    }

    const laser = workspace.opensync.laserProfiles.find(
        function selectedLight(profile) {
            return profile.id === project.synchronizer.laserProfileId;
        }
    );
    const light = element('p', '', 'Illumination · ' + (laser?.name ?? 'Unassigned'));
    const state = element('output');
    const focus = element('p');
    const preview = element('img', 'oc-focus-preview');
    preview.hidden = true;
    preview.alt = 'Latest image from the focus sequence';
    dialog.body.append(field('Camera', camera), light, state, preview, focus);

    let run = current.sharpness;
    let timer;
    let closing = false;
    const start = button('Start', startSequence);
    const stop = button('Stop', stopSequence);
    const close = button('Close', closeUtility);
    dialog.footer.append(start, stop, close);

    function draw() {
        const busy = run && (run.state !== 'Finalized' || run.cleanup_required);
        start.disabled = busy || !camera.value || !laser;
        stop.disabled = !busy;
        camera.disabled = Boolean(busy);
        if (busy && run.cameras?.length) {
            camera.value = run.cameras[0].slot;
        }
        state.textContent = run?.cameras ? progressText(run) : (run?.state ?? 'Idle');
        if (run?.focus) {
            preview.src = 'data:image/png;base64,' + run.focus.png;
            preview.hidden = false;
            focus.textContent = 'Mean squared image gradient · ' + run.focus.score.toFixed(2);
        }
    }

    async function poll() {
        clearTimeout(timer);
        if (!run || closing) {
            return;
        }

        try {
            const token = run.run_id;
            const snapshot = await request(path + '/' + token);
            if (snapshot?.run_id !== token || !Array.isArray(snapshot.cameras)) {
                throw new Error('The capture host returned an incomplete Sharpness status.');
            }
            run = snapshot;
        } catch (error) {
            if (error.status === 404) {
                run = null;
                draw();
                return;
            }
            state.textContent = error.message;
        }

        if (!closing && run.cameras) {
            draw();
            try {
                const latest = await request(path + '/' + run.run_id + '/focus');
                run.focus = latest.focus;
                draw();
            } catch (error) {
                focus.textContent = error.message;
            }
        }

        if (!closing && run.state !== 'Finalized') {
            timer = setTimeout(poll, 300);
        }
    }

    async function startSequence() {
        start.disabled = true;
        close.disabled = true;
        const token = crypto.randomUUID();
        try {
            const snapshot = await request(
                path + '/' + token,
                'POST',
                {
                    revision: project.revision,
                    focus_camera: camera.value
                }
            );
            if (snapshot?.run_id !== token) {
                throw new Error('The capture host did not confirm the Sharpness run ID.');
            }

            run = snapshot;
            await poll();
        } catch (error) {
            run = {
                run_id: token,
                state: 'Awaiting capture host'
            };

            draw();
            await poll();
            await showError('Sharpness could not start', error, start);
        } finally {
            close.disabled = false;
        }
    }

    async function stopSequence() {
        try {
            run = await request(path + '/' + run.run_id + '/stop', 'POST', {});
            await poll();
        } catch (error) {
            await showError('Sharpness stop could not be confirmed', error, stop);
        }
    }

    async function closeUtility() {
        clearTimeout(timer);
        closing = true;
        close.disabled = true;
        try {
            if (run) {
                if (run.state !== 'Finalized' || run.cleanup_required) {
                    run = await request(path + '/' + run.run_id + '/stop', 'POST', {});
                }

                if (run.state !== 'Finalized' || run.cleanup_required) {
                    draw();
                    state.textContent = 'Waiting for confirmed stop · ' + progressText(run);
                    timer = setTimeout(closeUtility, 350);
                    return;
                }

                await request(path + '/' + run.run_id + '/close', 'POST', {});
            }

            await dialog.close();
        } catch (error) {
            closing = false;
            close.disabled = false;
            await showError('Sharpness could not close', error, close);
            await poll();
        }
    }

    draw();
    await dialog.show(start);
    await poll();
}
