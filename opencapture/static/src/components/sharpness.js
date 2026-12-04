import {request} from '../api.js';
import {capturePath, progressText} from './acquisition.js';
import {button, element, field} from './controls.js';
import {createDialog, showError} from './dialog.js';

const stopSuffix = '/sharpness/stop';
const stopRequests = new Map();

function stopConfirmed(snapshot) {
    return snapshot.state === 'Finalized' && !snapshot.cleanup_required;
}

function clearSettledRequests(path, snapshot) {
    if (!stopConfirmed(snapshot)) {
        return;
    }

    for (const key of [path + '/sharpness', path + stopSuffix]) {
        if (sessionStorage.getItem(key) === snapshot.run_id) {
            sessionStorage.removeItem(key);
        }
    }
}

async function stopRun(path, runId, signal) {
    const url = path + '/' + encodeURIComponent(runId) + '/stop';
    const snapshot = await request(url, 'POST', {sharpness: true}, signal);

    if (snapshot?.run_id !== runId) {
        throw new Error('The capture host did not confirm the Sharpness stop.');
    }

    clearSettledRequests(path, snapshot);
    return snapshot;
}

function retryStop(path, runId) {
    const requestKey = path + '/' + runId;
    const inFlight = stopRequests.get(requestKey);

    if (inFlight) {
        return inFlight;
    }

    const pending = waitForStop(path, runId).finally(function forgetStop() {
        stopRequests.delete(requestKey);
    });
    stopRequests.set(requestKey, pending);
    return pending;
}

async function waitForStop(path, runId) {
    let reported = false;

    for (;;) {
        try {
            const signal = AbortSignal.timeout(10_000);
            const snapshot = await stopRun(path, runId, signal);

            if (stopConfirmed(snapshot)) {
                return snapshot;
            }
        } catch (error) {
            // A cleanup conflict needs an operator retry. Keep the stop
            // intent for reconnects, but let the dialog display the fault.
            if (error.status === 409) {
                throw error;
            }

            if (!reported) {
                console.warn('Retrying Sharpness Stop', error);
                reported = true;
            }
        }

        await new Promise(function retryAfterDelay(resolve) {
            setTimeout(resolve, 750);
        });
    }
}

export function resumeSharpnessStops() {
    for (let index = 0; index < sessionStorage.length; index++) {
        const key = sessionStorage.key(index);

        if (!/^\/api\/projects\/[^/]+\/capture\/sharpness\/stop$/.test(key)) {
            continue;
        }

        const runId = sessionStorage.getItem(key);
        const path = key.slice(0, -stopSuffix.length);

        if (runId) {
            void retryStop(path, runId).catch(function stopRetryFailed(error) {
                console.error('Sharpness Stop retry failed', error);
            });
        }
    }
}

export async function showSharpness(workspace, trigger) {
    const project = workspace.project;
    const path = capturePath(project);
    const submissionKey = path + '/sharpness';
    const stopKey = path + stopSuffix;
    const submitted = sessionStorage.getItem(submissionKey);
    const stoppedRunId = sessionStorage.getItem(stopKey);
    const current = stoppedRunId ? null : await request(path + '/current');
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

    let run = current?.sharpness;
    if (stoppedRunId) {
        run = {run_id: stoppedRunId, state: 'Waiting for confirmed stop'};
    } else if (submitted && run?.run_id !== submitted) {
        run = {
            run_id: submitted,
            state: 'Awaiting capture host'
        };
    }

    if (run) {
        clearSettledRequests(path, run);
    }

    if (run?.cameras?.length) {
        camera.value = run.cameras[0].slot;
    }
    camera.addEventListener('change', draw);

    let timer;
    let closing = false;
    let stopping = Boolean(stoppedRunId);
    const start = button('Start', startSequence);
    const stop = button('Stop', stopSequence);
    const close = button('Close', closeUtility);
    dialog.footer.append(start, stop, close);

    function draw() {
        const busy = run && (run.state !== 'Finalized' || run.cleanup_required);
        start.disabled = Boolean(closing || stopping || busy || !camera.value || !laser);
        stop.disabled = closing || stopping || !busy;
        stop.textContent = run?.cleanup_required ? 'Retry cleanup' : 'Stop';
        close.disabled = closing || stopping;
        camera.disabled = Boolean(busy || closing || stopping);
        if (busy && run.cameras?.length) {
            camera.value = run.cameras[0].slot;
        }

        state.textContent = run ? progressText(run) : 'Idle';
        if (stopping) {
            state.textContent = 'Waiting for confirmed stop';
        }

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

    async function readSubmission(token) {
        try {
            return await request(path + '/' + token);
        } catch (error) {
            if (error.status !== 404) {
                throw error;
            }

            const active = await restoreActive(null);
            if (!active || active.run_id === token) {
                throw error;
            }

            // Reserve the missing UUID before adopting another session.
            // A delayed Start for this submission must observe its stop.
            return stopRun(path, token);
        }
    }

    async function poll() {
        clearTimeout(timer);
        if (!run || closing || stopping) {
            return;
        }

        const token = run.run_id;
        try {
            const snapshot = await readSubmission(token);
            if (closing || stopping || run?.run_id !== token) {
                return;
            }
            if (snapshot?.run_id !== token || !Array.isArray(snapshot.cameras)) {
                throw new Error('The capture host returned an incomplete Sharpness status.');
            }

            clearSettledRequests(path, snapshot);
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
        try {
            sessionStorage.setItem(submissionKey, token);
            run = {
                run_id: token,
                state: 'Awaiting capture host'
            };
            preview.hidden = true;
            preview.removeAttribute('src');
            focus.textContent = '';
            draw();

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
            clearSettledRequests(path, snapshot);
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

    async function requestStop() {
        const token = run.run_id;
        const stopped = await stopRun(path, token);
        run = await restoreActive(stopped);
        if (run.run_id !== token) {
            run = await stopRun(path, run.run_id);
        }
    }

    async function stopSequence() {
        if (closing || stopping || !run) {
            return;
        }

        const runId = run.run_id;
        try {
            sessionStorage.setItem(stopKey, runId);
        } catch (error) {
            await showError('Sharpness Stop could not be recorded', error, stop);
            return;
        }

        await finishStop(retryStop(path, runId));
    }

    async function finishStop(pending) {
        clearTimeout(timer);
        stopping = true;
        draw();

        try {
            run = await pending;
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

    if (stoppedRunId) {
        void finishStop(retryStop(path, stoppedRunId));
    } else {
        await poll();
    }
}
