import loadChartLibrary from '../../vendor/uPlot/ChartLibrary.js';
import {request} from '../api.js';
import {button, element, input} from './controls.js';
import {createDialog} from './dialog.js';

function microseconds(seconds) {
    return seconds * 1e6;
}

function displayTime(value) {
    return String(Number(value.toPrecision(15)));
}

function channels(timing) {
    const names = new Map();
    for (const entry of timing.functions) {
        names.set(entry.id, entry.name);
    }

    const rows = [];
    for (const [index, assignment] of timing.outputs.entries()) {
        const number = index + 1;
        const pulse = timing.pulse_params[`channel_${number}`];
        const camera = assignment.startsWith('camera-');
        rows.push({
            number,
            camera,
            name: names.get(assignment) ?? assignment,
            edges: pulse.state ? pulse.data.map(microseconds) : []
        });
    }
    return rows;
}

function pulseData(rows, end) {
    // Include a short low segment before T0 so a rise at zero is visible.
    const times = new Set([-end * 0.025, 0, end]);
    for (const row of rows) {
        for (const edge of row.edges) {
            times.add(edge);
        }
    }
    const axis = [...times].sort(
        function chronological(a, b) {
            return a - b;
        }
    );

    const data = [axis];
    for (const [index, row] of rows.entries()) {
        const low = rows.length - index - 0.75;
        const levels = [];
        let edge = 0;
        for (const time of axis) {
            if (time === row.edges[edge]) {
                edge++;
            }
            levels.push(low + ((edge % 2) * 0.5));
        }
        data.push(levels);
    }
    return data;
}

function nearestEdge(edges, time) {
    let nearest = 0;
    for (let i = 1; i < edges.length; i++) {
        if (Math.abs(edges[i] - time) < Math.abs(edges[nearest] - time)) {
            nearest = i;
        }
    }
    return nearest;
}

function describePulse(row, edge) {
    const title = `Channel ${row.number} · ${row.name}`;
    if (!row.edges.length) {
        return `${title} · Inactive`;
    }

    const first = edge - (edge % 2);
    const start = row.edges[first];
    const end = row.edges[first + 1];
    const width = row.camera ? 'Trigger width' : 'Pulse width';
    return `${title} · Leading ${displayTime(start)} µs · Trailing ${displayTime(end)} µs`
        + ` · ${width} ${displayTime(end - start)} µs`;
}

function checkbox(parent, title, change) {
    const label = element('label');
    const control = input('', 'checkbox');
    control.addEventListener('change', change);
    label.append(control, title);
    parent.append(label);
    return control;
}

function drawTiming(dialog, timing, UPlot) {
    const clock = timing.clock_params;
    const free = clock.trigger_mode === 'DIS';
    const period = microseconds(clock.period);
    const rows = channels(timing);
    const active = rows.filter(
        function hasPulse(row) {
            return row.edges.length > 0;
        }
    );
    let lastEdge = 0;
    for (const row of active) {
        lastEdge = Math.max(lastEdge, row.edges.at(-1));
    }

    const polarity = clock.trigger_edge === 'FALL' ? 'falling' : 'rising';
    const mode = free ? 'Free Run' : `External trigger (${polarity})`;
    const context = [
        mode,
        `Clock period ${displayTime(period)} µs`,
        `${rows.length} outputs`,
        `Warm-up ${timing.warm_up_triggers}`
    ];
    if (!free) {
        context.push(`Trigger skips ${timing.trigger_skips}`, 'Next trigger arrival unknown');
    }
    dialog.body.append(
        element('h3', '', 'Requested timing'),
        element('p', '', context.join(' · ')),
        element('p', '', 'One active sequence relative to T0. Camera pulses show trigger widths.')
    );

    const controls = element('div', 'oc-timing-controls');
    const used = checkbox(controls, 'Used channels only', redraw);
    const full = free ? checkbox(controls, 'Full period', redraw) : null;
    const delta = element('output');
    const cursors = [];
    for (const name of ['A', 'B']) {
        const label = element('label', `oc-cursor-${name}`);
        const control = input('', 'number');
        control.step = 'any';
        control.min = '0';
        label.append(`Cursor ${name} (µs)`, control);
        controls.append(label);

        const cursor = {
            time: name === 'A' ? 0 : lastEdge,
            line: element('span', `oc-timing-line oc-cursor-${name}`, name),
            control
        };
        control.addEventListener(
            'input',
            function editCursor() {
                if (Number.isFinite(control.valueAsNumber)) {
                    cursor.time = Math.max(0, Math.min(end, control.valueAsNumber));
                    positionCursors(plot);
                }
            }
        );
        control.addEventListener(
            'change',
            function commitCursor() {
                control.value = displayTime(cursor.time);
            }
        );
        cursors.push(cursor);
    }
    controls.append(delta);

    const hint = 'Hover a row for pulse edges. Drag the nearest cursor or enter a time.';
    const detail = element('p', 'oc-timing-detail', hint);
    const scroll = element('div', 'oc-timing-scroll');
    const grid = element('div', 'oc-timing-grid');
    const labels = element('div', 'oc-timing-labels');
    const chart = element('div');
    grid.append(labels, chart);
    scroll.append(grid);
    dialog.body.append(controls, detail, scroll);

    let plot;
    let end;
    let visible;

    function positionCursors(graph) {
        for (const cursor of cursors) {
            cursor.line.style.left = `${graph.valToPos(cursor.time, 'x')}px`;
        }
        const difference = cursors[1].time - cursors[0].time;
        delta.textContent = `Δ (B − A) ${displayTime(difference)} µs`;
    }

    function trackPointer(over) {
        let moving;
        function inspect(event) {
            const rect = over.getBoundingClientRect();
            const x = event.clientX - rect.left;
            const time = Math.max(0, Math.min(end, plot.posToVal(x, 'x')));
            const index = Math.floor((event.clientY - rect.top) * visible.length / rect.height);
            const row = visible[Math.max(0, Math.min(visible.length - 1, index))];
            const nearest = nearestEdge(row.edges, time);
            detail.textContent = describePulse(row, nearest);

            if (event.type === 'pointerdown') {
                const [a, b] = cursors;
                moving = Math.abs(a.time - time) < Math.abs(b.time - time) ? a : b;
                over.setPointerCapture(event.pointerId);
            }
            if (over.hasPointerCapture(event.pointerId)) {
                const edge = row.edges[nearest];
                const snap = edge !== undefined && Math.abs(plot.valToPos(edge, 'x') - x) <= 5;
                moving.time = snap ? edge : time;
                moving.control.value = displayTime(moving.time);
                positionCursors(plot);
            }
        }

        over.addEventListener('pointerdown', inspect);
        over.addEventListener('pointermove', inspect);
        over.addEventListener(
            'pointerleave',
            function resetHover() {
                detail.textContent = hint;
            }
        );
    }

    function redraw() {
        plot?.destroy();
        labels.replaceChildren();
        detail.textContent = hint;
        visible = used.checked ? active : rows;
        end = full?.checked ? period : Math.min(period, lastEdge * 1.04);

        const series = [{}];
        const paths = UPlot.paths.stepped({align: 1});
        for (const row of visible) {
            const label = element('div', 'oc-timing-row');
            const name = row.camera ? `${row.name} trigger` : row.name;
            label.append(element('strong', '', `Channel ${row.number}`), element('span', '', name));
            labels.append(label);

            const color = row.camera ? '#1464ae' : '#06786a';
            series.push({
                stroke: row.edges.length ? color : '#8594a5',
                width: 1.5,
                paths,
                points: {show: false}
            });
        }

        const data = pulseData(visible, end);
        const options = {
            width: chart.clientWidth,
            height: labels.offsetHeight + 56,
            padding: [0, 36, 0, 20],
            legend: {show: false},
            cursor: {show: false},
            scales: {
                x: {
                    time: false,
                    range: [data[0][0], end]
                },
                y: {range: [0, visible.length]}
            },
            axes: [
                {
                    side: 0,
                    label: 'Time (µs)',
                    size: 32,
                    labelSize: 24,
                    stroke: '#344961',
                    grid: {stroke: '#e3eaf1'}
                },
                {show: false}
            ],
            series,
            hooks: {draw: [positionCursors]}
        };
        plot = new UPlot(options, data, chart);
        for (const cursor of cursors) {
            cursor.time = Math.min(cursor.time, end);
            cursor.control.max = String(end);
            cursor.control.value = displayTime(cursor.time);
            plot.over.append(cursor.line);
        }
        positionCursors(plot);
        trackPointer(plot.over);
    }

    const observer = new ResizeObserver(
        function fitWidth() {
            if (chart.clientWidth && chart.clientWidth !== plot.width) {
                plot.setSize({
                    width: chart.clientWidth,
                    height: plot.height
                });
            }
        }
    );
    dialog.host.addEventListener(
        'modal-closed',
        function releasePlot() {
            observer.disconnect();
            plot?.destroy();
        },
        {once: true}
    );

    redraw();
    observer.observe(chart);
}

export async function showTiming(project, trigger) {
    const url = `/api/projects/${encodeURIComponent(project)}/capture/timing`;
    let timing;
    try {
        timing = await request(url);
    } catch (error) {
        if (error.status === 422 || error.status === 409) {
            throw new Error(
                `${error.message}\nCheck Devices assignments, Profiles and Acquisition → PIV Images.`,
                {cause: error}
            );
        }
        throw error;
    }

    const UPlot = await loadChartLibrary();
    const dialog = await createDialog('Visualize Timing', 'timing', trigger);
    const close = button('Close', dialog.close);
    dialog.footer.append(close);
    await dialog.show(close);

    try {
        drawTiming(dialog, timing, UPlot);
    } catch (error) {
        await dialog.close();
        throw error;
    }
}
