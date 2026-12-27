/**
 * The composer's characters-left count. The textarea carries data-count and maxlength; the count is drawn hidden and
 * shown by this script. The server holds the limit.
 */

/** The counts announced to a screen reader: only these, so it is not interrupted on every key. */
export const THRESHOLDS = [100, 20, 0];

/** How many characters are left, counted by code point, so an emoji's surrogate pair is one. */
export function left(textarea) {
    return Number(textarea.getAttribute('maxlength')) - [...textarea.value].length;
}

/** The first threshold passed in going from `before` characters left to `after`, or undefined. */
export function crossed(before, after) {
    return THRESHOLDS.find(mark => before > mark && after <= mark);
}

/**
 * Shows the count and keeps it up to date, announced politely as it passes a threshold. Returns false where the page
 * has nothing to count.
 */
export function setupCount(document) {
    const textarea = document.querySelector('textarea[data-count]');
    const status = document.getElementById('m-note-left');
    if (!textarea || !status || !textarea.getAttribute('maxlength')) {
        return false;
    }
    const say = n => status.dataset.template.replace('{n}', String(n));
    let last = left(textarea);
    status.hidden = false;
    status.setAttribute('aria-live', 'off');
    status.textContent = say(last);
    textarea.addEventListener('input', () => {
        const now = left(textarea);
        const mark = crossed(last, now);
        status.setAttribute('aria-live', mark === undefined ? 'off' : 'polite');
        status.textContent = say(now);
        status.classList.toggle('m-count-over', now < 0);
        last = now;
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupCount(window.document);
    // a fresh composer after posting (htmx swaps it in) is counted too
    window.document.body.addEventListener('htmx:afterSwap', () => setupCount(window.document));
}
/* node:coverage enable */
