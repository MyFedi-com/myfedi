/** A new link post in the modern UI: fills the form from what the link's page calls itself. */

/** The form fields to fill, and the data attribute each is filled from. */
const BOXES = { title: 'linkTitle', body: 'linkDescription', og_image_url: 'linkImage' };

/**
 * Once htmx has put the page's details under the address (community/check_url_posted.html), fills the title, the text
 * and the preview image that are still empty. Returns false where the page has no such place.
 */
export function setupLinkDetails(document) {
    const place = document.getElementById('urlUsed');
    if (!place) {
        return false;
    }
    place.addEventListener('htmx:afterSwap', () => {
        const found = place.querySelector('[data-link-title]');
        if (!found) {
            return;
        }
        for (const [id, name] of Object.entries(BOXES)) {
            const box = document.getElementById(id);
            if (box && !box.value) {
                box.value = found.dataset[name];
            }
        }
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupLinkDetails(window.document);
}
/* node:coverage enable */
