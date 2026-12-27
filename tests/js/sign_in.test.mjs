// Tests of app/static/js/sign_in.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { cookieValue, setupPasskey, setupReveal, setupTimezone } from '../../app/static/js/sign_in.js';

const control = (extra = {}) => {
    const attributes = {};
    return { dataset: {}, attributes, setAttribute(name, value) { attributes[name] = value; },
             addEventListener(type, listener) { this.on = { ...this.on, [type]: listener }; }, ...extra };
};

test('a cookie is read by its whole name', () => {
    assert.equal(cookieValue('xpasskey=no; passkey=ana%20b', 'passkey'), 'ana b');
    assert.equal(cookieValue('', 'passkey'), '');
});

test('the time zone goes in its field, when there are both', () => {
    const field = { value: '' };
    setupTimezone({ querySelector: () => field }, 'Pacific/Auckland');
    assert.equal(field.value, 'Pacific/Auckland');
    setupTimezone({ querySelector: () => field }, undefined);
    assert.equal(field.value, 'Pacific/Auckland');
    setupTimezone({ querySelector: () => null }, 'UTC');
});

test('the password is shown, and hidden again', () => {
    const password = { type: 'password' };
    const button = control({ dataset: { reveal: 'password' } });
    setupReveal({ querySelector: () => button, getElementById: (id) => { assert.equal(id, 'password'); return password; } });
    button.on.click();
    assert.deepEqual([password.type, button.attributes['aria-pressed']], ['text', 'true']);
    button.on.click();
    assert.deepEqual([password.type, button.attributes['aria-pressed']], ['password', 'false']);
    setupReveal({ querySelector: () => null });
});

/**
 * The sign-in page with a passkey button: the name typed, the cookies, the server's two answers, and whether the
 * person cancels.
 */
function page({ typed = ' ana ', cookie = '', options = { challenge: 'c' }, answer = { verified: true, redirectTo: '/home' }, cancel = false } = {}) {
    const button = control({ disabled: false });
    const status = { dataset: { name: 'Name first', failed: 'Did not work' }, textContent: 'old' };
    const name = { value: typed, focused: false, focus() { this.focused = true; } };
    const box = { dataset: { options: '/options', verify: '/verify' }, querySelector: (selector) => ({ button, '[role="alert"]': status })[selector] };
    const document = { cookie, getElementById: (id) => ({ passkey_login: box, user_name: name })[id] };
    const location = { search: '?next=%2Fc%2Foak', href: '' };
    const calls = [];
    setupPasskey(document, location, {
        fetch: async (url, init) => { calls.push([url, JSON.parse(init.body)]); return { json: async () => (url === '/options' ? options : answer) }; },
        startAuthentication: async (given) => {
            assert.deepEqual(given, { optionsJSON: options, useBrowserAutofill: false });
            if (cancel) throw new Error('cancelled');
            return { id: 'credential' };
        },
    });
    return { button, status, name, document, location, calls };
}

test('a page without the passkey button is left alone', () => {
    setupPasskey({ getElementById: () => null }, {}, {});
});

test('a passkey signs in the name that was typed, and goes where the page was asked to', async () => {
    const { button, status, document, location, calls } = page();
    await button.on.click();
    assert.deepEqual(calls, [['/options', { username: 'ana' }],
                             ['/verify', { username: 'ana', redirect: '/c/oak', response: { id: 'credential' } }]]);
    assert.match(document.cookie, /^passkey=ana; max-age=86400000; path=\/$/);
    assert.equal(location.href, '/home');
    assert.equal(status.textContent, '');
});

test('with nothing typed the name is the last passkey\'s', async () => {
    const { button, calls } = page({ typed: '', cookie: 'passkey=ben' });
    await button.on.click();
    assert.equal(calls[0][1].username, 'ben');
});

test('with no name at all it asks for one', async () => {
    const { button, status, name, calls } = page({ typed: '' });
    await button.on.click();
    assert.deepEqual([status.textContent, name.focused, calls.length], ['Name first', true, 0]);
});

for (const [why, setup, said] of [['the server refuses the name', { options: { error: 'No such user' } }, 'No such user'],
                                  ['the server refuses the passkey', { answer: { verified: false, message: 'Not yours' } }, 'Not yours'],
                                  ['the person cancels', { cancel: true }, 'Did not work']]) {
    test(`it says so, and can be tried again, when ${why}`, async () => {
        const { button, status, location, document } = page(setup);
        await button.on.click();
        assert.deepEqual([status.textContent, button.disabled, location.href, document.cookie], [said, false, '', '']);
    });
}
