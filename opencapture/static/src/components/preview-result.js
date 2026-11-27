import {button, element} from './controls.js';
import {createDialog} from './dialog.js';

export async function showPreviewResult(summary, trigger) {
    const dialog = await createDialog('Capture Preview', 'result', trigger);
    dialog.body.append(element('p', 'oc-message', 'Expected counts for this sample configuration. No hardware ran or files were written.'));
    const facts = [
        ['Acquisition Mode', summary.modeLabel],
        [summary.countLabel, summary.samples],
        ['Assigned cameras', summary.cameras.join(', ') || 'None'],
        ['Expected frames per camera', summary.framesPerCamera]
    ];
    const list = element('dl', 'oc-results');
    for (const [term, value] of facts) {
        list.append(element('dt', '', term), element('dd', '', value));
    }
    dialog.body.append(list);
    const close = button('Close', dialog.close, 'oc-button oc-primary');
    dialog.footer.append(close);
    await dialog.show(close);
}
