// Tests of app/static/js/compose_drafts.js: unsent text kept in the browser's storage. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
    CARRY_PREFIX, MAX_AGE_MS, PREFIX, clearAll, draftFields, keyFor, load, restoreCarried, save, setupCarry,
    setupDrafts, storageOf, sweep, unsent,
} from '../../app/static/js/compose_drafts.js';

// A Storage: keys in insertion order, as length and key(i) walk them.
class Store {
    constructor(entries = {}) { this.map = new Map(Object.entries(entries)); }
    get length() { return this.map.size; }
    key(i) { return [...this.map.keys()][i] ?? null; }
    getItem(key) { return this.map.has(key) ? this.map.get(key) : null; }
    setItem(key, value) { this.map.set(key, String(value)); }
    removeItem(key) { this.map.delete(key); }
}

/** A storage that refuses every write. */
class FullStore extends Store {
    setItem() { throw new Error('QuotaExceededError'); }
}

/** Listeners by event name; fire() calls them and returns the event. */
class Listening {
    constructor() { this.listeners = {}; }
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
    fire(type, event = {}) { (this.listeners[type] || []).forEach(fn => fn(event)); return event; }
}

class Field extends Listening {
    constructor(id, value = '') {
        super();
        this.id = id;
        this.value = value;
        this.defaultValue = value;
        this.isConnected = true;
    }
    type(value) { this.value = value; this.fire('input'); }
}

/** A form whose fields are found by the selectors the script uses. */
class Form extends Listening {
    constructor({ body, title, reply, method = 'post' } = {}) {
        super();
        this.parts = { 'textarea#body': body, 'input#title': title, 'textarea[id^="textarea_in_reply_to_"]': reply };
        this.method = method;
    }
    querySelector(selector) { return this.parts[selector] || null; }
    getAttribute(name) { return name === 'method' ? this.method : null; }
}

class Doc extends Listening {
    constructor({ forms = [], byId = {}, links = [] } = {}) {
        super();
        this.forms = forms;
        this.byId = byId;
        this.links = links;
    }
    querySelectorAll(selector) { return selector === 'form' ? this.forms : this.links; }
    getElementById(id) { return this.byId[id] || null; }
}

/** A window with fake storages. */
function win({ local = new Store(), session = new Store(), pathname = '/post/7' } = {}) {
    const w = new Listening();
    w.localStorage = local;
    w.sessionStorage = session;
    w.location = { pathname };
    return w;
}

const NOW = 1_800_000_000_000;
/** A draft as the script stores it. */
const stored = (value, t = NOW) => JSON.stringify({ v: value, t });

test('storageOf returns a storage that accepts a write', () => {
    const store = new Store();
    assert.equal(storageOf({ localStorage: store }, 'localStorage'), store);
    assert.equal(store.length, 0, 'the probe is removed');
});

test('storageOf returns null when reading the storage throws or writing to it does', () => {
    const refusing = {};
    Object.defineProperty(refusing, 'localStorage', { get() { throw new Error('SecurityError'); } });
    assert.equal(storageOf(refusing, 'localStorage'), null);
    assert.equal(storageOf({ localStorage: new FullStore() }, 'localStorage'), null);
});

test('keyFor names the page and the field', () => {
    assert.equal(keyFor('/post/7', { id: 'body' }), PREFIX + '/post/7#body');
});

test('draftFields finds the body and its title, or an inline reply box, or nothing', () => {
    const body = new Field('body');
    const title = new Field('title');
    const reply = new Field('textarea_in_reply_to_9');
    assert.deepEqual(draftFields(new Form({ body, title })), [body, title]);
    assert.deepEqual(draftFields(new Form({ body })), [body]);
    assert.deepEqual(draftFields(new Form({ title })), [], 'a title alone is some other form');
    assert.deepEqual(draftFields(new Form({ reply })), [reply]);
    assert.deepEqual(draftFields(new Form()), []);
});

test('save keeps text with its time, forgets blank text, and survives a full storage', () => {
    const store = new Store();
    save(store, 'k', 'hello', NOW);
    assert.deepEqual(JSON.parse(store.getItem('k')), { v: 'hello', t: NOW });
    save(store, 'k', '   ', NOW);
    assert.equal(store.getItem('k'), null);
    assert.doesNotThrow(() => save(new FullStore(), 'k', 'hello', NOW));
});

test('load returns a fresh draft and drops a stale, unreadable or foreign one', () => {
    const store = new Store({
        fresh: stored('kept', NOW - MAX_AGE_MS),
        stale: stored('old', NOW - MAX_AGE_MS - 1),
        broken: '{not json',
        foreign: JSON.stringify({ text: 'someone else' }),
    });
    assert.equal(load(store, 'missing', NOW), null);
    assert.equal(load(store, 'fresh', NOW), 'kept');
    for (const key of ['stale', 'broken', 'foreign']) {
        assert.equal(load(store, key, NOW), null);
        assert.equal(store.getItem(key), null, key + ' is removed');
    }
});

test('sweep drops only our stale drafts', () => {
    const store = new Store({
        [PREFIX + 'a']: stored('new'),
        [PREFIX + 'b']: stored('old', NOW - MAX_AGE_MS - 1),
        other: stored('old', NOW - MAX_AGE_MS - 1),
    });
    sweep(store, NOW);
    assert.deepEqual([...store.map.keys()], [PREFIX + 'a', 'other']);
});

test('sweep skips a key the storage cannot name', () => {
    const store = new Store({ [PREFIX + 'a']: stored('new') });
    store.key = () => null;
    assert.doesNotThrow(() => sweep(store, NOW));
    assert.equal(store.length, 1);
});

test('clearAll removes every draft and nothing else', () => {
    const store = new Store({ [PREFIX + 'a']: 'x', [PREFIX + 'b']: 'y', theme: 'dark' });
    clearAll(store);
    assert.deepEqual([...store.map.keys()], ['theme']);
});

test('unsent is true only for changed, non-blank text still on the page', () => {
    const field = new Field('body', 'as loaded');
    assert.equal(unsent(field), false);
    field.value = 'typed';
    assert.equal(unsent(field), true);
    field.value = '  ';
    assert.equal(unsent(field), false);
    field.value = 'typed';
    field.isConnected = false;
    assert.equal(unsent(field), false);
});

test('a post-type link carries the four fields that exist and reports it', () => {
    const link = new Listening();
    const session = new Store();
    const doc = new Doc({ links: [link], byId: { title: new Field('title', 'T'), body: new Field('body', 'B'.repeat(10_000)) } });
    let told = 0;
    setupCarry(doc, session, () => { told += 1; });

    link.fire('click');

    assert.equal(session.getItem(CARRY_PREFIX + 'title'), 'T');
    assert.equal(session.getItem(CARRY_PREFIX + 'body').length, 10_000, 'far past the 4 KB a cookie holds');
    assert.equal(session.getItem(CARRY_PREFIX + 'tags'), null);
    assert.equal(told, 1);
});

test('a refused carry does not report success', () => {
    const link = new Listening();
    const doc = new Doc({ links: [link], byId: { body: new Field('body', 'B') } });
    let told = 0;
    setupCarry(doc, new FullStore(), () => { told += 1; });
    link.fire('click');
    assert.equal(told, 0);
    setupCarry(new Doc({ links: [link] }), new Store());
    assert.doesNotThrow(() => link.fire('click'), 'the default callback');
});

test('restoreCarried fills the composer once and only on the composer', () => {
    const session = new Store({ [CARRY_PREFIX + 'body']: 'carried', [CARRY_PREFIX + 'tags']: '', [CARRY_PREFIX + 'title']: 'gone' });
    const body = new Field('body');
    assert.equal(restoreCarried(new Doc({ byId: { body } }), session), false, 'no #type_of_post');
    assert.equal(body.value, '');

    const doc = new Doc({ byId: { type_of_post: {}, body, tags: new Field('tags') } });
    assert.equal(restoreCarried(doc, session), true);
    assert.equal(body.value, 'carried');
    assert.equal(session.length, 0, 'taken, including the title with no field to go to');
    assert.equal(restoreCarried(doc, session), false, 'nothing left the second time');
});

test('an empty field gets its draft back, and typing saves it', () => {
    const local = new Store({ [PREFIX + '/post/7#body']: stored('half a comment') });
    const body = new Field('body');
    setupDrafts(new Doc({ forms: [new Form({ body })] }), win({ local }), () => NOW);

    assert.equal(body.value, 'half a comment');
    body.type('half a comment, finished');
    assert.equal(load(local, PREFIX + '/post/7#body', NOW), 'half a comment, finished');
});

test('a field the page filled is not overwritten or saved; one changed before scripts ran is saved', () => {
    const local = new Store({ [PREFIX + '/post/7#body']: stored('older draft') });
    const body = new Field('body', 'the post being edited');
    const title = new Field('title', 'carried title');
    title.defaultValue = '';
    setupDrafts(new Doc({ forms: [new Form({ body, title })] }), win({ local }), () => NOW);

    assert.equal(body.value, 'the post being edited');
    assert.equal(load(local, PREFIX + '/post/7#body', NOW), 'older draft', 'left alone');
    assert.equal(load(local, PREFIX + '/post/7#title', NOW), 'carried title');
});

test('the composer restores carried fields before looking for drafts', () => {
    const local = new Store({ [PREFIX + '/c/x/submit#body']: stored('stale draft') });
    const session = new Store({ [CARRY_PREFIX + 'body']: 'carried body' });
    const body = new Field('body');
    const doc = new Doc({ forms: [new Form({ body })], byId: { type_of_post: {}, body } });
    setupDrafts(doc, win({ local, session, pathname: '/c/x/submit' }), () => NOW);

    assert.equal(body.value, 'carried body');
    assert.equal(load(local, PREFIX + '/c/x/submit#body', NOW), 'carried body');
});

test('sending the form forgets its drafts and leaving does not ask', () => {
    const local = new Store();
    const body = new Field('body');
    const form = new Form({ body });
    const w = win({ local });
    setupDrafts(new Doc({ forms: [form] }), w, () => NOW);
    body.type('ready');

    form.fire('submit');

    assert.equal(local.getItem(PREFIX + '/post/7#body'), null);
    const event = w.fire('beforeunload', { preventDefault() { this.prevented = true; } });
    assert.equal(event.prevented, undefined);
});

test('a form that is not posted gets no submit handling', () => {
    const form = new Form({ body: new Field('body'), method: 'get' });
    setupDrafts(new Doc({ forms: [form] }), win(), () => NOW);
    assert.equal(form.listeners.submit, undefined);
    const nameless = new Form({ body: new Field('body'), method: null });
    setupDrafts(new Doc({ forms: [nameless] }), win(), () => NOW);
    assert.equal(nameless.listeners.submit, undefined);
});

test('leaving with unsent text asks; leaving with none does not', () => {
    const body = new Field('body');
    const w = win();
    setupDrafts(new Doc({ forms: [new Form({ body })] }), w, () => NOW);
    const ask = () => w.fire('beforeunload', { preventDefault() { this.prevented = true; } });

    assert.equal(ask().prevented, undefined);
    body.type('unsent');
    const event = ask();
    assert.equal(event.prevented, true);
    assert.equal(event.returnValue, '');
});

test('a carried post-type switch does not ask, since nothing is lost', () => {
    const link = new Listening();
    const body = new Field('body');
    const w = win();
    setupDrafts(new Doc({ forms: [new Form({ body })], links: [link], byId: { body } }), w, () => NOW);
    body.type('carried along');

    link.fire('click');

    assert.equal(w.fire('beforeunload', { preventDefault() { this.prevented = true; } }).prevented, undefined);
});

test('a reply box swapped away by htmx has its draft forgotten; one still showing keeps it', () => {
    const local = new Store();
    const sent = new Field('textarea_in_reply_to_1');
    const previewed = new Field('textarea_in_reply_to_2');
    const doc = new Doc({ forms: [new Form({ reply: sent, method: null }), new Form({ reply: previewed, method: null })] });
    const drafts = setupDrafts(doc, win({ local }), () => NOW);
    sent.type('sent reply');
    previewed.type('previewed reply');

    sent.isConnected = false;
    doc.fire('htmx:afterSettle');

    assert.equal(local.getItem(PREFIX + '/post/7#textarea_in_reply_to_1'), null);
    assert.equal(load(local, PREFIX + '/post/7#textarea_in_reply_to_2', NOW), 'previewed reply');
    assert.deepEqual(drafts.tracked, [previewed]);
});

test('reply boxes that arrive later are tracked once', () => {
    const doc = new Doc();
    const drafts = setupDrafts(doc, win(), () => NOW);
    const form = new Form({ reply: new Field('textarea_in_reply_to_3'), method: null });
    doc.forms.push(form, new Form());

    doc.fire('htmx:load');
    doc.fire('htmx:load');

    assert.equal(drafts.tracked.length, 1);
});

test('logging out clears every draft; other clicks do not', () => {
    const local = new Store({ [PREFIX + '/post/7#body']: stored('private words') });
    const doc = new Doc();
    setupDrafts(doc, win({ local }), () => NOW);
    const target = href => ({ closest: selector => (selector === 'a[href$="/auth/logout"]' && href.endsWith('/auth/logout') ? {} : null) });

    doc.fire('click', { target: target('/post/7') });
    doc.fire('click', { target: {} });
    doc.fire('click', { target: null });
    assert.equal(local.length, 1);

    doc.fire('click', { target: target('/auth/logout') });
    assert.equal(local.length, 0);
});

test('with no storage at all, leaving still asks and nothing throws', () => {
    const refusing = new Listening();
    Object.defineProperty(refusing, 'localStorage', { get() { throw new Error('SecurityError'); } });
    Object.defineProperty(refusing, 'sessionStorage', { get() { throw new Error('SecurityError'); } });
    refusing.location = { pathname: '/post/7' };
    const body = new Field('body');
    const reply = new Field('textarea_in_reply_to_4');
    const form = new Form({ body });
    const doc = new Doc({ forms: [form, new Form({ reply, method: null })] });
    setupDrafts(doc, refusing, () => NOW);

    body.type('typed');
    assert.equal(refusing.fire('beforeunload', { preventDefault() { this.prevented = true; } }).prevented, true);
    reply.isConnected = false;
    assert.doesNotThrow(() => doc.fire('htmx:afterSettle'));
    assert.doesNotThrow(() => doc.fire('click', { target: { closest: () => ({}) } }));
    assert.doesNotThrow(() => form.fire('submit'));
});

test('the default clock is the real one', () => {
    const local = new Store();
    const body = new Field('body');
    setupDrafts(new Doc({ forms: [new Form({ body })] }), win({ local }));
    body.type('now');
    const { t } = JSON.parse(local.getItem(PREFIX + '/post/7#body'));
    assert.ok(Math.abs(Date.now() - t) < 60_000);
});
