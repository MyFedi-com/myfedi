// Tests of app/static/js/admin_bulk.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setupBulkSelect } from '../../app/static/js/admin_bulk.js';

function input(extra = {}) {
    return { checked: false, indeterminate: false, listeners: {}, addEventListener(type, fn) { this.listeners[type] = fn; }, ...extra };
}

/** A page with the select-all box and `rows` row boxes, checking the selector the script finds them by. */
function page(rows = 3) {
    const toggle = input({ dataset: { bulkAll: 'bulk-users' } });
    const boxes = Array.from({ length: rows }, () => input());
    const document = {
        querySelectorAll(selector) {
            if (selector === 'input[data-bulk-all]') return [toggle];
            assert.equal(selector, 'input[name="ids"][form="bulk-users"]');
            return boxes;
        },
    };
    return { document, toggle, boxes };
}

test('the select-all box ticks and clears every row', () => {
    const { document, toggle, boxes } = page();
    assert.equal(setupBulkSelect(document), 1);
    toggle.checked = true;
    toggle.listeners.change();
    assert.deepEqual(boxes.map(box => box.checked), [true, true, true]);
    toggle.checked = false;
    toggle.listeners.change();
    assert.deepEqual(boxes.map(box => box.checked), [false, false, false]);
});

test('it follows the rows ticked by hand', () => {
    const { document, toggle, boxes } = page();
    setupBulkSelect(document);
    boxes[0].checked = true;
    boxes[0].listeners.change();
    assert.equal(toggle.checked, false);
    assert.equal(toggle.indeterminate, true);
    boxes[1].checked = true;
    boxes[2].checked = true;
    boxes[2].listeners.change();
    assert.equal(toggle.checked, true);
    assert.equal(toggle.indeterminate, false);
    boxes.forEach(box => { box.checked = false; });
    boxes[1].listeners.change();
    assert.equal(toggle.checked, false);
    assert.equal(toggle.indeterminate, false);
});

test('a page with no bulk actions is left alone', () => {
    assert.equal(setupBulkSelect({ querySelectorAll: () => [] }), 0);
});

test('the boxes may have another name', () => {
    const box = input();
    const toggle = input({ checked: true, dataset: { bulkAll: 'purge', bulkName: 'post_ids' } });
    setupBulkSelect({
        querySelectorAll(selector) {
            if (selector === 'input[data-bulk-all]') return [toggle];
            assert.equal(selector, 'input[name="post_ids"][form="purge"]');
            return [box];
        },
    });
    toggle.listeners.change();
    assert.equal(box.checked, true);
});
