/**
 * Remembers the timeline's post box shown or hidden (#m-composer-box, a <details>). The Following, This server and
 * Federated tabs are whole pages, so without this each would open the box at the server's default.
 */

export const COOKIE = 'm_composer_box';
export const YEAR = 60 * 60 * 24 * 365;

/**
 * Keeps the choice in a cookie the server reads (timeline_routes._composer_open), so the page arrives in it with no
 * flicker.
 */
export function remember(document, open) {
    document.cookie = `${COOKIE}=${open ? 'open' : 'closed'}; max-age=${YEAR}; path=/; SameSite=Lax`;
}

/** Remembers each change the member makes. Returns false where the page has no post box. */
export function setupComposerBox(document) {
    const box = document.getElementById('m-composer-box');
    if (!box) {
        return false;
    }
    // 'toggle' fires after the member's click or key has changed the state, but browsers also fire it once for a box
    // that arrives open: that one changes nothing, and is no choice of the member's
    let last = box.open;
    box.addEventListener('toggle', () => {
        if (box.open !== last) {
            last = box.open;
            remember(document, last);
        }
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupComposerBox(window.document);
}
/* node:coverage enable */
