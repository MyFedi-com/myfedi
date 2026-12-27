// Tests of app/static/js/passkey_add.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { setupPasskeyAdd } from '../../app/static/js/passkey_add.js';

const ok = (body) => ({ ok: true, json: async () => body, text: async () => body });

/** The add-passkey form, with the server's two answers; `refuse` makes the browser's prompt fail. */
function page({ present = true, options = ok({ challenge: 'c' }), verified = ok('ana\n'), refuse = false } = {}) {
    let submit;
    const input = { value: ' My phone ' };
    const button = { disabled: false };
    const status = { dataset: { failed: 'Went wrong' }, textContent: 'old' };
    const form = {
        hidden: true,
        dataset: { options: '/options', verify: '/verify', done: '/user/passkeys' },
        querySelector: (selector) => ({ input, button, '[role="alert"]': status })[selector],
        addEventListener: (type, listener) => { assert.equal(type, 'submit'); submit = listener; },
    };
    const document = { cookie: '', querySelector: (selector) => { assert.equal(selector, '#add_passkey'); return present ? form : null; } };
    const location = { href: '' };
    const calls = [];
    const tools = {
        fetch: async (url, init) => { calls.push([url, init]); return url === '/options' ? options : verified; },
        startRegistration: async (given) => {
            assert.deepEqual(given, { optionsJSON: { challenge: 'c' } });
            if (refuse) throw new Error('the person cancelled');
            return { id: 'credential' };
        },
    };
    const send = async () => { let kept = false; await submit({ preventDefault() { kept = true; } }); assert.ok(kept); };
    return { shown: setupPasskeyAdd(document, location, tools), form, button, status, document, location, calls, send };
}

test('a page without the form is left alone', () => {
    assert.equal(page({ present: false }).shown, false);
});

test('the form is shown, and a passkey is registered under its name', async () => {
    const { shown, form, status, document, location, calls, send } = page();
    assert.equal(shown, true);
    assert.equal(form.hidden, false);
    await send();
    assert.deepEqual(calls.map(([url]) => url), ['/options', '/verify']);
    assert.deepEqual(JSON.parse(calls[1][1].body), { response: { id: 'credential' }, device: 'My phone' });
    assert.match(document.cookie, /^passkey=ana; max-age=\d+; path=\/$/);
    assert.equal(location.href, '/user/passkeys');
    assert.equal(status.textContent, '');
});

for (const [name, setup] of [['the options are refused', { options: { ok: false, statusText: 'no' } }],
                             ['the person cancels', { refuse: true }],
                             ['the check answers an error', { verified: { ok: false, statusText: 'no' } }],
                             ['the check fails', { verified: ok('FAILED') }]]) {
    test(`it says so, and can be tried again, when ${name}`, async () => {
        const { button, status, document, location, send } = page(setup);
        await send();
        assert.equal(status.textContent, 'Went wrong');
        assert.equal(button.disabled, false);
        assert.equal(document.cookie, '');
        assert.equal(location.href, '');
    });
}
