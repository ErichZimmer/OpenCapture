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

export function bindCapture(element, start, refreshSavedImages) {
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

    function draw(run) {
        panel.hidden = !run;
        active = run;
        const needsCleanup = run?.cleanup_required || run?.report_pending;
        start.disabled = Boolean(
            run && (run.state !== 'Finalized' || run.cleanup_required || run.review_pending)
        );
        if (!run) {
            return;
        }

        state.textContent = progressText(run);
        folder.textContent = run.output_directory ?? '';
        stop.hidden = run.state === 'Finalized' && !needsCleanup;
        stop.disabled = false;
        stop.textContent = needsCleanup ? 'Retry cleanup' : 'Stop Capture';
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
            if (run && run.state !== 'Finalized') {
                timer = setTimeout(restore, 250);
            }
        } catch (error) {
            if (version === generation) {
                panel.hidden = false;
                const awaiting = token && error.status === 404;
                state.textContent = awaiting ? 'Awaiting capture host' : error.message;
                if (awaiting && active?.run_id === token) {
                    stop.disabled = false;
                }
                timer = setTimeout(restore, 500);
            }
        }
    }

    stop.addEventListener(
        'click',
        async function stopCapture() {
            if (!active) {
                return;
            }

            const token = active.run_id;
            const version = ++generation;
            clearTimeout(timer);
            try {
                await request(capturePath(project) + '/' + token + '/stop', 'POST', {});
                if (version === generation) {
                    await restore();
                }
            } catch (error) {
                if (version === generation) {
                    void restore();
                    await showError('Capture stop could not be confirmed', error, stop);
                }
            }
        }
    );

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
            const token = sessionStorage.getItem(capturePath(next));
            draw(token ? {run_id: token, state: 'Awaiting capture host'} : null);
            // On reload the remembered UUID may belong to a delayed POST.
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
        : 'Synchronizer accepted the settings';
    dialog.body.append(element('p', 'oc-message', result.ready ? ready : result.error));

    if (result.illumination) {
        dialog.body.append(element('p', 'oc-message', result.illumination));
    }

    const lines = [];
    for (const row of result.commands) {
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
