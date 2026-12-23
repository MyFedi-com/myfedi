// Bulk actions in the admin lists (app/templates/admin/_bulk.html): the "Select all on this page" box ticks or
// clears every row's box in its form, and follows them as they are ticked by hand. Without scripts each row's box
// still works alone. The boxes are named `ids`, or as the toggle's data-bulk-name says.
export function setupBulkSelect(document) {
    const toggles = document.querySelectorAll('input[data-bulk-all]');
    toggles.forEach((toggle) => {
        const boxes = () => document.querySelectorAll(`input[name="${toggle.dataset.bulkName || 'ids'}"][form="${toggle.dataset.bulkAll}"]`);
        toggle.addEventListener('change', () => {
            boxes().forEach((box) => { box.checked = toggle.checked; });
        });
        boxes().forEach((box) => box.addEventListener('change', () => {
            const all = Array.from(boxes());
            const ticked = all.filter((one) => one.checked).length;
            toggle.checked = ticked === all.length;
            toggle.indeterminate = ticked > 0 && ticked < all.length;
        }));
    });
    return toggles.length;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupBulkSelect(window.document);
}
/* node:coverage enable */
