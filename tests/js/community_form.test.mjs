// Tests of app/static/js/community_form.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { addressFrom, setupAccess, setupAddress } from '../../app/static/js/community_form.js';

const box = (extra) => ({ addEventListener(type, listener) { this[`on${type}`] = listener; }, ...extra });
const page = (parts) => ({ getElementById: (id) => parts[id] || null });

test('the address follows the name until it is typed by hand', () => {
    const name = box({ value: '' });
    const address = box({ value: '' });
    assert.equal(setupAddress(page({ community_name: name, url: address })), true);
    name.value = ' Wood  Working ';
    name.oninput();
    assert.equal(address.value, 'wood_working');
    address.value = 'wood';
    address.oninput();
    name.value = 'Joinery';
    name.oninput();
    assert.equal(address.value, 'wood');
    address.value = '';
    address.oninput();
    name.oninput();
    assert.equal(address.value, addressFrom('Joinery'));
});

test('an address the form came back with is kept', () => {
    const name = box({ value: 'Wood Working' });
    const address = box({ value: 'wood' });
    setupAddress(page({ community_name: name, url: address }));
    name.oninput();
    assert.equal(address.value, 'wood');
});

test('private needs local only, and the joining process needs private', () => {
    const select = { selectedIndex: 2 };
    const localOnly = box({ checked: true });
    const privately = box({ checked: true, disabled: false });
    const joining = { hidden: false, querySelector: () => select };
    assert.equal(setupAccess(page({ local_only: localOnly, private: privately, invitations_field: joining })), true);
    assert.deepEqual([privately.disabled, joining.hidden, select.selectedIndex], [false, false, 2]);
    localOnly.checked = false;
    localOnly.onchange();
    assert.deepEqual([privately.disabled, privately.checked, joining.hidden, select.selectedIndex], [true, false, true, 0]);
    localOnly.checked = true;
    localOnly.onchange();
    privately.checked = true;
    privately.onchange();
    assert.deepEqual([privately.disabled, joining.hidden], [false, false]);
});

test('any other page is left alone', () => {
    assert.equal(setupAddress(page({})), false);
    assert.equal(setupAccess(page({})), false);
});
