// Tests of app/static/js/instance_chooser.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { bySpeed, cardWords, setupInstanceChooser, speedWord, timeServer } from '../../app/static/js/instance_chooser.js';

const words = { yes: 'Yes', no: 'No', unknown: 'Unknown', new: 'New', months: '{n} months', open: 'Open',
                fast: 'Fast', medium: 'Medium', slow: 'Slow', timeout: 'Timeout', failed: 'Failed', testing: 'Testing' };
const plain = (html) => html.replace(/<[^>]*>/g, '');

test('a card says what is known, and that the rest is not', () => {
    const bare = cardWords({ domain: 'a.example' }, words, plain);
    assert.deepEqual([bare.name, bare.elevator_pitch, bare.maturity, bare.newbie, bare.age, bare.uptime, bare.language, bare.registration],
                     ['a.example', '', 'Unknown', 'No', 'Unknown', 'Unknown', 'Unknown', 'Unknown']);
    const full = cardWords({ domain: 'a.example', name: 'A', elevator_pitch: 'Nice', maturity: 'High', newbie_friendly: true, monthsmonitored: 5,
                             description: 'D', about: '<b>About</b>', sidebar: '<i>Rules</i>', uptime: '99', language: 'English',
                             registration_mode: 'RequireApplication' }, words, plain);
    assert.deepEqual(full, { name: 'A', domain: 'a.example', elevator_pitch: 'Nice', maturity: 'High', newbie: 'Yes', age: '5 months', description: 'D',
                             about: 'About', sidebar: 'Rules', uptime: '99%', language: 'English', registration: 'Open' });
    assert.equal(cardWords({ domain: 'a', monthsmonitored: 0, registration_mode: 'Open' }, words, plain).age, 'New');
});

test('speed is judged against the others', () => {
    const pings = { a: 10, b: 20, c: 30, d: 'timeout' };
    assert.deepEqual([10, 20, 30, 'timeout', 'failed', undefined].map((ping) => speedWord(ping, pings, words)),
                     ['Fast (10 ms)', 'Medium (20 ms)', 'Slow (30 ms)', 'Timeout', 'Failed', 'Testing']);
    assert.deepEqual(bySpeed([{ domain: 'd' }, { domain: 'c' }, { domain: 'x' }, { domain: 'a' }], pings).map((server) => server.domain), ['a', 'c', 'd', 'x']);
});

test('only the second answer is timed', async () => {
    const asked = [];
    let clock = 0;
    const tools = { fetch: async (url, { signal }) => { asked.push([url, signal]); clock += 7; }, now: () => clock, timeout: (ms) => ms };
    assert.equal(await timeServer('a.example', tools), 7);
    assert.deepEqual(asked, [['https://a.example/health', 3000], ['https://a.example/health2', 3000]]);
    const failing = (name) => ({ ...tools, fetch: async () => { throw Object.assign(new Error('x'), { name }); } });
    assert.equal(await timeServer('a.example', failing('TimeoutError')), 'timeout');
    assert.equal(await timeServer('a.example', failing('TypeError')), 'failed');
});

/** What cloning the server card's template gives: only the parts the script fills. */
function newCard() {
    const texts = ['name', 'domain', 'speed', 'about'].map((text) => ({ dataset: { text }, textContent: '', hidden: false }));
    const links = ['', '/auth/register'].map((link) => ({ dataset: { link }, href: '' }));
    const terms = { dataset: { href: 'tos_url' }, href: '', hidden: false };
    const logo = { src: '', hidden: false, addEventListener(type, listener) { this.fail = listener; } };
    return { texts, links, terms, logo,
             querySelectorAll: (selector) => (selector === '[data-text]' ? texts : links),
             querySelector: (selector) => ({ img: logo, '[data-href]': terms, '[data-text="speed"]': texts[2] })[selector] };
}

/**
 * The chooser's page; `answers` are the replies to its searches, in order. A server whose name has "slow" in it takes
 * longer to answer.
 */
function page(answers) {
    const on = {};
    const form = { addEventListener: (type, listener) => { on[type] = listener; } };
    const list = { dataset: { search: '/search' }, cards: [], replaceChildren() { this.cards = []; },
                   append(card) { this.cards = [...this.cards.filter((other) => other !== card), card]; } };
    const status = { dataset: { loading: 'Loading', error: 'Error', none: 'None' }, textContent: '' };
    const template = { dataset: words, content: { firstElementChild: { cloneNode: newCard } } };
    const parts = { begin_searching: form, 'search-results': list, 'chooser-status': status, 'server-card': template };
    const asked = [];
    const timers = [];
    let clock = 0;
    const tools = {
        fetch: async (url) => {
            if (url.startsWith('/search')) { asked.push(url); return answers.shift(); }
            clock += url.includes('slow') ? 50 : 5;
            return {};
        },
        now: () => clock, timeout: () => null, plain,
        entries: () => [['q', ''], ['newbie', 'yes'], ['nsfw', 'all']],
        setTimeout: (run, ms) => { timers.push([run, ms]); return timers.length; }, clearTimeout: () => {},
    };
    return { list, status, on, asked, timers, ready: setupInstanceChooser({ getElementById: (id) => parts[id] }, tools) };
}

const answer = (...result) => ({ ok: true, json: async () => ({ result }) });

test('any other page is left alone', () => {
    assert.equal(setupInstanceChooser({ getElementById: () => null }), null);
});

test('the servers are listed with their own links, and only safe ones', async () => {
    const { list, status, asked, ready } = page([answer(
        { domain: 'a.example', name: 'A', about: '<b>Hi</b>', logo_url: 'https://a.example/l.png', tos_url: 'https://a.example/tos' },
        { domain: 'b.example', tos_url: 'javascript:alert(1)' })]);
    await ready;
    assert.deepEqual(asked, ['/search?newbie=yes']);
    assert.equal(status.textContent, '');
    const a = list.cards.find((card) => card.texts[1].textContent === 'a.example');
    const b = list.cards.find((card) => card.texts[1].textContent === 'b.example');
    assert.deepEqual(a.links.map((link) => link.href), ['https://a.example', 'https://a.example/auth/register']);
    assert.deepEqual([a.texts[3].textContent, a.terms.href, a.terms.hidden, a.logo.src], ['Hi', 'https://a.example/tos', false, 'https://a.example/l.png']);
    a.logo.fail();
    assert.equal(a.logo.hidden, true);
    assert.deepEqual([b.texts[3].hidden, b.terms.href, b.terms.hidden, b.logo.hidden], [true, '', true, true]);
    assert.match(a.texts[2].textContent, /ms\)$/);
});

test('typing searches after a pause, submitting at once, and the latest answer wins', async () => {
    let release;
    const slow = new Promise((resolve) => { release = resolve; });
    const { list, status, on, asked, timers, ready } = page([slow, answer(), answer({ domain: 'late.example' })]);
    let kept = false;
    await on.submit({ preventDefault() { kept = true; } });
    assert.ok(kept);
    assert.equal(status.textContent, 'None');
    release(answer({ domain: 'old.example' }));
    await ready;
    assert.equal(list.cards.length, 0);
    on.input();
    assert.equal(timers[0][1], 300);
    await timers[0][0]();
    assert.equal(asked.length, 3);
    assert.equal(list.cards[0].texts[1].textContent, 'late.example');
});

test('a search that fails is said to have', async () => {
    const { status, ready } = page([{ ok: false, status: 500 }]);
    await ready;
    assert.equal(status.textContent, 'Error');
});

test('a search that fails late says nothing over the one after it', async () => {
    let release;
    const slow = new Promise((resolve) => { release = resolve; });
    const { status, on, ready } = page([slow, answer()]);
    await on.submit({ preventDefault() {} });
    release({ ok: false, status: 500 });
    await ready;
    assert.equal(status.textContent, 'None');
});
