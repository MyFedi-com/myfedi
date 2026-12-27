// Tests of the classic reaction picker in app/static/js/scripts.js (setupReactionDialog): one delegated click handler
// sends any emoji, search results included, and the search box fetches results as the member types, in place of the
// category grid. Run: npm run test:js.
//
// scripts.js is a classic script, so it runs in a vm context with a small fake document, as in scripts_compat.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../../app/static/js/scripts.js', import.meta.url), 'utf8');

function fake(props = {}) {
    const listeners = {};
    const classes = new Set(props.classes || []);
    return {
        style: {}, dataset: {}, value: '', innerHTML: '', attributes: {}, ...props,
        classList: { contains: c => classes.has(c), add: c => classes.add(c), remove: c => classes.delete(c) },
        getAttribute(name) { return this.attributes[name] ?? null; },
        addEventListener: (name, handler) => { listeners[name] = handler; },
        dispatchEvent(event) { listeners[event.type]?.(event); },
        fire: (name, event = {}) => listeners[name]({ preventDefault() {}, stopPropagation() {}, ...event }),
        listeners,
    };
}

const flush = () => new Promise(resolve => setImmediate(resolve));

/**
 * A page with a reaction button and the picker's dialog. `answers` maps a URL to the body fetched from it, `timers`
 * holds the delayed functions, and shown() names the grids on show.
 */
function picker() {
    const requests = [];
    const timers = [];
    const answers = {};
    const grids = ['favourites', 'popular', 'search'].map(category => fake({ attributes: { 'data-category': category } }));
    const tabs = ['favourites', 'popular'].map(category => fake({ dataset: { category }, classes: category === 'favourites' ? ['active'] : [] }));
    const input = fake({ id: 'emoji_picker_search', dataset: { url: '/emoji/search' } });
    const results = fake();
    const wrapper = fake({ contains: () => true });
    const contents = fake();
    contents.querySelector = selector => ({
        '.emoji-picker': wrapper, '#emoji_picker_search': input, '.emoji-search-results': results,
        '.emoji-category.active': tabs.find(tab => tab.classList.contains('active')),
    })[selector] ?? null;
    contents.querySelectorAll = selector => ({ '.emoji-grid': grids, '.emoji-category': tabs })[selector] ?? [];
    const dialog = fake({ open: false, showModal() { this.open = true; }, close() { this.open = false; } });
    const trigger = fake({ attributes: { 'data-id': '7', 'data-target': 'post' } });
    const reactions = fake();
    const elements = { reaction_dialog: dialog, reaction_dialog_contents: contents, post_reactions_7: reactions };
    const document = {
        getElementById: id => elements[id] || null,
        querySelectorAll: selector => (selector === '.reaction_button' ? [trigger] : []),
        querySelector: () => ({ getAttribute: () => 'token' }),
        addEventListener() {},
    };
    const fetch = (url, options = {}) => {
        requests.push({ url, options });
        const body = answers[url] ?? '';
        return Promise.resolve({ ok: !url.includes('broken'), text: () => Promise.resolve(body) });
    };
    const context = vm.createContext({
        document, window: { addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) },
        fetch, FormData: class { constructor() { this.fields = {}; } append(k, v) { this.fields[k] = v; } },
        Event: class { constructor(type) { this.type = type; } },
        navigator: { userAgent: 'node' }, localStorage: { getItem: () => null, setItem() {} },
        location: { href: '/' }, setInterval: () => 0, clearInterval() {}, Intl,
        MutationObserver: class { observe() {} disconnect() {} },
        IntersectionObserver: class { observe() {} disconnect() {} },
        console: { log() {}, error() {} },
        setTimeout: fn => { timers.push(fn); return timers.length; }, clearTimeout() {},
    });
    vm.runInContext(source, context);
    vm.runInContext('setupReactionDialog()', context);
    answers['/post/7/emoji_list'] = '<grids>';
    return { trigger, dialog, contents, wrapper, input, results, grids, tabs, requests, timers, answers, reactions,
             shown: () => grids.filter(grid => grid.style.display === 'grid').map(grid => grid.getAttribute('data-category')) };
}

async function opened() {
    const page = picker();
    page.trigger.fire('click');
    await flush();
    return page;
}

test('opening the picker wraps its contents, so one click handler serves every emoji', async () => {
    const page = await opened();
    assert.equal(page.dialog.open, true);
    assert.equal(page.contents.innerHTML, '<div class="emoji-picker"><grids></div>');
    assert.ok(page.wrapper.listeners.click);
});

test('a custom emoji is sent by its data-emoji token, and the reactions are replaced', async () => {
    const page = await opened();
    page.answers['/post/7/emoji_set'] = '<reactions>';
    const button = { dataset: { emoji: ':blobcat:' }, textContent: '', querySelector: () => null };
    page.wrapper.fire('click', { target: { closest: () => button } });
    await flush();
    const sent = page.requests.at(-1);
    assert.equal(sent.url, '/post/7/emoji_set');
    assert.equal(sent.options.body.fields.emoji, ':blobcat:');
    assert.equal(page.reactions.innerHTML, '<reactions>');
    assert.equal(page.dialog.open, false);
});

test('a Unicode emoji is sent by its text, and a click elsewhere sends nothing', async () => {
    const page = await opened();
    const count = page.requests.length;
    page.wrapper.fire('click', { target: { closest: () => null } });
    assert.equal(page.requests.length, count);
    page.wrapper.fire('click', { target: { closest: () => ({ dataset: {}, textContent: ' 👍 ', querySelector: () => null }) } });
    assert.equal(page.requests.at(-1).options.body.fields.emoji, '👍');
});

test('typing searches after a pause, and the results take the grid\'s place', async () => {
    const page = await opened();
    page.answers['/emoji/search?q=blob%20cat'] = '<results>';
    page.input.value = ' blob cat ';
    page.input.fire('input');
    assert.equal(page.requests.at(-1).url, '/post/7/emoji_list');   // nothing yet: it waits for the pause
    page.timers.at(-1)();
    await flush();
    assert.equal(page.requests.at(-1).url, '/emoji/search?q=blob%20cat');
    assert.equal(page.results.innerHTML, '<results>');
    assert.deepEqual(page.shown(), ['search']);
});

test('an earlier keystroke\'s late answer does not replace a later one\'s', async () => {
    const page = await opened();
    page.answers['/emoji/search?q=b'] = '<old>';
    page.input.value = 'b';
    page.input.fire('input');
    const first = page.timers.at(-1);
    page.input.value = '';
    page.input.fire('input');   // cleared before the first answer came
    first();
    await flush();
    assert.equal(page.results.innerHTML, '');
    assert.deepEqual(page.shown(), ['favourites']);
});

test('emptying the box brings back the chosen category, and Enter never submits', async () => {
    const page = await opened();
    page.input.value = 'cat';
    page.input.fire('input');
    page.timers.at(-1)();
    await flush();
    let prevented = false;
    page.input.fire('keydown', { key: 'Enter', preventDefault: () => { prevented = true; } });
    assert.equal(prevented, true);
    page.input.fire('keydown', { key: 'a', preventDefault: () => assert.fail('only Enter') });
    page.input.value = '  ';
    page.input.fire('input');
    assert.deepEqual(page.shown(), ['favourites']);
    assert.equal(page.results.innerHTML, '');
});

test('choosing a category clears the search box', async () => {
    const page = await opened();
    page.input.value = 'cat';
    page.tabs[1].fire('click');
    assert.equal(page.input.value, '');
    assert.deepEqual(page.shown(), ['popular']);
    page.tabs[0].fire('click');   // an empty box is left alone
    assert.deepEqual(page.shown(), ['favourites']);
});

test('a failed search leaves the grid as it was', async () => {
    const page = await opened();
    page.input.dataset.url = '/broken';
    page.input.value = 'cat';
    page.input.fire('input');
    page.timers.at(-1)();
    await flush();
    assert.equal(page.results.innerHTML, '');
});
