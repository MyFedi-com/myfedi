// Tests of app/static/js/vote_feedback.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { BOX, announcement, focusedArrow, setupVoteFeedback } from '../../app/static/js/vote_feedback.js';

/** An element: classes, attributes and children, which the script reaches by class selector. */
class El {
    constructor(classes = '', attrs = {}, children = []) {
        this.classes = new Set(classes.split(' ').filter(Boolean));
        this.attrs = attrs;
        this.children = children;
        this.dataset = {};
        this.textContent = attrs.text || '';
        this.focused = false;
        const self = this;
        this.classList = { contains: name => self.classes.has(name) };
    }
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
    querySelector(selector) {
        const name = selector.slice(1);
        const walk = element => {
            for (const child of element.children) {
                if (child.classes.has(name)) { return child; }
                const found = walk(child);
                if (found) { return found; }
            }
            return null;
        };
        return walk(this);
    }
    contains(other) { return other === this || this.children.some(child => child.contains(other)); }
    focus() { this.focused = true; }
}

/** A document that passes htmx events on; `status` is its live region. */
class Doc {
    constructor(status) {
        this.status = status;
        this.listeners = {};
        this.activeElement = null;
    }
    getElementById(id) { return id === 'sr_status' ? this.status : null; }
    addEventListener(type, fn) { this.listeners[type] = fn; }
    fire(type, target) { this.listeners[type]({ detail: { target } }); }
}

const WORDS = { upvoted: 'Upvoted', downvoted: 'Downvoted', cleared: 'Vote removed' };

/** A voting box: the two arrows around the score. */
function box({ up = 'false', down = 'false', score = 'Score: 12.' } = {}) {
    const arrows = [new El('upvote_button', { 'aria-pressed': up }), new El('downvote_button', { 'aria-pressed': down })];
    const children = [arrows[0], new El('score', score === null ? {} : { 'aria-label': score, text: '12' }), arrows[1]];
    return new El(BOX, {}, children);
}

function status() {
    const el = new El('visually-hidden');
    el.dataset = { ...WORDS };
    return el;
}

const now = fn => fn();

test('focusedArrow names the arrow that has focus inside the box', () => {
    const b = box();
    assert.equal(focusedArrow(b, b.children[0]), 'upvote_button');
    assert.equal(focusedArrow(b, b.children[2]), 'downvote_button');
    assert.equal(focusedArrow(b, b.children[1]), '', 'the score is not an arrow');
    assert.equal(focusedArrow(b, new El('upvote_button')), '', 'an arrow in another box');
    assert.equal(focusedArrow(b, null), '');
});

test('announcement says the new state, then the score', () => {
    assert.equal(announcement(box({ up: 'true' }), WORDS), 'Upvoted. Score: 12.');
    assert.equal(announcement(box({ down: 'true' }), WORDS), 'Downvoted. Score: 12.');
    assert.equal(announcement(box(), WORDS), 'Vote removed. Score: 12.');
});

test('announcement falls back to the score text, or to the state alone', () => {
    const noLabel = box();
    noLabel.children[1].attrs = {};
    noLabel.children[1].textContent = ' 7 ';
    assert.equal(announcement(noLabel, WORDS), 'Vote removed. 7');

    const empty = box();
    empty.children[1].attrs = {};
    empty.children[1].textContent = '';
    assert.equal(announcement(empty, WORDS), 'Vote removed.');

    const scoreless = new El(BOX, {}, [new El('upvote_button', { 'aria-pressed': 'true' })]);
    assert.equal(announcement(scoreless, WORDS), 'Upvoted.');
    assert.equal(announcement(new El(BOX), WORDS), 'Vote removed.', 'no arrows at all');
});

test('after a vote, focus returns to the same arrow and the result is announced', () => {
    const s = status();
    const doc = new Doc(s);
    assert.equal(setupVoteFeedback(doc, now), true);
    const b = box();
    doc.activeElement = b.children[0];

    doc.fire('htmx:beforeSwap', b);
    b.children = box({ up: 'true' }).children;   // the swap replaces the box's contents
    doc.fire('htmx:afterSwap', b);

    assert.equal(b.children[0].focused, true);
    assert.equal(b.dataset.refocus, undefined, 'the note is cleared');
    assert.equal(s.textContent, 'Upvoted. Score: 12.');
});

test('the region is emptied before the sentence is set, so a repeat is read again', () => {
    const s = status();
    s.textContent = 'Upvoted. Score: 12.';
    const doc = new Doc(s);
    const pending = [];
    setupVoteFeedback(doc, fn => pending.push(fn));
    const b = box({ up: 'true' });

    doc.fire('htmx:beforeSwap', b);
    doc.fire('htmx:afterSwap', b);

    assert.equal(s.textContent, '');
    pending.forEach(fn => fn());
    assert.equal(s.textContent, 'Upvoted. Score: 12.');
});

test('a vote made with the mouse moves no focus', () => {
    const doc = new Doc(status());
    setupVoteFeedback(doc, now);
    const b = box();
    doc.activeElement = new El('somewhere_else');

    doc.fire('htmx:beforeSwap', b);
    doc.fire('htmx:afterSwap', b);

    assert.equal(b.children[0].focused || b.children[2].focused, false);
});

test('an arrow that is gone after the swap is not focused', () => {
    const doc = new Doc(status());
    setupVoteFeedback(doc, now);
    const b = box();
    doc.activeElement = b.children[2];

    doc.fire('htmx:beforeSwap', b);
    b.children = [];
    assert.doesNotThrow(() => doc.fire('htmx:afterSwap', b));
});

test('swaps of anything else are left alone', () => {
    const s = status();
    const doc = new Doc(s);
    setupVoteFeedback(doc, now);
    const other = new El('comment_box');

    doc.fire('htmx:beforeSwap', other);
    doc.fire('htmx:afterSwap', other);
    doc.listeners['htmx:beforeSwap']({});
    doc.listeners['htmx:afterSwap']({});
    doc.fire('htmx:afterSwap', { classList: null });

    assert.equal(other.dataset.refocus, undefined);
    assert.equal(s.textContent, '');
});

test('without a status region, focus is still restored', () => {
    const doc = new Doc(null);
    assert.equal(setupVoteFeedback(doc, now), false);
    const b = box();
    doc.activeElement = b.children[0];

    doc.fire('htmx:beforeSwap', b);
    doc.fire('htmx:afterSwap', b);

    assert.equal(b.children[0].focused, true);
});

test('the default delay is a timer', async () => {
    const s = status();
    const doc = new Doc(s);
    setupVoteFeedback(doc);
    const b = box({ down: 'true' });

    doc.fire('htmx:beforeSwap', b);
    doc.fire('htmx:afterSwap', b);
    assert.equal(s.textContent, '');
    await new Promise(resolve => setTimeout(resolve, 80));
    assert.equal(s.textContent, 'Downvoted. Score: 12.');
});
