// Tests of app/static/js/composer_box.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { COOKIE, YEAR, remember, setupComposerBox } from '../../app/static/js/composer_box.js';

function page(box) {
    return {
        cookie: '',
        getElementById: id => { assert.equal(id, 'm-composer-box'); return box; },
    };
}

function details(open) {
    return { open, listeners: {}, addEventListener(type, fn) { this.listeners[type] = fn; } };
}

test('the choice is a year-long, site-wide, same-site cookie the server reads', () => {
    const document = page(null);
    remember(document, true);
    assert.equal(document.cookie, `${COOKIE}=open; max-age=${YEAR}; path=/; SameSite=Lax`);
    remember(document, false);
    assert.equal(document.cookie, `m_composer_box=closed; max-age=${YEAR}; path=/; SameSite=Lax`);
});

test('showing and hiding the box remembers each', () => {
    const box = details(true);
    const document = page(box);
    assert.equal(setupComposerBox(document), true);
    assert.equal(document.cookie, ''); // only the member's own toggle counts
    box.open = false;
    box.listeners.toggle();
    assert.match(document.cookie, /^m_composer_box=closed;/);
    box.open = true;
    box.listeners.toggle();
    assert.match(document.cookie, /^m_composer_box=open;/);
});

test("the browser's own toggle for a box that arrives open is no choice", () => {
    const box = details(true);
    const document = page(box);
    setupComposerBox(document);
    box.listeners.toggle();   // fired for the open attribute, after the script ran
    assert.equal(document.cookie, '');
    box.open = false;
    box.listeners.toggle();
    assert.match(document.cookie, /^m_composer_box=closed;/);
});

test('a page without the box is left alone', () => {
    const document = page(null);
    assert.equal(setupComposerBox(document), false);
    assert.equal(document.cookie, '');
});
