export function bindWorkspaceMenus(menubar, activate) {
    const toggles = Array.from(menubar.querySelectorAll('.ws-menu-toggle'));
    let current = null;

    function closeMenu(returnFocus) {
        if (!current) {
            return;
        }

        current.nextElementSibling.hidden = true;
        current.setAttribute('aria-expanded', 'false');

        if (returnFocus) {
            current.focus();
        }

        current = null;
    }

    function openMenu(toggle, focusLast) {
        closeMenu(false);
        current = toggle;
        current.setAttribute('aria-expanded', 'true');

        const menu = current.nextElementSibling;
        menu.hidden = false;

        const buttons = menu.querySelectorAll('button');
        const target = focusLast ? buttons[buttons.length - 1] : buttons[0];
        target.focus();
        menu.dispatchEvent(new Event('workspace-menu-opened'));
    }

    menubar.addEventListener(
        'click',
        function chooseMenuItem(event) {
            const button = event.target.closest('button');
            if (!button || button.getAttribute('aria-disabled') === 'true') {
                return;
            }

            if (button.classList.contains('ws-menu-toggle')) {
                if (button === current) {
                    closeMenu(true);
                } else {
                    openMenu(button, false);
                }

                return;
            }

            const trigger = current;
            closeMenu(true);
            activate(button.dataset.command, trigger);
        }
    );

    menubar.addEventListener(
        'keydown',
        function navigateMenu(event) {
            const toggle = event.target.closest('.ws-menu').querySelector('.ws-menu-toggle');
            if (event.key === 'Escape' && current) {
                event.preventDefault();
                closeMenu(true);
                return;
            }

            if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
                event.preventDefault();

                const direction = event.key === 'ArrowRight' ? 1 : -1;
                const index = (toggles.indexOf(toggle) + direction + toggles.length) % toggles.length;
                if (current) {
                    openMenu(toggles[index], false);
                } else {
                    toggles[index].focus();
                }

                return;
            }

            const keys = ['ArrowDown', 'ArrowUp', 'Home', 'End'];
            if (!keys.includes(event.key)) {
                return;
            }

            event.preventDefault();

            if (!current || event.target === toggle) {
                openMenu(toggle, event.key === 'ArrowUp' || event.key === 'End');
                return;
            }

            const items = Array.from(current.nextElementSibling.querySelectorAll('button'));
            const index = items.indexOf(event.target);
            const direction = event.key === 'ArrowDown' ? 1 : -1;
            let next = (index + direction + items.length) % items.length;
            if (event.key === 'Home') {
                next = 0;
            } else if (event.key === 'End') {
                next = items.length - 1;
            }

            items[next].focus();
        }
    );

    document.addEventListener(
        'pointerdown',
        function closeOutsideMenu(event) {
            if (current && !current.parentElement.contains(event.target)) {
                closeMenu(false);
            }
        }
    );

    menubar.addEventListener(
        'focusout',
        function closeOnLeavingMenu(event) {
            if (current && event.relatedTarget && !current.parentElement.contains(event.relatedTarget)) {
                closeMenu(false);
            }
        }
    );
}
