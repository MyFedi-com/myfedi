/**
 * What a vote tells people who cannot see the arrows change colour, and where focus goes after it.
 *
 * A vote posts with htmx and swaps the inner HTML of its .voting_buttons_new box, which replaces the button that had
 * focus and would leave a keyboard user on <body>, at the top of the page. So focus returns to the same arrow in the
 * new box, and one polite status region (#sr_status in base.html) says what happened, "Upvoted. Score: 12.", in the
 * page's own words, taken from that element's data attributes.
 */

export const BOX = 'voting_buttons_new';
const ARROWS = ['upvote_button', 'downvote_button'];

/** Which arrow of `box` has focus, by class, or ''. */
export function focusedArrow(box, active) {
    if (!active || !box.contains(active)) {
        return '';
    }
    return ARROWS.find(name => active.classList.contains(name)) || '';
}

/** The sentence for a box after its vote: its state, then its score's own label. */
export function announcement(box, words) {
    const pressed = name => {
        const arrow = box.querySelector('.' + name);
        return arrow !== null && arrow.getAttribute('aria-pressed') === 'true';
    };
    const state = pressed('upvote_button') ? words.upvoted : pressed('downvote_button') ? words.downvoted : words.cleared;
    const score = box.querySelector('.score');
    const label = score ? (score.getAttribute('aria-label') || score.textContent || '').trim() : '';
    return label ? `${state}. ${label}` : `${state}.`;
}

/** Wires both to htmx's swaps. `later` delays the announcement. Returns whether the page has the status region. */
export function setupVoteFeedback(doc, later = fn => setTimeout(fn, 50)) {
    const status = doc.getElementById('sr_status');
    const isBox = target => Boolean(target && target.classList && target.classList.contains(BOX));

    doc.addEventListener('htmx:beforeSwap', event => {
        const box = event.detail && event.detail.target;
        if (isBox(box)) {
            box.dataset.refocus = focusedArrow(box, doc.activeElement);
        }
    });
    doc.addEventListener('htmx:afterSwap', event => {
        const box = event.detail && event.detail.target;
        if (!isBox(box)) {
            return;
        }
        const arrow = box.dataset.refocus && box.querySelector('.' + box.dataset.refocus);
        delete box.dataset.refocus;
        if (arrow) {
            arrow.focus();
        }
        if (status) {
            const words = { upvoted: status.dataset.upvoted, downvoted: status.dataset.downvoted,
                            cleared: status.dataset.cleared };
            // emptied first, then set: a status region repeats a sentence only when its text changes
            status.textContent = '';
            const sentence = announcement(box, words);
            later(() => { status.textContent = sentence; });
        }
    });
    return Boolean(status);
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupVoteFeedback(window.document);
}
/* node:coverage enable */
