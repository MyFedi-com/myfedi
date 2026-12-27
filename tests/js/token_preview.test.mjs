// Tests of app/static/js/token_preview.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { CLASS_ROLES, LIST_MAX, LIVE_ID, applySet, audit, compileUrl, label, listElements, ownRoles, rolesOf,
    setupBridge, summarise } from '../../app/static/js/token_preview.js';

function classList(names = []) {
    const set = new Set(names);
    return { contains: name => set.has(name), add: name => set.add(name), remove: name => set.delete(name), set };
}

function element({ tag = 'DIV', roles = null, classes = [], text = '', aria = null, parent = null } = {}) {
    return {
        tagName: tag, textContent: text, parentElement: parent, classList: classList(classes),
        getAttribute: name => (name === 'data-token-role' ? roles : name === 'aria-label' ? aria : null),
    };
}

/**
 * A previewed page; `created` records what the script makes and where it puts it, and `all` is what querySelectorAll
 * finds.
 */
function documentWith({ link = true, live = null, all = [] } = {}) {
    const created = [];
    const listeners = {};
    const preview = link ? { getAttribute: () => '/tokens/preview/abc/draft.css', disabled: false,
        after: node => { created.push(['after', node]); } } : null;
    const nodes = { 'm-token-preview': preview, [LIVE_ID]: live };
    const document = {
        nodes, created, listeners,
        querySelector: selector => {
            const [tag, id] = selector.split('#');
            assert.ok(['link', 'style', 'script'].includes(tag), selector);
            return nodes[id] || null;
        },
        querySelectorAll: selector => {
            if (selector === '.m-token-selected') {
                return all.filter(node => node.classList.contains('m-token-selected'));
            }
            assert.match(selector, /data-token-role/);
            return all;
        },
        createElement: tag => { const node = { tag, id: '', textContent: '' }; created.push(['create', node]); return node; },
        head: { append: node => created.push(['head', node]) },
        addEventListener: (type, fn) => { listeners[type] = fn; },
        removeEventListener: (type, fn) => { if (listeners[type] === fn) delete listeners[type]; },
    };
    return document;
}

test('roles come from data-token-role, then the class table, then a link', () => {
    assert.deepEqual(ownRoles(element({ roles: 'surface  text' })), ['surface', 'text']);
    assert.deepEqual(ownRoles(element({ classes: ['m-button'] })), ['accent', 'accent-text']);
    assert.deepEqual(ownRoles(element({ classes: ['m-chip', 'm-flair-3'] })), ['flair-3', 'text']);
    assert.deepEqual(ownRoles(element({ tag: 'A' })), ['link']);
    assert.deepEqual(ownRoles(element()), []);
    assert.deepEqual(ownRoles({ tagName: 'SPAN' }), []);   // no attributes, no classes
    assert.ok(CLASS_ROLES.length > 8);
});

test('the nearest element with roles, or none', () => {
    const card = element({ classes: ['m-card'] });
    const inner = element({ parent: card });
    assert.deepEqual(rolesOf(inner), { element: card, roles: ['surface-raised', 'border'] });
    assert.deepEqual(rolesOf(element()), { element: null, roles: [] });
});

test('a label is the tag and a short text', () => {
    assert.equal(label(element({ tag: 'BUTTON', aria: 'Join' })), 'button: Join');
    assert.equal(label(element({ text: '  a\n  b ' })), 'div: a b');
    assert.equal(label(element()), 'div');
    assert.equal(label(element({ text: 'x'.repeat(100) })).length, 'div: '.length + 60);
});

test('the compile address sits beside the draft stylesheet', () => {
    assert.equal(compileUrl(documentWith()), '/tokens/preview/abc/compile');
    assert.equal(compileUrl(documentWith({ link: false })), null);
});

test('applying a set swaps in the server\'s CSS', async () => {
    const document = documentWith();
    const calls = [];
    const fetch = async (url, options) => { calls.push([url, options]); return { ok: true, text: async () => ':root{}' }; };
    assert.deepEqual(await applySet(document, fetch, { density: 1 }), { type: 'applied' });
    assert.equal(calls[0][0], '/tokens/preview/abc/compile');
    assert.equal(calls[0][1].credentials, 'omit');
    assert.equal(calls[0][1].body, '{"density":1}');
    const style = document.created.find(([kind]) => kind === 'create')[1];
    assert.equal(style.id, LIVE_ID);
    assert.equal(style.textContent, ':root{}');
    assert.equal(document.nodes['m-token-preview'].disabled, true);
    const live = { textContent: '' };
    const again = documentWith({ live });
    await applySet(again, fetch, {});
    assert.equal(live.textContent, ':root{}');
    assert.equal(again.created.length, 0);
});

test('a set that cannot be applied says why', async () => {
    assert.deepEqual(await applySet(documentWith({ link: false }), null, {}),
        { type: 'failed', failures: ['this page has no previewed layer'] });
    assert.deepEqual(await applySet(documentWith(), async () => { throw new Error('offline'); }, {}),
        { type: 'failed', failures: ['the preview could not reach the site'] });
    const refusing = body => async () => ({ ok: false, json: body });
    assert.deepEqual(await applySet(documentWith(), refusing(async () => ({ failures: ['density: bad'] })), {}),
        { type: 'failed', failures: ['density: bad'] });
    assert.deepEqual(await applySet(documentWith(), refusing(async () => ({ failures: 'x' })), {}),
        { type: 'failed', failures: ['refused'] });
    assert.deepEqual(await applySet(documentWith(), refusing(async () => { throw new Error('not json'); }), {}),
        { type: 'failed', failures: ['refused'] });
});

test('the selectable elements are listed, at most LIST_MAX', () => {
    const many = Array.from({ length: LIST_MAX + 5 }, () => element({ classes: ['m-card'] }));
    const listed = listElements(documentWith({ all: many }));
    assert.equal(listed.length, LIST_MAX);
    assert.deepEqual(listed[3], { index: 3, roles: ['surface-raised', 'border'], label: 'div' });
});

test('axe results are summarised', () => {
    const results = { violations: [{ id: 'color-contrast', impact: 'serious', help: 'Contrast',
        nodes: Array.from({ length: 7 }, (_, n) => ({ target: [`#a${n}`] })) }] };
    assert.deepEqual(summarise(results), [{ id: 'color-contrast', impact: 'serious', help: 'Contrast', nodes: 7,
        targets: ['#a0', '#a1', '#a2', '#a3', '#a4'] }]);
});

test('axe is loaded once, then run', async () => {
    const run = async (document, options) => { assert.deepEqual(options, { resultTypes: ['violations'] }); return { violations: [] }; };
    const loaded = { axe: { run } };
    assert.deepEqual(await audit(loaded, documentWith(), '/axe.js'), { type: 'audit', violations: [] });
    const window = {};
    const document = documentWith();
    const pending = audit(window, document, '/axe.js');
    const script = document.created.find(([kind]) => kind === 'head')[1];
    assert.equal(script.src, '/axe.js');
    window.axe = { run };
    script.onload();
    assert.deepEqual(await pending, { type: 'audit', violations: [] });
    const failing = documentWith();
    const refused = audit({}, failing, '/axe.js');
    failing.created.find(([kind]) => kind === 'head')[1].onerror();
    await assert.rejects(refused, /axe-core did not load/);
});

/** A preview framed by the customizer: `sent` is what it posts to its parent, and from() posts a message to it. */
function framed({ all = [], axe = null } = {}) {
    const sent = [];
    const listeners = {};
    const parent = { postMessage: (message, origin) => sent.push([message, origin]) };
    const window = { parent, addEventListener: (type, fn) => { listeners[type] = fn; }, axe };
    const document = documentWith({ all });
    document.nodes['m-token-bridge'] = { dataset: { origin: 'https://customizer.example', axe: '/axe.js' } };
    const fetch = async () => ({ ok: true, text: async () => ':root{}' });
    const receive = setupBridge(window, document, fetch);
    const from = (data, origin = 'https://customizer.example', source = parent) => receive({ data, origin, source });
    return { sent, window, document, receive, from, listeners };
}

const settle = () => new Promise(resolve => setTimeout(resolve, 0));

test('the bridge starts only framed, on a preview', () => {
    const lone = documentWith();
    assert.equal(setupBridge({ parent: null }, lone, null), null);   // no bridge script
    lone.nodes['m-token-bridge'] = { dataset: { origin: 'https://customizer.example' } };
    const window = {};
    window.parent = window;   // not framed
    assert.equal(setupBridge(window, lone, null), null);
    const { sent, listeners, receive } = framed();
    assert.deepEqual(sent, [[{ type: 'ready' }, 'https://customizer.example']]);
    assert.equal(listeners.message, receive);
});

test('only the framing customizer is heard', async () => {
    const { sent, from } = framed();
    from({ type: 'list' }, 'https://evil.example');
    from({ type: 'list' }, 'https://customizer.example', {});
    from(null);
    from({ type: 3 });
    from({ type: 'toString' });
    from({ type: 'nonesuch' });
    await settle();
    assert.equal(sent.length, 1);   // only "ready"
});

test('tokens are applied and answered', async () => {
    const { sent, from } = framed();
    from({ type: 'tokens', set: {} });
    await settle();
    assert.deepEqual(sent[1], [{ type: 'applied' }, 'https://customizer.example']);
});

test('select mode outlines and a click selects', () => {
    const card = element({ classes: ['m-card'] });
    const plain = element();
    const { sent, from, document } = framed({ all: [card] });
    from({ type: 'select-mode', on: true });
    const { mouseover, click } = document.listeners;
    mouseover({ target: card });
    assert.ok(card.classList.contains('m-token-hover'));
    mouseover({ target: plain });
    assert.ok(!card.classList.contains('m-token-hover'));
    mouseover({ target: card });
    let prevented = 0;
    const event = target => ({ target, preventDefault: () => prevented++, stopPropagation: () => prevented++ });
    click(event(card));
    assert.equal(prevented, 2);
    assert.ok(card.classList.contains('m-token-selected'));
    assert.deepEqual(sent.at(-1)[0], { type: 'selected', roles: ['surface-raised', 'border'], label: 'div' });
    click(event(plain));   // nothing themable: nothing reported, the old selection cleared
    assert.ok(!card.classList.contains('m-token-selected'));
    assert.equal(sent.length, 2);
    from({ type: 'select-mode', on: false });
    assert.ok(!card.classList.contains('m-token-hover'));
    assert.equal(document.listeners.mouseover, undefined);
    from({ type: 'select-mode', on: false });   // already off, nothing hovered
});

test('the list, and selecting from it by keyboard', () => {
    const button = element({ classes: ['m-button'], text: 'Join' });
    const { sent, from } = framed({ all: [button] });
    from({ type: 'select', index: 0 });   // nothing listed yet
    from({ type: 'list' });
    assert.deepEqual(sent.at(-1)[0], { type: 'elements', elements: [{ index: 0, roles: ['accent', 'accent-text'], label: 'div: Join' }] });
    from({ type: 'select', index: '0' });
    from({ type: 'select', index: 5 });
    assert.equal(sent.length, 2);
    from({ type: 'select', index: 0 });
    assert.equal(sent.at(-1)[0].type, 'selected');
});

test('an audit answers its results, or why it failed', async () => {
    const ok = framed({ axe: { run: async () => ({ violations: [] }) } });
    ok.from({ type: 'audit' });
    await settle();
    assert.deepEqual(ok.sent.at(-1)[0], { type: 'audit', violations: [] });
    const broken = framed({ axe: { run: async () => { throw new Error('boom'); } } });
    broken.from({ type: 'audit' });
    await settle();
    assert.deepEqual(broken.sent.at(-1)[0], { type: 'audit-failed', reason: 'boom' });
});
