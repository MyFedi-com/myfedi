// Keeps a post or comment action menu (details.m-menu) inside the window. Its panel opens under the "More actions"
// button, lined up with the button's end edge and at least 20rem wide, so where the button sits near the start of a
// card (a note's footer, a narrow window) the panel ran off the window's edge, out of reach. When a menu opens, when
// its actions have loaded into it (htmx's afterSettle) and when the window is resized, the panel is measured on the
// next frame and moved sideways just enough to keep a small margin from both edges. Without scripts the panel opens
// where the stylesheet puts it, as before.
export const MARGIN = 8;   // px kept clear of the window's edges

// How far to move a panel at `rect` sideways (px, + is right) to keep it inside a viewport `width` wide. A panel wider
// than the room left is lined up with the start margin.
export function shiftFor(rect, width, margin = MARGIN) {
    if (rect.left < margin) {
        return margin - rect.left;
    }
    if (rect.right > width - margin) {
        return Math.max(margin - rect.left, width - margin - rect.right);
    }
    return 0;
}

export function viewportWidth(win) {
    return win.document.documentElement.clientWidth || win.innerWidth;
}

// Measures the panel where it is, takes off the shift this last gave it (kept in data-fit-shift: the panel is never
// moved back to measure it, as a layout read straight after that can still give the old place), and moves it if it
// does not fit. A closed menu's panel loses its shift. Returns the shift.
export function fit(details, win) {
    const panel = details.querySelector('.m-menu-panel');
    if (!panel) {
        return 0;
    }
    if (!details.open) {
        panel.style.translate = '';
        delete panel.dataset.fitShift;
        return 0;
    }
    const current = Number(panel.dataset.fitShift || 0);
    const rect = panel.getBoundingClientRect();
    const shift = shiftFor({ left: rect.left - current, right: rect.right - current }, viewportWidth(win));
    panel.style.translate = shift ? `${shift}px 0` : '';
    if (shift) {
        panel.dataset.fitShift = String(shift);
    } else {
        delete panel.dataset.fitShift;
    }
    return shift;
}

export function setupMenuFit(document, win) {
    const later = details => win.requestAnimationFrame(() => fit(details, win));
    // toggle does not bubble: listened for on the way down
    document.addEventListener('toggle', event => {
        if (event.target.matches && event.target.matches('details.m-menu')) {
            later(event.target);
        }
    }, true);
    document.addEventListener('htmx:afterSettle', event => {
        const details = event.target.closest && event.target.closest('details.m-menu');
        if (details) {
            later(details);
        }
    });
    win.addEventListener('resize', () => {
        document.querySelectorAll('details.m-menu[open]').forEach(later);
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupMenuFit(window.document, window);
}
/* node:coverage enable */
