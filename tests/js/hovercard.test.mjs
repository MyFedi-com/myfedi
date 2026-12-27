// Tests of app/static/js/hovercard.js: hiding and restoring the cards shown beside names. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { dismissAll, restore, setupHovercards } from '../../app/static/js/hovercard.js';

function card(dismissed = false) {
    return { dataset: dismissed ? { dismissed: '' } : {} };
}

function name(found) {
    return { querySelector: selector => { assert.equal(selector, ':scope > .m-hovercard'); return found; } };
}

function target(within) {
    return { closest: selector => { assert.equal(selector, '.m-name'); return within; } };
}

test('Escape hides every card', () => {
    const cards = [card(), card(true)];
    const document = { querySelectorAll: selector => { assert.equal(selector, '.m-hovercard'); return cards; } };
    assert.equal(dismissAll(document), 2);
    assert.ok(cards.every(c => 'dismissed' in c.dataset));
});

test('coming back onto a name shows its card again', () => {
    const dismissed = card(true);
    assert.equal(restore(target(name(dismissed))), true);
    assert.equal('dismissed' in dismissed.dataset, false);
});

test('anything else is left alone', () => {
    assert.equal(restore(null), false);
    assert.equal(restore({}), false); // a text node has no closest()
    assert.equal(restore(target(null)), false);
    assert.equal(restore(target(name(null))), false); // a deleted account has no card
    assert.equal(restore(target(name(card()))), false);
});

test('the listeners: Escape dismisses, other keys do not, the pointer restores', () => {
    const listeners = {};
    const cards = [card()];
    const document = {
        querySelectorAll: () => cards,
        addEventListener(type, fn) { listeners[type] = fn; },
    };
    setupHovercards(document);
    listeners.keydown({ key: 'Enter' });
    assert.equal('dismissed' in cards[0].dataset, false);
    listeners.keydown({ key: 'Escape' });
    assert.equal('dismissed' in cards[0].dataset, true);
    listeners.mouseover({ target: target(name(cards[0])) });
    assert.equal('dismissed' in cards[0].dataset, false);
});
