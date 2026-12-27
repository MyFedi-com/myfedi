/** The emoji on the private note page. */

/** The note with the emoji added, or taken out wherever it is there. */
export function toggled(note, emoji) {
    return note.includes(emoji) ? note.replaceAll(emoji, '') : note + emoji;
}

/** Makes pressing an emoji toggle it in the note. Returns false on a page without them. */
export function setupNoteEmoji(document) {
    const box = document.getElementById('note_emoji');
    const note = document.getElementById('note');
    if (!box || !note) {
        return false;
    }
    box.addEventListener('click', event => {
        const button = event.target.closest('button[data-emoji]');
        if (button) {
            note.value = toggled(note.value, button.dataset.emoji);
        }
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupNoteEmoji(window.document);
}
/* node:coverage enable */
