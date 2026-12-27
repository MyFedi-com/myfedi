/** The content warning's Continue button. */

const AGE = 60 * 60 * 24 * 27000;   // the 27,000 days classic asks for; a browser keeps it for as long as it allows

/**
 * Makes the button remember the answer, in the cookie app/utils.py looks for, then go on. Returns false where there
 * is no button.
 */
export function setupContentWarning(document, location) {
    const button = document.getElementById('content_warning_continue');
    if (!button) {
        return false;
    }
    button.addEventListener('click', () => {
        document.cookie = `warned=yes; max-age=${AGE}; path=/`;
        location.href = button.dataset.next;
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupContentWarning(window.document, window.location);
}
/* node:coverage enable */
