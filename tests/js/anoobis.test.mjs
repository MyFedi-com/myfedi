// Tests of app/static/js/anoobis.js, driven through injected fakes and node's own crypto.subtle.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';
import { passUrl, runChallenge } from '../../app/static/js/anoobis.js';

// tests/test_anoobis.py::test_the_shared_vector checks the same nonce with app.anoobis.verify's hash.
const SALT = '00112233445566778899aabbccddeeff';
const BITS = 12;
const NONCE = '11y';

/** The challenge page: its two messages and, unless withMain is false, the element that carries the challenge. */
function page({ withMain = true } = {}) {
    const elements = {
        'anoobis-wait': { hidden: false },
        'anoobis-failed': { hidden: true },
    };
    if (withMain) {
        elements.anoobis = { dataset: { token: 'tok.en/+=', salt: SALT, bits: String(BITS), next: '/post/1?a=b&c',
                                        pass: '/anoobis/pass' } };
    }
    return { elements, document: { getElementById: id => elements[id] ?? null } };
}

test('passUrl carries the token, the nonce and next, encoded', () => {
    const { elements } = page();
    const url = new URL(passUrl(elements.anoobis, NONCE), 'https://piefed.example');
    assert.equal(url.pathname, '/anoobis/pass');
    assert.equal(url.searchParams.get('token'), 'tok.en/+=');
    assert.equal(url.searchParams.get('nonce'), NONCE);
    assert.equal(url.searchParams.get('next'), '/post/1?a=b&c');
});

test('it solves the challenge and goes to the pass URL', async () => {
    const { document, elements } = page();
    const went = [];
    assert.equal(await runChallenge({ document, subtle: webcrypto.subtle, go: url => went.push(url) }), true);
    assert.deepEqual(went, [passUrl(elements.anoobis, NONCE)]);
    assert.equal(elements['anoobis-failed'].hidden, true);
});

test('without crypto.subtle it says it cannot finish, and goes nowhere', async () => {
    const { document, elements } = page();
    const went = [];
    assert.equal(await runChallenge({ document, subtle: undefined, go: url => went.push(url) }), false);
    assert.deepEqual(went, []);
    assert.equal(elements['anoobis-wait'].hidden, true);
    assert.equal(elements['anoobis-failed'].hidden, false);
});

test('a hash that fails says it cannot finish', async () => {
    const { document, elements } = page();
    const subtle = { digest: () => Promise.reject(new Error('no')) };
    assert.equal(await runChallenge({ document, subtle, go: () => assert.fail('went') }), false);
    assert.equal(elements['anoobis-failed'].hidden, false);
});

test('a page without the challenge does nothing', async () => {
    const { document } = page({ withMain: false });
    assert.equal(await runChallenge({ document, subtle: webcrypto.subtle, go: () => assert.fail('went') }), false);
});
