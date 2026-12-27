// Tests of app/static/js/reading.js: new comments since the last visit, and resuming a long read. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
    KEEP_MAX, KEEP_MS, KEY, load, markNew, offerResume, prune, remember, save, setup, summarise,
} from '../../app/static/js/reading.js';
import { Document, fakeWindow, h } from './fake_dom.mjs';

function storage(values = {}) {
    const data = { ...values };
    return { data, getItem: key => (key in data ? data[key] : null), setItem: (key, value) => { data[key] = String(value); } };
}

const blocked = {
    getItem() { throw new Error('SecurityError'); },
    setItem() { throw new Error('QuotaExceededError'); },
};

const NOW = Date.parse('2026-12-17T12:00:00Z');

/** A comment as fake_dom's h() takes it. */
function comment(id, posted, { mine = false, head = true } = {}) {
    const article = ['article', { class: mine ? 'm-comment m-comment-mine' : 'm-comment' }];
    if (head) article.push(['header', { class: 'm-comment-head' }, 'name']);
    return ['li', { class: 'm-comment-item', id: `comment_${id}`, ...(posted ? { 'data-posted': posted } : {}) }, article];
}

/** A post's page with its comments; `previous` is what the storage holds from the last visit. */
function postPage({ previous = null, now = '2026-12-17T12:00:00Z', script = true, comments = [] } = {}) {
    const document = new Document();
    if (script) {
        document.body.appendChild(h(document, ['script', { id: 'm-reading-js', dataset: {
            post: '7', now, new: 'Nouveau', one: '1 nouveau', many: '{n} nouveaux', jump: 'Aller', resume: 'Reprendre',
        } }]));
    }
    const section = document.body.appendChild(h(document, ['section', { id: 'post_replies' },
        ['ol', {}, ...comments.map(c => comment(...c))]]));
    const store = storage(previous ? { [KEY]: JSON.stringify({ 7: previous }) } : {});
    return { document, section, store };
}

test('the limits are the owner\u2019s: 30 days and 500 posts', () => {
    assert.equal(KEEP_MS, 30 * 24 * 60 * 60 * 1000);
    assert.equal(KEEP_MAX, 500);
    assert.equal(KEY, 'm-reading');
});

test('load reads an object and nothing else', () => {
    assert.deepEqual(load(storage({ [KEY]: '{"1":{"t":5}}' })), { 1: { t: 5 } });
    assert.deepEqual(load(storage()), {});
    assert.deepEqual(load(storage({ [KEY]: '[1,2]' })), {});
    assert.deepEqual(load(storage({ [KEY]: 'null' })), {});
    assert.deepEqual(load(storage({ [KEY]: '{oops' })), {});
    assert.deepEqual(load(blocked), {});
});

test('prune drops old and broken entries and keeps the newest 500', () => {
    const entries = { old: { t: NOW - KEEP_MS - 1 }, edge: { t: NOW - KEEP_MS }, fresh: { t: NOW }, broken: { y: 3 }, none: null };
    assert.deepEqual(Object.keys(prune(entries, NOW)), ['fresh', 'edge']);
    const many = Object.fromEntries(Array.from({ length: 510 }, (_, i) => [String(i), { t: NOW - i }]));
    const kept = prune(many, NOW);
    assert.equal(Object.keys(kept).length, 500);
    assert.ok('0' in kept && '499' in kept && !('500' in kept));
});

test('save writes JSON, and survives blocked storage', () => {
    const store = storage();
    assert.equal(save(store, { 1: { t: 1 } }), true);
    assert.equal(store.data[KEY], '{"1":{"t":1}}');
    assert.equal(save(blocked, {}), false);
});

test('new comments are marked once, not the reader\u2019s own, not ones from before, not broken ones', () => {
    const { document, section } = postPage({ comments: [
        [1, '2026-12-17T11:00:00Z'], [2, '2026-12-17T09:00:00Z'], [3, '2026-12-17T11:30:00Z', { mine: true }],
        [4, null], [5, 'not a date'], [6, '2026-12-17T11:45:00Z', { head: false }],
    ] });
    section.querySelector('li[id="comment_6"]').children[0].remove();   // an item with no comment in it
    const found = markNew(document, section, '2026-12-17T10:00:00Z', 'New');
    assert.equal(found.count, 1);
    assert.equal(found.first.id, 'comment_1');
    const first = document.getElementById('comment_1');
    assert.ok(first.classList.contains('m-comment-new'));
    assert.equal(first.querySelector('.m-comment-new-mark').textContent, 'New');
    assert.ok(!document.getElementById('comment_2').classList.contains('m-comment-new'));
    assert.ok(!document.getElementById('comment_3').classList.contains('m-comment-new'));
    assert.deepEqual(markNew(document, section, '2026-12-17T10:00:00Z', 'New'), { count: 0, first: null }, 'once only');
    assert.deepEqual(markNew(document, section, 'garbage', 'New'), { count: 0, first: null });
});

test('a new comment without a byline is still counted', () => {
    const { document, section } = postPage({ comments: [[1, '2026-12-17T11:00:00Z', { head: false }]] });
    assert.equal(markNew(document, section, '2026-12-17T10:00:00Z', 'New').count, 1);
});

test('a swapped-in comment is itself checked', () => {
    const document = new Document();
    const item = document.body.appendChild(h(document, comment(9, '2026-12-17T11:00:00Z')));
    assert.equal(markNew(document, item, '2026-12-17T10:00:00Z', 'New').count, 1);
});

test('the summary says how many and links to the first, one line updated in place', () => {
    const { document, section } = postPage({ comments: [[1, '2026-12-17T11:00:00Z']] });
    const strings = { one: '1 new comment', many: '{n} new comments', jump: 'Go to the first' };
    assert.equal(summarise(document, section, { count: 0, first: null }, strings), null);
    assert.equal(summarise(document, null, { count: 1 }, strings), null);
    const first = document.getElementById('comment_1');
    const line = summarise(document, section, { count: 1, first }, strings);
    assert.equal(line.getAttribute('role'), 'status');
    assert.equal(section.children[0], line);
    assert.equal(line.children[0].textContent, '1 new comment');
    assert.equal(line.children[2].getAttribute('href'), '#comment_1');
    assert.equal(line.children[2].textContent, 'Go to the first');
    const again = summarise(document, section, { count: 3, first }, strings);
    assert.equal(again, line);
    assert.equal(line.children[0].textContent, '3 new comments');
    assert.equal(section.querySelectorAll('p.m-new-comments').length, 1);
});

test('remember keeps the position only past the first screen', () => {
    const win = fakeWindow({ height: 800 });
    win.scrollY = 2000.4;
    assert.deepEqual(remember({ 7: { s: 'x', y: 5 } }, '7', win, 10), { 7: { s: 'x', y: 2000, t: 10 } });
    win.scrollY = 300;
    assert.deepEqual(remember({ 7: { s: 'x', y: 5 } }, '7', win, 11), { 7: { s: 'x', t: 11 } });
    assert.deepEqual(remember({}, '8', win, 12), { 8: { t: 12 } });
});

test('resume is offered only back at the top, with no #fragment, for a position past the first screen', () => {
    const document = new Document();
    const win = fakeWindow({ height: 800 });
    assert.equal(offerResume(document, win, null, 'Go'), null);
    assert.equal(offerResume(document, win, { s: 'x' }, 'Go'), null);
    assert.equal(offerResume(document, win, { y: 500 }, 'Go'), null);
    win.scrollY = 10;
    assert.equal(offerResume(document, win, { y: 3000 }, 'Go'), null);
    win.scrollY = 0;
    win.location = { hash: '#comment_4' };
    assert.equal(offerResume(document, win, { y: 3000 }, 'Go'), null);
    win.location = { hash: '' };
    const button = offerResume(document, win, { y: 3000 }, 'Go');
    assert.equal(button.textContent, 'Go');
    assert.equal(button.type, 'button');
    assert.equal(button.parentElement, document.body);
    button.dispatch('click');
    assert.deepEqual(win.scrolledTo, { top: 3000 });
    assert.equal(button.parentElement, null, 'gone once used');
});

test('resume goes away once the reader scrolls', () => {
    const document = new Document();
    const win = fakeWindow({ height: 800 });
    const button = offerResume(document, win, { y: 3000 }, 'Go');
    win.fire('scroll');
    assert.equal(button.parentElement, null);
    assert.equal(win.scrolledTo, undefined, 'and never scrolls by itself');
});

test('setup needs its script and a post', () => {
    assert.equal(setup(new Document(), fakeWindow(), storage(), NOW), null);
    const document = new Document();
    document.body.appendChild(h(document, ['script', { id: 'm-reading-js' }]));
    assert.equal(setup(document, fakeWindow(), storage(), NOW), null);
});

test('a first visit marks nothing and records the server\u2019s time', () => {
    const { document, store } = postPage({ comments: [[1, '2026-12-17T11:00:00Z']] });
    const result = setup(document, fakeWindow(), store, NOW);
    assert.equal(result.previous, undefined);
    assert.equal(document.querySelectorAll('.m-comment-new').length, 0);
    assert.deepEqual(JSON.parse(store.data[KEY]), { 7: { s: '2026-12-17T12:00:00Z', t: NOW } });
});

test('a return marks what is new since, offers to resume, and counts comments htmx adds later', () => {
    const previous = { s: '2026-12-17T10:00:00Z', t: NOW - 1000, y: 2400 };
    const { document, section, store } = postPage({ previous, comments: [[1, '2026-12-17T11:00:00Z'], [2, '2026-12-17T09:00:00Z']] });
    const win = fakeWindow({ height: 800 });
    win.location = { hash: '' };
    const result = setup(document, win, store, NOW);
    assert.equal(result.state.count, 1);
    const line = section.querySelector('p.m-new-comments');
    assert.equal(line.children[0].textContent, '1 nouveau');
    assert.equal(document.querySelector('.m-comment-new-mark').textContent, 'Nouveau');
    assert.equal(document.querySelector('button.m-resume').textContent, 'Reprendre');
    assert.deepEqual(JSON.parse(store.data[KEY])['7'], { s: '2026-12-17T12:00:00Z', t: NOW, y: 2400 });

    const more = section.children[1].appendChild(h(document, ['div', {}, comment(3, '2026-12-17T11:50:00Z'), comment(4, '2026-12-17T11:55:00Z')]));
    more.dispatch('htmx:afterSettle');
    assert.equal(result.state.count, 3);
    assert.equal(line.children[0].textContent, '3 nouveaux');
    assert.equal(line.children[2].getAttribute('href'), '#comment_1', 'still the first on the page');

    const elsewhere = document.body.appendChild(h(document, ['div', {}, comment(5, '2026-12-17T11:58:00Z')]));
    elsewhere.dispatch('htmx:afterSettle');
    assert.equal(result.state.count, 3, 'a swap outside the comments is not theirs');
});

test('leaving saves the position; going back to the top forgets it', () => {
    const { document, store } = postPage({ previous: { s: '2026-12-17T10:00:00Z', t: NOW } });
    const win = fakeWindow({ height: 800 });
    setup(document, win, store, NOW);
    win.scrollY = 5000;
    win.fire('pagehide');
    assert.equal(JSON.parse(store.data[KEY])['7'].y, 5000);
    assert.equal(JSON.parse(store.data[KEY])['7'].s, '2026-12-17T12:00:00Z');
    win.scrollY = 0;
    document.visibilityState = 'visible';
    document.root.listeners.fire('visibilitychange', {});
    assert.equal(JSON.parse(store.data[KEY])['7'].y, 5000, 'only when hidden');
    document.visibilityState = 'hidden';
    document.root.listeners.fire('visibilitychange', {});
    assert.equal(JSON.parse(store.data[KEY])['7'].y, undefined);
});

test('a page without its comments section still records the visit', () => {
    const document = new Document();
    document.body.appendChild(h(document, ['script', { id: 'm-reading-js', dataset: { post: '7', now: 'T' } }]));
    const store = storage({ [KEY]: JSON.stringify({ 7: { s: '2026-12-17T10:00:00Z', t: NOW } }) });
    const result = setup(document, fakeWindow(), store, NOW);
    assert.equal(result.state.count, 0);
    assert.equal(JSON.parse(store.data[KEY])['7'].s, 'T');
});

test('the words fall back to English', () => {
    const document = new Document();
    document.body.appendChild(h(document, ['script', { id: 'm-reading-js', dataset: { post: '7', now: '2026-12-17T12:00:00Z' } }]));
    const section = document.body.appendChild(h(document, ['section', { id: 'post_replies' }, comment(1, '2026-12-17T11:00:00Z'), comment(2, '2026-12-17T11:10:00Z')]));
    const store = storage({ [KEY]: JSON.stringify({ 7: { s: '2026-12-17T10:00:00Z', t: NOW, y: 3000 } }) });
    const win = fakeWindow();
    setup(document, win, store, NOW);
    assert.equal(section.querySelector('p.m-new-comments').children[0].textContent, '2 new comments since your last visit');
    assert.equal(section.querySelector('p.m-new-comments').children[2].textContent, 'Go to the first');
    assert.equal(document.querySelector('.m-comment-new-mark').textContent, 'New');
    assert.equal(document.querySelector('button.m-resume').textContent, 'Continue where you left off');
    const single = new Document();
    single.body.appendChild(h(single, ['script', { id: 'm-reading-js', dataset: { post: '7', now: 'x' } }]));
    const one = single.body.appendChild(h(single, ['section', { id: 'post_replies' }, comment(1, '2026-12-17T11:00:00Z')]));
    setup(single, fakeWindow(), storage({ [KEY]: JSON.stringify({ 7: { s: '2026-12-17T10:00:00Z', t: NOW } }) }), NOW);
    assert.equal(one.querySelector('p.m-new-comments').children[0].textContent, '1 new comment since your last visit');
});

test("an element in a post's text with the script's id is not read", () => {
    const document = new Document();
    document.body.appendChild(h(document, ['div', { id: 'm-reading-js', dataset: { post: '99' } }]));
    assert.equal(setup(document, fakeWindow(), storage(), NOW), null);
});
