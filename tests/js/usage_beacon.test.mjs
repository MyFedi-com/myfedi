// Tests of app/static/js/usage_beacon.js, driven through injected fakes.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { KEY, sendBeacon } from '../../app/static/js/usage_beacon.js';

const NOON = () => new Date('2026-01-02T12:34:56Z');
const ONE = () => new Date('2026-01-02T13:00:01Z');

/** The page, storage and navigator the beacon needs; `sent` lists the addresses it called. */
function env({ script = true, storage = new Map(), beacon = true } = {}) {
    const sent = [];
    const store = storage && {
        getItem: key => storage.get(key) ?? null,
        setItem: (key, value) => storage.set(key, value),
    };
    return {
        sent, storage,
        deps: {
            document: { getElementById: id => (script && id === 'usage-beacon' ? { dataset: { url: '/usage/script' } } : null) },
            storage: store,
            navigator: beacon ? { sendBeacon: url => { sent.push(url); return true; } } : {},
        },
    };
}

test('it sends one beacon an hour', () => {
    const e = env();
    assert.equal(sendBeacon({ ...e.deps, now: NOON }), true);
    assert.equal(sendBeacon({ ...e.deps, now: NOON }), false);
    assert.equal(e.storage.get(KEY), '2026-01-02T12');
    assert.equal(sendBeacon({ ...e.deps, now: ONE }), true);
    assert.deepEqual(e.sent, ['/usage/script', '/usage/script']);
});

test('refused storage still sends', () => {
    const e = env();
    const throwing = { getItem: () => { throw new Error('denied'); }, setItem: () => {} };
    assert.equal(sendBeacon({ ...e.deps, storage: throwing, now: NOON }), true);
    assert.equal(sendBeacon({ ...e.deps, storage: null, now: NOON }), true);
    assert.equal(e.sent.length, 2);
});

test('no script tag, or no sendBeacon, sends nothing', () => {
    const noScript = env({ script: false });
    assert.equal(sendBeacon({ ...noScript.deps, now: NOON }), false);
    const noBeacon = env({ beacon: false });
    assert.equal(sendBeacon({ ...noBeacon.deps, now: NOON }), false);
    assert.equal(noBeacon.storage.size, 0);
});
