// Tests of app/static/js/modern_chrome.js and app/static/js/modern_prefs.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import {
    CARDS_KEY, SCHEMES, applyRail, applyScheme, nextScheme, railCollapsed, setupMenu, setupRail, setupScheme,
    setupSideCards, storedCards, storedScheme,
} from '../../app/static/js/modern_chrome.js';
import { Document, h } from './fake_dom.mjs';

/** A Storage holding `values`; `data` is what it now holds. */
function storage(values = {}) {
    const data = { ...values };
    return {
        data,
        getItem: key => (key in data ? data[key] : null),
        setItem: (key, value) => { data[key] = String(value); },
    };
}

const blocked = {
    getItem() { throw new Error('SecurityError'); },
    setItem() { throw new Error('SecurityError'); },
};

/** An element with attributes, one listener per event, and a <span> for its text. */
function element({ dataset = {}, text = '' } = {}) {
    const attributes = {};
    const listeners = {};
    const span = { textContent: text };
    return {
        attributes, dataset, hidden: true, span,
        setAttribute(name, value) { attributes[name] = String(value); },
        removeAttribute(name) { delete attributes[name]; },
        getAttribute(name) { return name in attributes ? attributes[name] : null; },
        addEventListener(type, fn) { listeners[type] = fn; },
        fire(type, event = {}) { listeners[type](event); },
        querySelector() { return span; },
    };
}

/** A page with the scheme and rail buttons, unless left out, and one rail link per name (null: a link with no span). */
function page({ scheme = true, rail = true, links = [] } = {}) {
    const root = element();
    const button = scheme ? element({ dataset: { choice: 'auto', auto: 'System', light: 'Light', dark: 'Dark' } }) : null;
    const toggle = rail ? element({ dataset: { collapse: 'Collapse menu', expand: 'Expand menu' }, text: 'Collapse menu' }) : null;
    const navs = links.map(text => (text === null ? { ...element(), querySelector: () => null } : element({ text })));
    return {
        root, button, toggle, navs,
        document: {
            documentElement: root,
            getElementById: id => ({ 'm-scheme': button, 'm-rail-toggle': toggle }[id] || null),
            querySelectorAll: selector => {
                assert.equal(selector, '.m-rail .m-nav');
                return toggle ? [toggle, ...navs] : navs;
            },
        },
    };
}

test('the schemes go system, light, dark and round again', () => {
    assert.deepEqual(SCHEMES, ['auto', 'light', 'dark']);
    assert.equal(nextScheme('auto'), 'light');
    assert.equal(nextScheme('light'), 'dark');
    assert.equal(nextScheme('dark'), 'auto');
    assert.equal(nextScheme('anything else'), 'auto');
});

test('the stored scheme is light or dark; anything else, or no storage, follows the system', () => {
    assert.equal(storedScheme(storage({ theme: 'light' })), 'light');
    assert.equal(storedScheme(storage({ theme: 'dark' })), 'dark');
    for (const theme of ['auto', 'sepia', '']) {
        assert.equal(storedScheme(storage({ theme })), 'auto');
    }
    assert.equal(storedScheme(storage()), 'auto');
    assert.equal(storedScheme(blocked), 'auto');
    assert.equal(storedScheme(null), 'auto');
});

test('a scheme is set on the root; system removes it', () => {
    const root = element();
    applyScheme(root, 'dark');
    assert.equal(root.attributes['data-scheme'], 'dark');
    applyScheme(root, 'light');
    assert.equal(root.attributes['data-scheme'], 'light');
    applyScheme(root, 'auto');
    assert.ok(!('data-scheme' in root.attributes));
});

test('the scheme button shows, names the stored scheme and steps through them, storing each', () => {
    const { document, button, root } = page();
    const kept = storage({ theme: 'dark' });
    assert.equal(setupScheme(document, kept), true);
    assert.equal(button.hidden, false);
    assert.equal(button.dataset.choice, 'dark');
    assert.equal(button.attributes.title, 'Dark');
    assert.equal(button.span.textContent, 'Dark');
    button.fire('click');
    assert.equal(kept.data.theme, 'auto');
    assert.ok(!('data-scheme' in root.attributes));
    assert.equal(button.span.textContent, 'System');
    button.fire('click');
    assert.equal(kept.data.theme, 'light');
    assert.equal(root.attributes['data-scheme'], 'light');
    assert.equal(button.attributes.title, 'Light');
});

test('with storage blocked the scheme still changes, for this page', () => {
    const { document, button, root } = page();
    setupScheme(document, blocked);
    assert.equal(button.dataset.choice, 'auto');
    button.fire('click');
    assert.equal(root.attributes['data-scheme'], 'light');
});

test('a page without the scheme button is left alone', () => {
    assert.equal(setupScheme(page({ scheme: false }).document, storage()), false);
});

test('the rail is collapsed only when stored so', () => {
    assert.equal(railCollapsed(storage({ 'm-rail': 'collapsed' })), true);
    assert.equal(railCollapsed(storage({ 'm-rail': 'expanded' })), false);
    assert.equal(railCollapsed(storage()), false);
    assert.equal(railCollapsed(blocked), false);
});

test('collapsing marks the root, renames the button and gives each link its name as a tooltip', () => {
    const { document, toggle, root, navs } = page({ links: [' Home ', 'Search', null] });
    applyRail(document, toggle, true);
    assert.equal(root.attributes['data-rail'], 'collapsed');
    assert.equal(toggle.dataset.collapsed, 'true');
    assert.equal(toggle.span.textContent, 'Expand menu');
    assert.equal(toggle.attributes.title, 'Expand menu');
    assert.equal(navs[0].attributes.title, 'Home');
    assert.equal(navs[1].attributes.title, 'Search');
    assert.ok(!('title' in navs[2].attributes));   // a link with no name span gets no tooltip
    applyRail(document, toggle, false);
    assert.ok(!('data-rail' in root.attributes));
    assert.equal(toggle.dataset.collapsed, 'false');
    assert.equal(toggle.span.textContent, 'Collapse menu');
    assert.ok(!('title' in toggle.attributes));
    assert.ok(!('title' in navs[0].attributes));
});

test('the rail button shows, applies the stored width and toggles it, storing each', () => {
    const { document, toggle, root } = page({ links: ['Home'] });
    const kept = storage({ 'm-rail': 'collapsed' });
    assert.equal(setupRail(document, kept), true);
    assert.equal(toggle.hidden, false);
    assert.equal(root.attributes['data-rail'], 'collapsed');
    toggle.fire('click');
    assert.equal(kept.data['m-rail'], 'expanded');
    assert.ok(!('data-rail' in root.attributes));
    toggle.fire('click');
    assert.equal(kept.data['m-rail'], 'collapsed');
    assert.equal(root.attributes['data-rail'], 'collapsed');
});

test('with storage blocked the rail still toggles, for this page', () => {
    const { document, toggle, root } = page();
    setupRail(document, blocked);
    assert.ok(!('data-rail' in root.attributes));
    toggle.fire('click');
    assert.equal(root.attributes['data-rail'], 'collapsed');
});

test('a page without the rail button is left alone', () => {
    assert.equal(setupRail(page({ rail: false }).document, storage()), false);
});

/** A page with the site menu open; `inside` is a node within it. */
function menuPage({ menu = true } = {}) {
    const listeners = {};
    const summary = { focused: false, focus() { this.focused = true; } };
    const inside = {};
    const details = menu ? {
        open: true,
        handlers: {},
        addEventListener(type, fn) { this.handlers[type] = fn; },
        querySelector: selector => { assert.equal(selector, 'summary'); return summary; },
        contains: node => node === inside || node === details,
    } : null;
    const document = {
        getElementById: id => { assert.equal(id, 'm-site-menu'); return details; },
        addEventListener(type, fn) { listeners[type] = fn; },
    };
    return { document, details, summary, inside, listeners };
}

test('Escape closes the open site menu and puts focus back on its button', () => {
    const { document, details, summary } = menuPage();
    assert.equal(setupMenu(document), true);
    let prevented = false;
    details.handlers.keydown({ key: 'Escape', preventDefault() { prevented = true; } });
    assert.equal(details.open, false);
    assert.equal(summary.focused, true);
    assert.equal(prevented, true);
});

test('other keys, and Escape on a closed menu, do nothing', () => {
    const { document, details, summary } = menuPage();
    setupMenu(document);
    details.handlers.keydown({ key: 'Enter', preventDefault() { assert.fail(); } });
    assert.equal(details.open, true);
    details.open = false;
    details.handlers.keydown({ key: 'Escape', preventDefault() { assert.fail(); } });
    assert.equal(summary.focused, false);
});

test('a click or focus outside closes the menu; inside, it stays open', () => {
    const { document, details, inside, listeners } = menuPage();
    setupMenu(document);
    listeners.click({ target: inside });
    assert.equal(details.open, true);
    listeners.focusin({ target: {} });
    assert.equal(details.open, false);
    details.open = true;
    listeners.click({ target: {} });
    assert.equal(details.open, false);
    listeners.click({ target: {} });   // already closed: nothing to do
    assert.equal(details.open, false);
});

test('a page without the site menu is left alone', () => {
    assert.equal(setupMenu(menuPage({ menu: false }).document), false);
});

// modern_prefs.js is a plain script that runs on load, so it is run here in a context of its own.
const PREFS = readFileSync(new URL('../../app/static/js/modern_prefs.js', import.meta.url), 'utf8');

function runPrefs(localStorage) {
    const root = element();
    vm.runInNewContext(PREFS, { document: { documentElement: root }, localStorage });
    return root.attributes;
}

test('before paint, a stored light or dark scheme and a collapsed rail are applied', () => {
    assert.deepEqual(runPrefs(storage({ theme: 'dark', 'm-rail': 'collapsed' })),
                     { 'data-scheme': 'dark', 'data-rail': 'collapsed' });
    assert.deepEqual(runPrefs(storage({ theme: 'light' })), { 'data-scheme': 'light' });
});

test('before paint, nothing stored, system, or anything else changes nothing', () => {
    assert.deepEqual(runPrefs(storage()), {});
    assert.deepEqual(runPrefs(storage({ theme: 'auto', 'm-rail': 'expanded' })), {});
    assert.deepEqual(runPrefs(storage({ theme: '<script>' })), {});
});

test('before paint, blocked storage leaves the page as it is', () => {
    assert.deepEqual(runPrefs(blocked), {});
});


/** A page of side cards, each [id, open]. */
function sideCards(cards) {
    const document = new Document();
    for (const [id, open] of cards) {
        const details = h(document, ['details', { class: 'm-side-fold', ...(id ? { 'data-card': id } : {}) }]);
        details.open = open;
        document.body.appendChild(h(document, ['section', {}])).appendChild(details);
    }
    return document;
}

test('side cards: the stored state is read safely', () => {
    assert.equal(CARDS_KEY, 'm-side-cards');
    assert.deepEqual(storedCards(storage({ [CARDS_KEY]: '{"a":false}' })), { a: false });
    assert.deepEqual(storedCards(storage()), {});
    assert.deepEqual(storedCards(storage({ [CARDS_KEY]: '[true]' })), {});
    assert.deepEqual(storedCards(storage({ [CARDS_KEY]: 'null' })), {});
    assert.deepEqual(storedCards(storage({ [CARDS_KEY]: '{nope' })), {});
    assert.deepEqual(storedCards(blocked), {});
    assert.deepEqual(storedCards(null), {});
});

test('side cards: a remembered state wins over what the page drew, and only booleans count', () => {
    const document = sideCards([['about_card', true], ['tags_card', false], ['events_card', true], [null, true]]);
    const store = storage({ [CARDS_KEY]: JSON.stringify({ about_card: false, tags_card: true, events_card: 'yes' }) });
    assert.equal(setupSideCards(document, store), 3, 'a card without an id is left alone');
    const [about, tags, events, bare] = document.querySelectorAll('details');
    assert.equal(about.open, false);
    assert.equal(tags.open, true);
    assert.equal(events.open, true);
    assert.equal(bare.open, true);
});

test('side cards: opening or closing one is remembered, keeping the others', () => {
    const document = sideCards([['about_card', true], ['tags_card', true]]);
    const store = storage({ [CARDS_KEY]: JSON.stringify({ old_card: false }) });
    setupSideCards(document, store);
    const [about, tags] = document.querySelectorAll('details');
    about.open = false;
    about.dispatch('toggle');
    assert.deepEqual(JSON.parse(store.data[CARDS_KEY]), { old_card: false, about_card: false });
    tags.open = false;
    tags.dispatch('toggle');
    about.open = true;
    about.dispatch('toggle');
    assert.deepEqual(JSON.parse(store.data[CARDS_KEY]), { old_card: false, about_card: true, tags_card: false });
});

test('side cards: blocked storage still lets them open and close', () => {
    const document = sideCards([['about_card', true]]);
    assert.equal(setupSideCards(document, blocked), 1);
    const [about] = document.querySelectorAll('details');
    about.open = false;
    about.dispatch('toggle');
    assert.equal(about.open, false);
    assert.equal(setupSideCards(sideCards([]), null), 0);
});
