export function element(tag, className, text) {
    const node = document.createElement(tag);

    if (className) {
        node.className = className;
    }

    if (text !== undefined) {
        node.textContent = text;
    }

    return node;
}

export function icon(name, extraClass) {
    const image = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    image.classList.add('ws-icon');
    if (extraClass) {
        image.classList.add(extraClass);
    }

    image.setAttribute('viewBox', '0 0 24 24');
    image.setAttribute('aria-hidden', 'true');

    const symbol = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    symbol.setAttribute('href', `#icon-${name}`);
    image.append(symbol);
    return image;
}

export function button(label, onClick, className = 'oc-button') {
    const control = element('button', className, label);
    control.type = 'button';
    control.addEventListener('click', onClick);
    return control;
}

export function select(records, selectedId, label) {
    const control = document.createElement('select');
    control.setAttribute('aria-label', label);

    for (const record of records) {
        const option = element('option', '', record.name);
        option.value = record.id;
        control.append(option);
    }

    control.value = selectedId;
    return control;
}

export function field(label, control) {
    const group = element('label', 'oc-field');
    group.append(element('span', 'oc-field-label', label), control);
    return group;
}

export function input(value = '', type = 'text') {
    const control = document.createElement('input');
    control.type = type;
    control.value = value ?? '';
    return control;
}

export function region(title) {
    const block = element('section', 'oc-region');
    block.append(element('h3', '', title));
    return block;
}
