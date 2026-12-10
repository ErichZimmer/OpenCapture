import {request} from '../api.js';
import {button, element} from './controls.js';
import {createDialog, showError} from './dialog.js';
import {showCaptureReview} from './capture-review.js';

export function capturePath(project) {
    return '/api/projects/' + encodeURIComponent(project.id) + '/capture';
}

export function progressText(run) {
    const state = run.outcome ?? run.state;
    if (run.samples === undefined) {
        return [state, ...(run.faults ?? [])].join(' · ');
    }

    const count = run.completed_samples + '/' + run.samples + ' samples';
    const status = run.device_status ?? '';
    const saved = run.cameras.reduce(
        function countSaved(total, camera) {
            return total + camera.saved;
        },
        0
    );

    let storage = saved + ' TIFFs saved';
    if (run.buffered_frames > 0) {
        storage = run.buffered_frames + ' frames in RAM';
    } else if (run.discarded_frames > 0) {
        storage = run.discarded_frames + ' frames discarded';
    }
    return [state, count, storage, status, ...run.faults, run.preview_error]
        .filter(Boolean).join(' · ');
}

export async function showPiv(trigger) {
    const dialog = await createDialog('PIV Images', 'piv', trigger);
    const form = document.querySelector('#sample-capture');
    const monitor = document.querySelector('#capture-monitor');
    const status = document.querySelector('.ws-status');
    const storage = form.parentElement;
    const viewer = monitor.parentElement;
    const header = status.parentElement;

    // Keep the bound controls and polling alive across window dismissals.
    function restoreWorkspace() {
        storage.append(form);
        viewer.append(monitor);
        header.append(status);
    }

    dialog.host.addEventListener('modal-closed', restoreWorkspace, {once: true});
    dialog.body.append(form, monitor);
    dialog.footer.append(status, button('Close', dialog.close));
    try {
        await dialog.show(form.elements.exposure);
    } catch (error) {
        restoreWorkspace();
        throw error;
    }
}

export function bindCapture(element, primary, saveAcquisition, refreshSavedImages) {
    const panel = element.querySelector('#capture-progress');
    const repairs = document.createElement('div');
    panel.after(repairs);
    const state = element.querySelector('#capture-state');
    const folder = element.querySelector('#capture-folder');
    const image = element.querySelector('#capture-image');
    const stop = element.querySelector('#capture-stop');
    const review = element.querySelector('#capture-review');
    let project;
    let active;
    let timer;
    let generation = 0;
    let stopError = '';

    function draw(run, requestingStop = false) {
        if (active?.run_id !== run?.run_id) {
            stopError = '';
        }

        panel.hidden = !run;
        active = run;
        const running = run && run.state !== 'Finalized';
        const needsCleanup = run?.cleanup_required || run?.report_pending;
        const draining = running && (run.stop_requested || run.state === 'Draining');
        const stopping = requestingStop || draining;

        stop.hidden = !running && !needsCleanup;
        stop.disabled = Boolean(stopping);
        stop.textContent = needsCleanup ? 'Retry cleanup' : 'Stop Capture';
        if (stopping) {
            stop.textContent = 'Stopping…';
        }

        primary.textContent = stop.hidden ? 'Start Capture' : stop.textContent;
        primary.title = stop.hidden
            ? 'Save project settings and start a finite capture with Save TIFFs selected'
            : stop.textContent;
        primary.disabled = stop.hidden ? Boolean(run?.review_pending) : stop.disabled;
        if (!run) {
            return;
        }

        state.textContent = [stopping && 'Stopping', progressText(run), stopError]
            .filter(Boolean).join(' · ');
        folder.textContent = run.output_directory ?? '';
        review.hidden = !run.review_pending || needsCleanup;
        image.hidden = !run.image_folder;
        if (run.image_folder) {
            const path = '/api/projects/' + encodeURIComponent(project.id) + '/file';
            image.href = path + '?view=1&folder=' + encodeURIComponent(run.image_folder);
        }
    }

    function drawRepairs(current, path) {
        repairs.replaceChildren();

        function addRetry(label, url, title) {
            const retry = button(
                label,
                async function retryCleanup() {
                    retry.disabled = true;
                    try {
                        await request(url, 'POST', {});
                        await restore();
                    } catch (error) {
                        retry.disabled = false;
                        await showError(title, error, retry);
                    }
                }
            );
            repairs.append(retry);
        }

        if (current.apply_cleanup_required) {
            addRetry(
                'Retry synchronizer cleanup',
                path + '/apply/cleanup',
                'Synchronizer cleanup remains pending'
            );
        }

        for (const report of current.pending_reports ?? []) {
            addRetry(
                'Retry cleanup · ' + report.output_directory,
                path + '/' + report.run_id + '/stop',
                'Run report cleanup failed'
            );
        }
    }

    async function resolveSubmission(path, token, current) {
        const url = path + '/' + token;
        try {
            return await request(url);
        } catch (error) {
            const competing = current && (current.state !== 'Finalized' || current.cleanup_required);
            if (error.status !== 404 || !competing) {
                throw error;
            }

            // Cancel the missing submission before adopting the other
            // run. A delayed Start POST must observe this cancellation.
            return await request(url + '/stop', 'POST', {});
        }
    }

    async function restore() {
        const version = generation;
        const path = capturePath(project);
        const token = sessionStorage.getItem(path);
        clearTimeout(timer);

        try {
            const latest = await request(path + '/current');
            if (version !== generation) {
                return;
            }

            drawRepairs(latest, path);
            let run = latest.run;
            if (token && run?.run_id !== token) {
                run = await resolveSubmission(path, token, latest.run);
                if (run?.run_id !== token) {
                    throw new Error('The capture host did not confirm the run ID.');
                }
            }

            if (version !== generation) {
                return;
            }

            if (token && run.state === 'Finalized') {
                sessionStorage.removeItem(path);
                if (latest.run?.run_id !== token && run.samples !== undefined) {
                    const current = await request(path + '/current');
                    if (version !== generation) {
                        return;
                    }

                    drawRepairs(current, path);
                    run = current.run ?? run;
                } else if (
                    latest.run
                    && (latest.run.state !== 'Finalized' || latest.run.cleanup_required)
                ) {
                    run = latest.run;
                }
            }

            draw(run);
            if (token && run?.run_id === token && run.outcome === 'failure' && run.state === 'Finalized') {
                await showError('Capture failed', run.faults.join('\n'), primary);
            }
            if (run && run.state !== 'Finalized') {
                timer = setTimeout(restore, 250);
            }
        } catch (error) {
            if (version === generation) {
                panel.hidden = false;
                const awaiting = token && error.status === 404;
                if (active) {
                    draw(active);
                }

                if (!awaiting) {
                    state.textContent = [active && state.textContent, error.message]
                        .filter(Boolean).join(' · ');
                }

                timer = setTimeout(restore, 500);
            }
        }
    }

    async function stopCapture(event) {
        if (stop.hidden || stop.disabled) {
            return;
        }

        const trigger = event.currentTarget;
        const token = active.run_id;
        const version = ++generation;
        clearTimeout(timer);
        stopError = '';
        draw(active, true);

        try {
            const run = await request(capturePath(project) + '/' + token + '/stop', 'POST', {});
            if (version !== generation) {
                return;
            }

            if (run?.run_id !== token) {
                throw new Error('The capture host did not confirm the run ID.');
            }

            draw(run);
            await restore();
        } catch (error) {
            if (version === generation) {
                stopError = error.message;
                draw(active);
                void restore();
                await showError('Capture stop could not be confirmed', error, trigger);
            }
        }
    }

    // A save or status poll can change the action or run before release.
    for (const control of [primary, stop]) {
        let pointerPress;
        let spacePress;

        function selectedAction() {
            return {
                action: control.textContent,
                runId: active?.run_id
            };
        }

        function matchesAction(press) {
            return press?.action === control.textContent && press.runId === active?.run_id;
        }

        control.addEventListener('pointerdown', function rememberPointer(event) {
            pointerPress = {
                ...selectedAction(),
                pointerId: event.pointerId
            };
        });

        control.addEventListener('keydown', function guardCaptureKey(event) {
            if (event.key === ' ' && !event.repeat) {
                spacePress = selectedAction();
            } else if (event.key === 'Enter' && event.repeat) {
                event.preventDefault();
            }
        });

        control.addEventListener('blur', function cancelSpace() {
            spacePress = null;
        });

        control.addEventListener('keyup', function checkSpaceRelease(event) {
            if (event.key !== ' ') {
                return;
            }

            const selected = spacePress;
            spacePress = null;
            if (!matchesAction(selected)) {
                event.preventDefault();
            }
        });

        control.addEventListener('click', function actOnCapture(event) {
            if (event.detail > 0 || event.pointerType) {
                const selected = pointerPress;
                pointerPress = null;
                if (
                    !matchesAction(selected)
                    || (event.pointerId !== undefined && event.pointerId !== selected.pointerId)
                ) {
                    return;
                }
            }

            if (!stop.hidden) {
                return stopCapture(event);
            }

            // Keyboard activation can stop a run but must never start one.
            if (control === primary && event.detail === 1 && !primary.disabled) {
                return saveAcquisition(primary);
            }
        });
    }

    review.addEventListener('click', async function openReview() {
        const version = generation;
        const path = capturePath(project) + '/' + active.run_id;
        review.disabled = true;
        try {
            await showCaptureReview(path, review);
            if (version === generation) {
                await refreshSavedImages();
                await restore();
            }
        } catch (error) {
            await showError('Buffered capture could not be opened', error, review);
        } finally {
            review.disabled = false;
        }
    });

    return {
        select: function selectProject(next) {
            generation++;
            project = next;
            repairs.replaceChildren();
            if (!next) {
                clearTimeout(timer);
                draw(null);
                return;
            }

            const token = sessionStorage.getItem(capturePath(next));
            draw(token ? {run_id: token, state: 'Awaiting capture host'} : null);
            // On reload the remembered UUID may belong to a delayed POST.
            primary.disabled = true;
            stop.disabled = Boolean(token);
            void restore();
        },
        start: async function startCapture(next, startMode) {
            generation++;
            const version = generation;
            const path = capturePath(next);
            const token = crypto.randomUUID();
            sessionStorage.setItem(path, token);
            draw({run_id: token, state: 'Awaiting capture host'});

            try {
                const run = await request(
                    capturePath(next) + '/' + token,
                    'POST',
                    {
                        revision: next.revision,
                        start: startMode
                    }
                );
                if (run?.run_id !== token) {
                    throw new Error('The capture host did not confirm the run ID.');
                }
            } catch (error) {
                const rejected = !error.cause && [404, 409, 422].includes(error.status);
                if (rejected && sessionStorage.getItem(path) === token) {
                    sessionStorage.removeItem(path);
                }
                throw error;
            } finally {
                if (generation === version) {
                    await restore();
                }
            }
        }
    };
}

export async function showApply(project, start, trigger) {
    const result = await request(
        capturePath(project) + '/apply',
        'POST',
        {
            revision: project.revision,
            start
        }
    );
    const title = result.ready ? 'Synchronizer settings' : 'Project saved. Send failed.';
    const dialog = await createDialog(title, 'message', trigger);
    const ready = result.source === 'simulated'
        ? 'Simulated sequence ready'
        : 'Timing sent to synchronizer';
    dialog.body.append(element('p', 'oc-message', result.ready ? ready : result.error));

    if (result.illumination) {
        dialog.body.append(element('p', 'oc-message', result.illumination));
    }

    const lines = [];
    for (const row of result.commands) {
        if (row.warning) {
            dialog.body.append(element('p', 'oc-message', row.warning));
        }

        lines.push(row.request ?? row.command);

        for (const raw of row.raw) {
            lines.push('← ' + raw);
        }

        if (row.error) {
            lines.push(row.error);
        }
        lines.push('');
    }

    if (lines.length) {
        dialog.body.append(element('pre', 'oc-command-log', lines.join('\n')));
    }

    const close = button('Close', dialog.close);
    if (result.cleanup_required) {
        const retry = button('Retry cleanup', async function retryApplyCleanup() {
            retry.disabled = true;
            try {
                await request(capturePath(project) + '/apply/cleanup', 'POST', {});
                await dialog.close();
            } catch (error) {
                retry.disabled = false;
                await showError('Synchronizer cleanup remains pending', error, retry);
            }
        });
        dialog.footer.append(retry);
    }
    dialog.footer.append(close);
    await dialog.show(close);
    return result.ready;
}
