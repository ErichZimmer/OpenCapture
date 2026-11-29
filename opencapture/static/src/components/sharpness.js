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

    const laser = workspace.assignedLaser;
    const light = element('p', '', 'Illumination · ' + (laser?.name ?? 'Unassigned'));
    const state = element('output');
    const focus = element('p');
    const preview = element('img', 'oc-focus-preview');
    preview.hidden = true;
    preview.alt = 'Latest image from the focus sequence';
    dialog.body.append(field('Camera', camera), light, state, preview, focus);

    let run = current.sharpness;
    if (run?.cameras?.length) {
        camera.value = run.cameras[0].slot;
    }
    camera.addEventListener('change', draw);

    let timer;
    let closing = false;
    let stopping = false;
    const start = button('Start', startSequence);
    const stop = button('Stop', stopSequence);
    const close = button('Close', closeUtility);
    dialog.footer.append(start, stop, close);

    function draw() {
        const busy = run && (run.state !== 'Finalized' || run.cleanup_required);
        start.disabled = Boolean(closing || stopping || busy || !camera.value || !laser);
        stop.disabled = closing || stopping || !busy;
        close.disabled = closing || stopping;
        camera.disabled = Boolean(busy || closing);
        if (busy && run.cameras?.length) {
            camera.value = run.cameras[0].slot;
        }

        state.textContent = run ? progressText(run) : 'Idle';

        if (run?.cameras?.[0]?.slot !== camera.value) {
            preview.hidden = true;
            preview.removeAttribute('src');
            focus.textContent = '';
        } else if (run?.focus) {
            preview.src = 'data:image/png;base64,' + run.focus.png;
            preview.hidden = false;
            focus.textContent = 'Mean squared image gradient · ' + run.focus.score.toFixed(2);
        }
    }

    async function restoreActive(snapshot) {
        if (snapshot && snapshot.state !== 'Finalized') {
            return snapshot;
        }

        const current = await request(path + '/current');
        const active = current.sharpness;
        if (active && (active.state !== 'Finalized' || active.cleanup_required)) {
            return active;
        }

        return snapshot;
    }

    async function poll() {
        clearTimeout(timer);
        if (!run || closing || stopping) {
            return;
        }

        const token = run.run_id;
        try {
            const snapshot = await request(path + '/' + token);
            if (closing || stopping || run?.run_id !== token) {
                return;
            }
            if (snapshot?.run_id !== token || !Array.isArray(snapshot.cameras)) {
                throw new Error('The capture host returned an incomplete Sharpness status.');
            }

            const restored = await restoreActive(snapshot);
            if (closing || stopping || run?.run_id !== token) {
                return;
            }

            run = restored;
            draw();
            if (run.run_id !== token) {
                timer = setTimeout(poll, 0);
                return;
            }

            if (run.cameras.length) {
                try {
                    const latest = await request(path + '/' + token + '/focus');
                    if (!closing && !stopping && run?.run_id === token) {
                        run.focus = latest.focus;
                        draw();
                    }
                } catch (error) {
                    if (closing || stopping || run?.run_id !== token) {
                        return;
                    }

                    const retired = snapshot.state === 'Finalized' && error.status === 404;
                    if (!retired && run.cameras[0].slot === camera.value) {
                        preview.hidden = true;
                        focus.textContent = 'Preview unavailable · ' + error.message;
                    }
                }
            }
        } catch (error) {
            if (closing || stopping || run?.run_id !== token) {
                return;
            }

            state.textContent = error.status === 404 ? 'Awaiting capture host' : error.message;
            timer = setTimeout(poll, 300);
            return;
        }

        if (!closing && !stopping && run?.run_id === token && run.state !== 'Finalized') {
            timer = setTimeout(poll, 300);
        }
    }

    async function startSequence() {
        if (closing || stopping || start.disabled) {
            return;
        }

        const token = crypto.randomUUID();
        run = {
            run_id: token,
            state: 'Awaiting capture host'
        };
        preview.hidden = true;
        preview.removeAttribute('src');
        focus.textContent = '';
        draw();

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
            if (!closing && !stopping && run?.run_id === token && run.state !== 'Finalized') {
                run = snapshot;
                await poll();
            }
        } catch (error) {
            await poll();
            if (!closing && !stopping && (run?.run_id !== token || run.state !== 'Finalized')) {
                await showError('Sharpness could not start', error, start.disabled ? stop : start);
            }
        }
    }

    async function stopRun(token) {
        const snapshot = await request(path + '/' + token + '/stop', 'POST', {sharpness: true});
        if (snapshot?.run_id !== token) {
            throw new Error('The capture host did not confirm the Sharpness stop.');
        }

        return snapshot;
    }

    async function requestStop() {
        if (run.state === 'Awaiting capture host') {
            const submitted = run.run_id;
            try {
                const status = await request(path + '/' + submitted);
                if (status?.run_id !== submitted) {
                    throw new Error('The capture host did not confirm the submitted Sharpness ID.');
                }

                run = await restoreActive(status);
            } catch (error) {
                if (error.status !== 404) {
                    throw error;
                }
                // Stop reserves an unknown UUID against delayed admission.
            }
        }

        const token = run.run_id;
        const stopped = await stopRun(token);
        run = await restoreActive(stopped);
        if (run.run_id !== token) {
            run = await stopRun(run.run_id);
        }
    }

    async function stopSequence() {
        if (closing || stopping || !run) {
            return;
        }

        stopping = true;
        draw();
        try {
            await requestStop();
        } catch (error) {
            await showError('Sharpness stop could not be confirmed', error, stop);
        } finally {
            stopping = false;
            draw();
            await poll();
        }
    }

    async function closeUtility() {
        clearTimeout(timer);
        closing = true;
        draw();

        try {
            run = await restoreActive(run);
            if (run) {
                if (run.state !== 'Finalized' || run.cleanup_required) {
                    await requestStop();
                }

                if (run.state !== 'Finalized' || run.cleanup_required) {
                    draw();
                    state.textContent = 'Waiting for confirmed stop · ' + state.textContent;
                    timer = setTimeout(closeUtility, 350);
                    return;
                }

                await request(path + '/' + run.run_id + '/close', 'POST', {});
            }

            await dialog.close();
        } catch (error) {
            closing = false;
            draw();
            await showError('Sharpness could not close', error, close);
            await poll();
        }
    }

    draw();
    await dialog.show(start);
    await poll();
}
