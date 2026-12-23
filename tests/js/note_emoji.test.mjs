// Tests of app/static/js/note_emoji.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setupNoteEmoji, toggled } from '../../app/static/js/note_emoji.js';

test('an emoji is added once, and taken out when it is there', () => {
    assert.equal(toggled('friend ', '⭐'), 'friend ⭐');
    assert.equal(toggled('⭐ friend ⭐', '⭐'), ' friend ');
});

test('pressing a button changes the note; a press between the buttons does not', () => {
    let press;
    const note = { value: '' };
    const box = { addEventListener: (_name, handler) => { press = handler; } };
    const document = { getElementById: id => ({ note_emoji: box, note })[id] };
    assert.equal(setupNoteEmoji(document), true);
    press({ target: { closest: () => ({ dataset: { emoji: '🔥' } }) } });
    assert.equal(note.value, '🔥');
    press({ target: { closest: () => null } });
    assert.equal(note.value, '🔥');
});

test('a page without the box is left alone', () => {
    assert.equal(setupNoteEmoji({ getElementById: () => null }), false);
});
