/**
 * Images in a post or comment should say what they show, for people who cannot see them. Before a post or a comment
 * from the comment box is sent with an undescribed image, the member is asked once whether to add descriptions.
 *
 * An inline reply is sent by an htmx link, not by a form submit, so it is not asked about.
 */

/** Whether an image's description says nothing: empty, "image", or a file name. */
export function undescribed(alt) {
    const text = alt.trim().toLowerCase();
    return text === '' || text === 'image' || /^[^\s/]+\.(png|jpe?g|gif|webp|avif|bmp|svg|heic)$/.test(text);
}

/** How many Markdown images in `markdown` have no real description. */
export function countUndescribed(markdown) {
    let count = 0;
    for (const match of markdown.matchAll(/!\[([^\]]*)\]\([^)\s]+(?:\s+"[^"]*")?\)/g)) {
        if (undescribed(match[1])) {
            count += 1;
        }
    }
    return count;
}

const FIELDS = 'textarea#body';

/**
 * Asks through `ask(message)`, once per form: true sends the form as it is, false leaves it in place to add the
 * descriptions. The question is the page's own words, from #alt_text_words in base.html; without them nothing is
 * asked and this returns false.
 */
export function setupAltTextNudge(doc, ask) {
    const words = doc.getElementById('alt_text_words');
    if (!words) {
        return false;
    }
    doc.addEventListener('submit', event => {
        const form = event.target;
        if (!form || !form.querySelectorAll || form.dataset.altTextAsked === 'yes') {
            return;
        }
        const count = Array.from(form.querySelectorAll(FIELDS)).reduce((n, field) => n + countUndescribed(field.value), 0);
        if (count === 0) {
            return;
        }
        form.dataset.altTextAsked = 'yes';
        if (!ask(count === 1 ? words.dataset.one : words.dataset.many.replace('{num}', String(count)))) {
            event.preventDefault();
            event.stopImmediatePropagation();
        }
    }, true);   // before the composer's own submit handlers
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupAltTextNudge(window.document, message => window.confirm(message));
}
/* node:coverage enable */
