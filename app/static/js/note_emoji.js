// The emoji on the private note page: pressing one adds it to the note, or takes it out when it is there.
export function toggled(note, emoji) {
    return note.includes(emoji) ? note.replaceAll(emoji, '') : note + emoji;
}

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
