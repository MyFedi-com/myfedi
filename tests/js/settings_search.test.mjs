// Tests of app/static/js/settings_search.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { applyQuery, describe, groupsOf, matches, setupSettingsSearch } from '../../app/static/js/settings_search.js';

const el = (tagName, text, classes = []) => ({
    tagName, textContent: text, hidden: false, classList: { contains: cls => classes.includes(cls) },
});
const hint = text => el('P', text, ['field_hint']);
const section = (...children) => ({ hidden: false, children });

test('a hint goes with the field before it, and a heading with nothing', () => {
    const field = el('DIV', 'Theme');
    const note = hint('How the site looks');
    const other = el('DIV', 'Font');
    const lone = hint('A hint first');
    assert.deepEqual(groupsOf(section(el('H2', 'Appearance'), lone, field, note, other)), [[lone], [field, note], [other]]);
});

test('every word must be in the label or the hint, in any case', () => {
    const group = [el('DIV', 'Theme'), hint('How the site LOOKS')];
    assert.equal(matches(group, ['theme', 'looks']), true);
    assert.equal(matches(group, ['theme', 'font']), false);
    assert.equal(matches(group, []), true);
});

test('fields and sections without a match are hidden, and come back when the box is cleared', () => {
    const theme = el('DIV', 'Theme');
    const font = el('DIV', 'Font');
    const email = el('DIV', 'Newsletter');
    const look = section(el('H2', 'Appearance'), theme, font);
    const mail = section(el('H2', 'Email'), email);
    assert.deepEqual(applyQuery([look, mail], '  THEME '), { words: 1, shown: 1 });
    assert.deepEqual([theme.hidden, font.hidden, look.hidden, mail.hidden, email.hidden], [false, true, false, true, true]);
    assert.deepEqual(applyQuery([look, mail], ''), { words: 0, shown: 3 });
    assert.deepEqual([theme.hidden, font.hidden, look.hidden, mail.hidden, email.hidden], [false, false, false, false, false]);
});

test('the status says how many match, none, or nothing while the box is empty', () => {
    const status = { dataset: { none: 'No setting matches.', one: '1 setting matches.', many: '{n} settings match.' } };
    assert.equal(describe(status, { words: 0, shown: 9 }), '');
    assert.equal(describe(status, { words: 1, shown: 0 }), 'No setting matches.');
    assert.equal(describe(status, { words: 1, shown: 1 }), '1 setting matches.');
    assert.equal(describe(status, { words: 2, shown: 4 }), '4 settings match.');
});

/** A settings page with one section and one field. */
function page() {
    const listeners = {};
    const input = { value: '', addEventListener: (name, handler) => { listeners[name] = handler; } };
    const status = { textContent: '', dataset: { none: 'No setting matches.', one: '1 setting matches.', many: '{n} settings match.' } };
    const box = { hidden: true, querySelector: selector => (selector === 'input' ? input : status) };
    const field = el('DIV', 'Theme');
    const sections = [section(el('H2', 'Appearance'), field)];
    const document = {
        querySelector: selector => (assert.equal(selector, '.settings_search'), box),
        querySelectorAll: selector => (assert.equal(selector, 'form section[id]'), sections),
    };
    return { document, box, input, status, field, listeners };
}

test('the box is shown, narrows the page as one types, and Enter does not send the form', () => {
    const p = page();
    assert.equal(setupSettingsSearch(p.document), true);
    assert.equal(p.box.hidden, false);
    p.input.value = 'font';
    p.listeners.input();
    assert.equal(p.field.hidden, true);
    assert.equal(p.status.textContent, 'No setting matches.');
    let prevented = 0;
    p.listeners.keydown({ key: 'Enter', preventDefault: () => { prevented += 1; } });
    p.listeners.keydown({ key: 'a', preventDefault: () => { prevented += 1; } });
    assert.equal(prevented, 1);
});

test('a page without the box is left alone', () => {
    assert.equal(setupSettingsSearch({ querySelector: () => null }), false);
});
