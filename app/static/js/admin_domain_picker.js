/**
 * The admin domain picker (app/templates/admin/_domain_picker.html). Without scripts the form's own button applies
 * the choice.
 */

/**
 * Submits the picker's form as soon as a domain is picked, so the page reloads for it. Returns false where the page
 * has no picker.
 */
export function setupDomainPicker(document) {
    const select = document.getElementById('domain-picker-select');
    if (!select || !select.form) {
        return false;
    }
    select.addEventListener('change', () => select.form.submit());
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupDomainPicker(window.document);
}
/* node:coverage enable */
