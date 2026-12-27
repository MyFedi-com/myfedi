// Tests of app/static/js/protocol_handler.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setupProtocolHandler } from '../../app/static/js/protocol_handler.js';

/** The settings box with its two buttons, set up; `kept` is what the browser's storage holds. */
function page({ navigator = {}, kept = {} } = {}) {
    const button = () => ({ hidden: false, focused: false, focus() { this.focused = true; }, addEventListener(type, listener) { this.click = listener; } });
    const add = button();
    const remove = button();
    const status = { dataset: { asked: 'asked', removed: 'removed', unsupported: 'unsupported' }, textContent: '' };
    const box = { dataset: { url: 'https://site.example/protocol_handler?to=%s', key: 'k' }, querySelector: () => status };
    const parts = { protocol_handler: box, registerProtocolHandler: add, unRegisterProtocolHandler: remove };
    const storage = { getItem: (key) => kept[key] ?? null, setItem: (key, value) => { kept[key] = value; }, removeItem: (key) => { delete kept[key]; } };
    assert.equal(setupProtocolHandler({ getElementById: (id) => parts[id] }, navigator, storage), true);
    return { add, remove, status, kept };
}

test('any other page is left alone', () => {
    assert.equal(setupProtocolHandler({ getElementById: () => null }), false);
});

test('the browser is asked, and asked to forget', () => {
    const asked = [];
    const navigator = { registerProtocolHandler: (...given) => asked.push(['on', ...given]), unregisterProtocolHandler: (...given) => asked.push(['off', ...given]) };
    const { add, remove, status, kept } = page({ navigator });
    assert.deepEqual([add.hidden, remove.hidden], [false, true]);
    add.click();
    assert.deepEqual([add.hidden, remove.hidden, remove.focused, status.textContent, kept.k], [true, false, true, 'asked', 'true']);
    remove.click();
    assert.deepEqual([add.hidden, remove.hidden, add.focused, status.textContent, kept.k], [false, true, true, 'removed', undefined]);
    assert.deepEqual(asked, [['on', 'web+ap', 'https://site.example/protocol_handler?to=%s'], ['off', 'web+ap', 'https://site.example/protocol_handler?to=%s']]);
});

test('a browser that cannot is said to be one', () => {
    const { add, status, kept } = page();
    add.click();
    assert.deepEqual([status.textContent, add.hidden, kept.k], ['unsupported', false, undefined]);
    const again = page({ kept: { k: 'true' } });
    assert.equal(again.remove.hidden, false);
    again.remove.click();
    assert.deepEqual([again.status.textContent, again.remove.hidden, again.kept.k], ['unsupported', true, undefined]);
});
