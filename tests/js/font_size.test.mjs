// Tests of app/static/js/font_size.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MAX, MIN, apply, current, describe, next, setupFontSize } from '../../app/static/js/font_size.js';

/** A page with the three text size buttons, unless `box` is false, and a root font size of `px`. */
function page({ px = '16px', box = true } = {}) {
    const listeners = [];
    const button = step => ({ dataset: { step }, addEventListener(type, fn) { listeners.push([step, type, fn]); } });
    const buttons = [button('1'), button('-1'), button('0')];
    const status = { dataset: { template: 'Text size {n}%' }, textContent: '' };
    const container = {
        hidden: true,
        querySelector: selector => { assert.equal(selector, '[aria-live]'); return status; },
        querySelectorAll: selector => { assert.equal(selector, 'button[data-step]'); return buttons; },
    };
    const document = {
        cookie: '',
        documentElement: { style: { fontSize: '' } },
        querySelector: selector => { assert.equal(selector, '.font_size'); return box ? container : null; },
    };
    const computed = { size: px };
    const getComputedStyle = element => { assert.equal(element, document.documentElement); return { fontSize: computed.size }; };
    const click = step => listeners.find(([s]) => s === step)[2]();
    return { document, getComputedStyle, container, status, click, computed };
}

test('the current size is the root font size over the default 16 px', () => {
    const { document, getComputedStyle } = page({ px: '20px' });
    assert.equal(current(document, getComputedStyle), 1.25);
});

test('an unreadable root size counts as the default', () => {
    for (const px of ['', 'normal', '0px', '-3px']) {
        const { document, getComputedStyle } = page({ px });
        assert.equal(current(document, getComputedStyle), 1);
    }
});

test('a step is a tenth, rounded, and stays within what the server accepts', () => {
    assert.equal(next(1, 1), 1.1);
    assert.equal(next(1.1, -1), 1);
    assert.equal(next(0.7000000001, 1), 0.8);
    assert.equal(next(MIN, -1), MIN);
    assert.equal(next(MAX, 1), MAX);
});

test('applying a size sets the root and the cookie; resetting clears both', () => {
    const { document } = page();
    apply(document, 1.2);
    assert.equal(document.documentElement.style.fontSize, '120%');
    assert.match(document.cookie, /^fontSize=1\.2; max-age=\d+; path=\/; SameSite=Lax$/);
    apply(document, null);
    assert.equal(document.documentElement.style.fontSize, '');
    assert.equal(document.cookie, 'fontSize=; max-age=0; path=/; SameSite=Lax');
});

test('the status says the size as a percentage', () => {
    assert.equal(describe({ dataset: { template: 'Size {n}%' } }, 1.1), 'Size 110%');
});

test('a page without the buttons is left alone', () => {
    const { document, getComputedStyle } = page({ box: false });
    assert.equal(setupFontSize(document, getComputedStyle), false);
});

test('the buttons show, step the size and announce it', () => {
    const { document, getComputedStyle, container, status, click, computed } = page();
    assert.equal(setupFontSize(document, getComputedStyle), true);
    assert.equal(container.hidden, false);
    click('1');
    assert.equal(document.documentElement.style.fontSize, '110%');
    assert.equal(status.textContent, 'Text size 110%');
    computed.size = '17.6px';
    click('-1');
    assert.equal(document.documentElement.style.fontSize, '100%');
    click('0');
    assert.equal(document.documentElement.style.fontSize, '');
    assert.equal(status.textContent, 'Text size 100%');
});
