/** Buttons that copy a text box (`data-copy`, the box's id). */

/**
 * Makes each button copy its box and say so in the status beside it. Where the browser refuses, the box is selected
 * so that it can be copied by hand. Returns the number of buttons.
 */
export function setupCopy(document, clipboard) {
    const buttons = document.querySelectorAll('[data-copy]');
    buttons.forEach((button) => {
        const status = button.parentElement.querySelector('[role="status"]');
        button.addEventListener('click', async () => {
            const box = document.getElementById(button.dataset.copy);
            try {
                await clipboard.writeText(box.value);
                status.textContent = status.dataset.done;
            } catch {
                box.focus();
                box.select();
                status.textContent = status.dataset.failed;
            }
        });
    });
    return buttons.length;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupCopy(window.document, { writeText: async (text) => window.navigator.clipboard.writeText(text) });
}
/* node:coverage enable */
