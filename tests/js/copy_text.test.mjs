// Tests of app/static/js/copy_text.js: the copy buttons beside a text box. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setupCopy } from '../../app/static/js/copy_text.js';

function page(writeText) {
    const status = { dataset: { done: 'Copied', failed: 'By hand' }, textContent: '' };
    const box = { value: 'the code', selected: false, focus() {}, select() { this.selected = true; } };
    const button = { dataset: { copy: 'code' }, parentElement: { querySelector: () => status }, addEventListener(type, listener) { this.click = listener; } };
    assert.equal(setupCopy({ querySelectorAll: () => [button], getElementById: (id) => { assert.equal(id, 'code'); return box; } }, { writeText }), 1);
    return { button, box, status };
}

test('it copies, and says so', async () => {
    let copied;
    const { button, status } = page(async (text) => { copied = text; });
    await button.click();
    assert.deepEqual([copied, status.textContent], ['the code', 'Copied']);
});

test('where the browser refuses, the text is selected to copy by hand', async () => {
    const { button, box, status } = page(async () => { throw new Error('refused'); });
    await button.click();
    assert.deepEqual([box.selected, status.textContent], [true, 'By hand']);
});
