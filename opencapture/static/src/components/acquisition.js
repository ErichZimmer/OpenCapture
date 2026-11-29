import {request} from '../api.js';
import {button, element} from './controls.js';
import {createDialog, showError} from './dialog.js';

export function capturePath(project) {
    return '/api/projects/' + encodeURIComponent(project.id) + '/capture';
}

export function progressText(run) {
    const count = run.completed_samples + '/' + run.samples + ' samples';
    const state = run.outcome ?? run.state;
    const status = run.device_status ?? '';
    const saved = run.cameras.reduce(
        function countSaved(total, camera) {
            return total + camera.saved;
        },
        0
    );

    return [state, count, saved + ' TIFFs saved', status, ...run.faults, run.preview_error]
        .filter(Boolean).join(' · ');
}

export function bindCapture(element) {
    const panel = element.querySelector('#capture-progress');
    const state = element.querySelector('#capture-state');
    const folder = element.querySelector('#capture-folder');
    const image = element.querySelector('#capture-image');
    const stop = element.querySelector('#capture-stop');
    const start = element.querySelector('#sample-result-button');
    let project;
    let active;
    let timer;
    let generation = 0;

    function draw(run) {
        panel.hidden = !run;
        active = run;
        start.disabled = Boolean(run && (run.state !== 'Finalized' || run.cleanup_required));
        if (!run) {
            return;
        }

        state.textContent = progressText(run);
        folder.textContent = run.output_directory ?? '';
        const pending = run.cleanup_required || run.report_pending;
        stop.hidden = run.state === 'Finalized' && !pending;
        stop.textContent = pending ? 'Retry cleanup' : 'Stop Capture';
        image.hidden = !run.image_folder;
        if (run.image_folder) {
            const path = '/api/projects/' + encodeURIComponent(project.id) + '/file';
            image.href = path + '?view=1&folder=' + encodeURIComponent(run.image_folder);
        }
    }

    async function restore() {
        const version = generation;
        clearTimeout(timer);
        try {
            const latest = await request(capturePath(project) + '/current');
            if (version !== generation) {
                return;
            }

            draw(latest.run);
            if (latest.run && latest.run.state !== 'Finalized') {
                timer = setTimeout(restore, 250);
            }
        } catch (error) {
            if (version === generation) {
                panel.hidden = false;
                state.textContent = error.message;
                timer = setTimeout(restore, 1500);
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
            try {
                await request(capturePath(project) + '/' + token + '/stop', 'POST', {});
                await restore();
            } catch (error) {
                await showError('Capture stop could not be confirmed', error, stop);
            }
        }
    );

    return {
        select: function selectProject(next) {
            generation++;
            project = next;
            draw(null);
            void restore();
        },
        start: async function startCapture(next, startMode) {
            generation++;
            const version = generation;
            start.disabled = true;
            const token = crypto.randomUUID();
            try {
                const run = await request(
                    capturePath(next) + '/' + token,
                    'POST',
                    {
                        revision: next.revision,
                        start: startMode
                    }
                );
                if (generation === version) {
                    draw(run);
                }
            } finally {
                await restore();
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
    const dialog = await createDialog('Applied OpenSync settings', 'message', trigger);
    const ready = result.source === 'simulated' ? 'Simulated sequence ready' : 'Verified ready';
    dialog.body.append(element('p', 'oc-message', result.ready ? ready : result.error));

    if (result.illumination) {
        dialog.body.append(element('p', 'oc-message', result.illumination));
    }

    const lines = [];
    for (const row of result.commands) {
        lines.push(row.command + ';:SYST:ERR?');
        if (row.requested !== undefined) {
            lines.push('Requested ' + row.requested);
        }

        for (const raw of row.raw) {
            lines.push('← ' + raw);
        }

        if (row.comparison) {
            const units = row.reply_unit ? ' (reply in ' + row.reply_unit + ')' : '';
            lines.push(row.comparison + units);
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
                await showError('OpenSync cleanup remains pending', error, retry);
            }
        });
        dialog.footer.append(retry);
    }
    dialog.footer.append(close);
    await dialog.show(close);
}
