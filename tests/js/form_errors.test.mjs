// Tests of app/static/js/form_errors.js: focus on the first invalid field, and hints named by their fields.
// Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { CONTROLS, focusFirstInvalid, linkFieldHints } from '../../app/static/js/form_errors.js';

function page({ invalid = true, active = 'body' } = {}) {
    const body = { name: 'body' };
    const field = { focused: 0, focus() { this.focused += 1; } };
    const document = {
        body,
        activeElement: active === 'body' ? body : active,
        querySelector: selector => {
            assert.equal(selector, '[aria-invalid="true"]');
            return invalid ? field : null;
        },
    };
    return { document, field };
}

test('the first invalid field takes focus', () => {
    const { document, field } = page();
    assert.equal(focusFirstInvalid(document), true);
    assert.equal(field.focused, 1);
});

test('a page with no error is left alone', () => {
    assert.equal(focusFirstInvalid(page({ invalid: false }).document), false);
});

test('focus the page has placed elsewhere stays there', () => {
    const { document, field } = page({ active: { name: 'search' } });
    assert.equal(focusFirstInvalid(document), false);
    assert.equal(field.focused, 0);
});

test('no active element at all still lets the field take focus', () => {
    const { document, field } = page({ active: null });
    assert.equal(focusFirstInvalid(document), true);
    assert.equal(field.focused, 1);
});

/** The few parts of an element that linkFieldHints reads. */
class Element {
    constructor({ tag = 'div', id = '', name = '', type = '', classes = [], children = [], describedby = null } = {}) {
        Object.assign(this, { tag, id, name, type, children });
        this.classes = new Set(classes);
        this.attributes = describedby === null ? {} : { 'aria-describedby': describedby };
        this.classList = { contains: cls => this.classes.has(cls) };
        this.previousElementSibling = null;
    }
    isControl() {
        return ['select', 'textarea'].includes(this.tag) || (this.tag === 'input' && this.type !== 'hidden');
    }
    matches(selector) {
        assert.equal(selector, CONTROLS);
        return this.isControl();
    }
    querySelectorAll(selector) {
        assert.equal(selector, CONTROLS);
        return this.children.flatMap(child => [...(child.isControl() ? [child] : []), ...child.querySelectorAll(selector)]);
    }
    getAttribute(name) {
        return name in this.attributes ? this.attributes[name] : null;
    }
    setAttribute(name, value) {
        this.attributes[name] = value;
    }
}

/** A document holding `elements` side by side. */
function siblings(...elements) {
    elements.forEach((element, index) => { element.previousElementSibling = elements[index - 1] ?? null; });
    return { querySelectorAll: selector => {
        assert.equal(selector, '.field_hint');
        return elements.filter(element => element.classes.has('field_hint'));
    } };
}

const hint = (id = '') => new Element({ tag: 'p', id, classes: ['field_hint'] });
const input = (attrs = {}) => new Element({ tag: 'input', type: 'text', ...attrs });

test('a hint after a field wrapper is named by its input', () => {
    const field = input({ id: 'about', name: 'about' });
    const note = hint();
    const document = siblings(new Element({ children: [new Element({ tag: 'label' }), field] }), note);
    assert.equal(linkFieldHints(document), 1);
    assert.equal(note.id, 'about-note-0');
    assert.equal(field.getAttribute('aria-describedby'), 'about-note-0');
});

test('a hint right after a bare control, and a second hint after the first, are both named', () => {
    const field = new Element({ tag: 'select', name: 'theme', describedby: 'theme-hint' });
    const first = hint();
    const second = hint('kept');
    assert.equal(linkFieldHints(siblings(field, first, second)), 2);
    assert.equal(first.id, 'theme-note-0'); // no id on the field: its name
    assert.equal(field.getAttribute('aria-describedby'), 'theme-hint theme-note-0 kept');
});

test('a radio group is one field: every button names the hint', () => {
    const buttons = [input({ type: 'radio', name: 'mode', id: 'mode-0' }), input({ type: 'radio', name: 'mode', id: 'mode-1' })];
    const note = hint();
    linkFieldHints(siblings(new Element({ children: buttons.map(button => new Element({ children: [button] })) }), note));
    assert.deepEqual(buttons.map(button => button.getAttribute('aria-describedby')), ['mode-0-note-0', 'mode-0-note-0']);
});

test('a hint with no field before it, or after a block of several fields, names nothing', () => {
    const lone = hint();
    const several = [input({ name: 'a' }), input({ name: 'b' })];
    const after = hint();
    const textOnly = hint();
    const document = siblings(lone, new Element({ children: several }), after, new Element({ tag: 'p' }), textOnly);
    assert.equal(linkFieldHints(document), 0);
    assert.deepEqual([lone.id, after.id, textOnly.id], ['', '', '']);
    assert.ok(several.every(control => control.getAttribute('aria-describedby') === null));
});

test('a hidden input is not a field', () => {
    const note = hint();
    const document = siblings(new Element({ children: [input({ type: 'hidden', name: 'csrf_token' })] }), note);
    assert.equal(linkFieldHints(document), 0);
});

test('linking twice names the hint once', () => {
    const field = input({ id: 'bio', name: 'bio' });
    const document = siblings(field, hint());
    linkFieldHints(document);
    linkFieldHints(document);
    assert.equal(field.getAttribute('aria-describedby'), 'bio-note-0');
});
