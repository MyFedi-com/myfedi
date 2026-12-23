// A new link post (modern UI): once htmx has put what the link's page calls itself under the address
// (community/check_url_posted.html), the title, the text and the preview image that are still empty are filled from it.
const BOXES = { title: 'linkTitle', body: 'linkDescription', og_image_url: 'linkImage' };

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
