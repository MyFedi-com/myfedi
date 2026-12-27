// Tests of app/static/js/checklist_search.js: a search box and chips over a long list of checkboxes. Run: npm run
// test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { Document, h } from './fake_dom.mjs';
import { fill, fold, optionMatches, optionsOf, setupAll, setupChecklistSearch, wordsOf } from '../../app/static/js/checklist_search.js';

const WORDS = {
    checklistSearch: '', checklistChosen: 'Chosen languages', checklistEmpty: 'None chosen.',
    checklistPlaceholder: 'Type a language name', checklistAll: 'Show all languages', checklistFewer: 'Hide the list',
    checklistRemove: 'Remove {name}', checklistAdded: '{name} added.', checklistRemoved: '{name} removed.',
    checklistNone: 'No language matches.', checklistOne: '1 language matches.', checklistMany: '{n} languages match.',
    checklistInputClass: 'm-input', checklistButtonClass: 'm-button',
};

// A settings field as WTForms draws it: a label for the list, then <ul><li><input> <label>Name</label></li>...</ul>.
function page(names, { ticked = [], label = true, dataset = WORDS } = {}) {
    const document = new Document();
    const field = document.body.appendChild(h(document, ['div', { class: 'm-field' }]));
    if (label) {
        field.appendChild(h(document, ['label', { for: 'read_languages' }]));
    }
    const list = field.appendChild(h(document, ['ul', { id: 'read_languages', 'data-checklist-search': '', dataset }]));
    const boxes = names.map((name, index) => {
        const item = list.appendChild(h(document, ['li', {}, ['input', { type: 'checkbox', value: String(index) }]]));
        item.textContent = ` ${name} `;
        const box = item.querySelector('input');
        box.checked = ticked.includes(name);
        return box;
    });
    return { document, field, list, boxes };
}

/** The elements the script builds, by role. */
const parts = document => ({
    input: document.querySelector('input[type="search"]'),
    toggle: document.querySelector('.checklist_row button'),
    status: document.querySelector('.checklist_status'),
    chosen: document.querySelector('.checklist_chosen'),
    empty: document.querySelector('.checklist_empty'),
    chips: () => document.querySelectorAll('.checklist_chip'),
});
const items = list => list.querySelectorAll('li').filter(item => !item.hidden).map(item => item.textContent.trim());
const type = (input, value) => { input.value = value; input.dispatch('input'); };
const key = (input, name) => input.dispatch('keydown', { key: name });

test('folding drops case and accents, and the words are what is between the spaces', () => {
    assert.equal(fold('Français ÉÜ'), 'francais eu');
    assert.deepEqual(wordsOf('  Nor  BOKMÅL '), ['nor', 'bokmal']);
    assert.deepEqual(wordsOf(''), []);
});

test('an option matches when its name holds every word, and every option matches no words', () => {
    assert.equal(optionMatches('Norwegian Bokmål', ['bokmal', 'nor']), true);
    assert.equal(optionMatches('Norwegian Bokmål', ['nynorsk']), false);
    assert.equal(optionMatches('English', []), true);
});

test('fill puts each value in its place', () => {
    assert.equal(fill('{n} of {name}', { n: 3, name: 'x' }), '3 of x');
    assert.equal(fill('no place', { n: 1 }), 'no place');
});

test('only list items with a checkbox are options', () => {
    const { document, list } = page(['English']);
    list.appendChild(h(document, ['li']));
    assert.deepEqual(optionsOf(list).map(option => option.name), ['English']);
});

test('the box goes before the list, takes the label, and the list is hidden until something is typed', () => {
    const { document, field, list } = page(['Danish', 'English', 'Esperanto']);
    const picker = setupChecklistSearch(document, list);
    const { input, toggle, status } = parts(document);
    assert.equal(field.children.indexOf(picker), field.children.indexOf(list) - 1);
    assert.equal(document.querySelector('label').getAttribute('for'), 'read_languages-search');
    assert.equal(input.getAttribute('class'), 'm-input');
    assert.equal(input.getAttribute('placeholder'), 'Type a language name');
    assert.equal(input.getAttribute('aria-describedby'), status.id);
    assert.equal(input.getAttribute('aria-controls'), 'read_languages');
    assert.equal(toggle.getAttribute('class'), 'm-button');
    assert.equal(toggle.getAttribute('type'), 'button');
    assert.equal(list.hidden, true);
    assert.equal(status.textContent, '');
});

test('without a label or the class words it still works, and leaves the classes off', () => {
    const { document, list } = page(['English'], { label: false, dataset: { ...WORDS, checklistInputClass: undefined, checklistButtonClass: undefined } });
    setupChecklistSearch(document, list);
    const { input, toggle } = parts(document);
    assert.equal(input.hasAttribute('class'), false);
    assert.equal(toggle.hasAttribute('class'), false);
});

test('typing shows the matches and says how many, or that none match', () => {
    const { document, list } = page(['Danish', 'English', 'Esperanto', 'Español']);
    setupChecklistSearch(document, list);
    const { input, status } = parts(document);
    type(input, 'es');
    assert.equal(list.hidden, false);
    assert.deepEqual(items(list), ['Esperanto', 'Español']);
    assert.equal(status.textContent, '2 languages match.');
    type(input, 'ESPAN');
    assert.deepEqual(items(list), ['Español']);
    assert.equal(status.textContent, '1 language matches.');
    type(input, 'klingon');
    assert.deepEqual(items(list), []);
    assert.equal(status.textContent, 'No language matches.');
    type(input, '   ');
    assert.equal(list.hidden, true);
    assert.equal(status.textContent, '');
});

test('what is ticked shows as chips, and none ticked says so', () => {
    const { document, list } = page(['Danish', 'English'], { ticked: ['English'] });
    setupChecklistSearch(document, list);
    const { chosen, empty, chips } = parts(document);
    assert.equal(chosen.getAttribute('aria-label'), 'Chosen languages');
    assert.deepEqual(chips().map(chip => chip.textContent), ['English ×']);
    assert.equal(chips()[0].getAttribute('aria-label'), 'Remove English');
    assert.equal(chosen.hidden, false);
    assert.equal(empty.hidden, true);
    const none = page(['Danish']);
    setupChecklistSearch(none.document, none.list);
    assert.equal(parts(none.document).chosen.hidden, true);
    assert.equal(parts(none.document).empty.hidden, false);
    assert.equal(parts(none.document).empty.textContent, 'None chosen.');
});

test('ticking or unticking a checkbox in the list updates the chips', () => {
    const { document, list, boxes } = page(['Danish', 'English']);
    setupChecklistSearch(document, list);
    boxes[0].checked = true;
    boxes[0].dispatch('change');
    assert.deepEqual(parts(document).chips().map(chip => chip.textContent), ['Danish ×']);
    boxes[0].checked = false;
    boxes[0].dispatch('change');
    assert.deepEqual(parts(document).chips(), []);
});

test('Enter ticks the first unticked match, empties the box and never sends the form', () => {
    const { document, list, boxes } = page(['English', 'Esperanto'], { ticked: ['English'] });
    setupChecklistSearch(document, list);
    const { input, status } = parts(document);
    type(input, 'e');
    const event = key(input, 'Enter');
    assert.equal(event.defaultPrevented, true);
    assert.equal(boxes[1].checked, true);
    assert.equal(input.value, '');
    assert.equal(list.hidden, true);
    assert.equal(status.textContent, 'Esperanto added.');
    assert.deepEqual(parts(document).chips().map(chip => chip.textContent), ['English ×', 'Esperanto ×']);
});

test('Enter does nothing but stay put when every match is ticked, nothing matches, or the box is empty', () => {
    const { document, list, boxes } = page(['English', 'Danish'], { ticked: ['English'] });
    setupChecklistSearch(document, list);
    const { input } = parts(document);
    type(input, 'english');
    assert.equal(key(input, 'Enter').defaultPrevented, true);
    assert.equal(input.value, 'english');
    type(input, 'klingon');
    key(input, 'Enter');
    assert.equal(input.value, 'klingon');
    type(input, '');
    key(input, 'Enter');
    assert.deepEqual(boxes.map(box => box.checked), [true, false]);
});

test('Escape empties the box, and is left alone when it is already empty', () => {
    const { document, list } = page(['English']);
    setupChecklistSearch(document, list);
    const { input } = parts(document);
    type(input, 'en');
    assert.equal(key(input, 'Escape').defaultPrevented, true);
    assert.equal(input.value, '');
    assert.equal(list.hidden, true);
    assert.equal(key(input, 'Escape').defaultPrevented, false);
});

test('Down moves to the first match, and does nothing while the list is hidden or empty', () => {
    const { document, list, boxes } = page(['Danish', 'English', 'Esperanto']);
    setupChecklistSearch(document, list);
    const { input } = parts(document);
    assert.equal(key(input, 'ArrowDown').defaultPrevented, false);
    type(input, 'e');
    assert.equal(key(input, 'ArrowDown').defaultPrevented, true);
    assert.equal(document.activeElement, boxes[1]);
    type(input, 'klingon');
    assert.equal(key(input, 'ArrowDown').defaultPrevented, false);
    assert.equal(key(input, 'a').defaultPrevented, false);
});

test('a chip unticks its language, says so, and moves focus to the next chip or back to the box', () => {
    const { document, list, boxes } = page(['Danish', 'English', 'Esperanto'], { ticked: ['Danish', 'English', 'Esperanto'] });
    setupChecklistSearch(document, list);
    const { input, status, chips } = parts(document);
    chips()[1].dispatch('click');
    assert.equal(boxes[1].checked, false);
    assert.equal(status.textContent, 'English removed.');
    assert.deepEqual(chips().map(chip => chip.textContent), ['Danish ×', 'Esperanto ×']);
    assert.equal(document.activeElement, chips()[1]);
    chips()[1].dispatch('click');
    assert.equal(document.activeElement, chips()[0]);
    chips()[0].dispatch('click');
    assert.equal(document.activeElement, input);
    assert.deepEqual(boxes.map(box => box.checked), [false, false, false]);
    assert.equal(parts(document).empty.hidden, false);
});

test('Show all opens the whole list, empties the box, and closes it again', () => {
    const { document, list } = page(['Danish', 'English']);
    setupChecklistSearch(document, list);
    const { input, toggle } = parts(document);
    type(input, 'dan');
    toggle.dispatch('click');
    assert.equal(toggle.getAttribute('aria-expanded'), 'true');
    assert.equal(toggle.textContent, 'Hide the list');
    assert.equal(input.value, '');
    assert.equal(list.hidden, false);
    assert.deepEqual(items(list), ['Danish', 'English']);
    type(input, 'eng');
    assert.deepEqual(items(list), ['English']);
    toggle.dispatch('click');
    assert.equal(toggle.getAttribute('aria-expanded'), 'false');
    assert.equal(toggle.textContent, 'Show all languages');
    assert.equal(input.value, 'eng');
    assert.equal(list.hidden, false);
    type(input, '');
    assert.equal(list.hidden, true);
});

test('a list with no options is left as it is', () => {
    const { document, list } = page([]);
    assert.equal(setupChecklistSearch(document, list), null);
    assert.equal(document.querySelector('.checklist_search'), null);
    assert.equal(list.hidden, false);
});

test('setupAll sets up every marked list with options and no other', () => {
    const { document } = page(['English']);
    document.body.appendChild(h(document, ['ul', { id: 'other' }]));
    document.body.appendChild(h(document, ['ul', { id: 'bare', 'data-checklist-search': '', dataset: WORDS }]));
    assert.equal(setupAll(document).length, 1);
    assert.deepEqual(setupAll(new Document()), []);
});
