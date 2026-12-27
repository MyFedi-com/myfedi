/**
 * A form's errors and hints, for screen readers. The form macros (app/templates/bootstrap5/form.html) mark an input
 * with an error aria-invalid="true" and name its message with aria-describedby; this adds what the macros cannot do.
 */

/** The form controls a hint can belong to. */
export const CONTROLS = 'input:not([type="hidden"]), select, textarea';

/**
 * After a form comes back with errors, focuses its first invalid field, so a screen reader reads the error on
 * arrival. Nothing moves if the page has already put focus somewhere. Returns whether it moved.
 */
export function focusFirstInvalid(document) {
    const field = document.querySelector('[aria-invalid="true"]');
    if (!field || (document.activeElement && document.activeElement !== document.body)) {
        return false;
    }
    field.focus();
    return true;
}

/**
 * The controls of the one field a hint follows: skipping the hints before it, the element before is that field's
 * control, or holds it (render_field's wrapper). A radio group's buttons share a name and are all of it; an element
 * holding controls of more than one field is not a field, and gets nothing.
 */
export function controlsBefore(hint) {
    let element = hint.previousElementSibling;
    while (element && element.classList.contains('field_hint')) {
        element = element.previousElementSibling;
    }
    if (!element) {
        return [];
    }
    if (element.matches(CONTROLS)) {
        return [element];
    }
    const controls = [...element.querySelectorAll(CONTROLS)];
    return new Set(controls.map(control => control.name)).size === 1 ? controls : [];
}

/**
 * Ties each hint a template writes after a field (`<p class="small field_hint">` below `render_field`) to that field,
 * the way the macro ties a field's own description: such a hint comes after the input is drawn, so the macro cannot
 * name it. tests/test_field_hints.py checks the pages keep that shape. Returns the number tied.
 */
export function linkFieldHints(document) {
    let linked = 0;
    [...document.querySelectorAll('.field_hint')].forEach((hint, index) => {
        const controls = controlsBefore(hint);
        if (!controls.length) {
            return;
        }
        if (!hint.id) {
            hint.id = `${controls[0].id || controls[0].name}-note-${index}`;
        }
        for (const control of controls) {
            const ids = (control.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
            if (!ids.includes(hint.id)) {
                control.setAttribute('aria-describedby', [...ids, hint.id].join(' '));
            }
        }
        linked += 1;
    });
    return linked;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    linkFieldHints(window.document);
    focusFirstInvalid(window.document);
}
/* node:coverage enable */
