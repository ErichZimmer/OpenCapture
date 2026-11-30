import {request} from '../api.js';
import {button, element, field, input} from './controls.js';
import {createDialog, showError} from './dialog.js';

export async function showCaptureReview(path, trigger) {
    const review = await request(path + '/review');
    const dialog = await createDialog('Review buffered capture', 'capture-review', trigger);
    dialog.host.configure({dismissible: false});

    const camera = document.createElement('select');
    for (const item of review.cameras) {
        const option = new Option(item.slot, item.slot);
        option.disabled = item.last_frame === 0;
        camera.add(option);
    }

    const first = review.cameras.find(function hasFrames(item) {
        return item.last_frame > 0;
    });
    camera.value = first.slot;

    const index = input(1, 'number');
    index.min = 1;
    index.step = 1;
    index.required = true;

    const role = document.createElement('select');
    for (const exposure of review.roles) {
        role.add(new Option(exposure, exposure));
    }

    const fields = element('div', 'oc-capture-review-fields');
    fields.append(field('Camera', camera), field(review.aligned ? 'Sample' : 'Frame', index));
    if (review.aligned && review.roles.length > 1) {
        fields.append(field('Exposure', role));
    }

    const preview = element('img', 'oc-focus-preview');
    preview.alt = 'Buffered camera frame';
    const message = element('output');
    message.setAttribute('aria-live', 'polite');
    dialog.body.append(fields, preview, message);

    const removed = new Set(review.removed_samples);
    let saveStarted = review.saving_started;
    const remove = button('Remove sample', toggleSample);
    const close = button('Close and save TIFFs', save, 'oc-button oc-primary');
    if (review.aligned) {
        dialog.footer.append(remove);
    }
    dialog.footer.append(close);

    function draw() {
        const selected = review.cameras[camera.selectedIndex];
        index.max = review.aligned ? review.samples : selected.last_frame;
        if (index.valueAsNumber > Number(index.max)) {
            index.value = index.max;
        }

        const sample = index.valueAsNumber;
        const excluded = removed.has(sample);
        remove.disabled = saveStarted || !index.validity.valid;
        remove.textContent = excluded ? 'Keep sample' : 'Remove sample';
        if (review.aligned) {
            const count = removed.size === 1 ? '1 sample' : removed.size + ' samples';
            message.textContent = count + ' marked for removal';
        } else {
            message.textContent = 'Incomplete capture. Verified frames keep their sample labels.';
        }

        preview.hidden = !index.validity.valid;
        if (!preview.hidden) {
            const order = review.aligned
                ? (sample - 1) * review.roles.length + role.selectedIndex + 1
                : sample;
            const url = path + '/review/' + camera.value + '/' + order;
            if (preview.getAttribute('src') !== url) {
                preview.alt = 'Buffered camera frame';
                preview.src = url;
            }
        }
    }

    function toggleSample() {
        const sample = index.valueAsNumber;
        if (removed.has(sample)) {
            removed.delete(sample);
        } else {
            removed.add(sample);
        }
        draw();
    }

    async function save() {
        const selection = Array.from(removed);
        dialog.body.inert = true;
        close.disabled = true;
        remove.disabled = true;
        close.textContent = 'Saving TIFFs…';
        try {
            await request(path + '/review/save', 'POST', {removed_samples: selection});
        } catch (error) {
            saveStarted = true;
            try {
                await showError('Buffered TIFFs could not be saved', error);
            } finally {
                dialog.body.inert = false;
                close.disabled = false;
                close.textContent = 'Retry save and close';
                close.focus({preventScroll: true});
            }
            return;
        }

        await dialog.close();
    }

    camera.addEventListener('change', draw);
    role.addEventListener('change', draw);
    index.addEventListener('input', draw);
    preview.addEventListener('error', function unavailableFrame() {
        preview.alt = 'Frame unavailable';
    });
    draw();
    await dialog.showUntilClosed(camera);
}
