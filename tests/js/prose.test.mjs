// Tests of app/static/js/prose.js: wide tables and footnotes in posts and comments. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
    PROSE, fit, fitAll, footnoteContent, footnoteFor, place, popover, popoverSupported, setup, setupFootnotes,
    showFootnote, wrapTables,
} from '../../app/static/js/prose.js';
import { Document, fakeWindow, h } from './fake_dom.mjs';

/** A post with one footnote, and links that look like footnote links but are not. */
function postWithFootnote(document) {
    const prose = h(document, ['div', { class: 'm-prose' },
        ['p', {}, ['sup', { class: 'footnote-ref', id: 'fnref-1-abc' }, ['a', { href: '#fn-1-abc' }]]],
        ['a', { href: '#elsewhere', id: 'plain' }],
        ['a', { href: '#%E0%A4%A', id: 'malformed' }],
        ['a', { href: '#', id: 'bare' }],
        ['a', { href: 'https://example.com/#fn-1-abc', id: 'away' }],
        ['a', { href: '#note-para', id: 'to-para' }],
        ['p', { id: 'note-para' }],
        ['div', { class: 'footnotes' }, ['ol', {},
            ['li', { id: 'fn-1-abc' },
                ['p', { id: 'inner' }, 'The note.', ['a', { href: '#fnref-1-abc' }], ['a', { href: '#x', class: 'footnoteBackLink' }],
                    ['a', { href: '#elsewhere' }]]]]],
    ]);
    document.body.appendChild(prose);
    document.body.appendChild(h(document, ['ol', {}, ['li', { id: 'outside' }]]));
    document.body.appendChild(h(document, ['a', { href: '#outside', id: 'not-in-prose' }]));
    prose.appendChild(h(document, ['a', { href: '#outside', id: 'to-outside' }]));
    return prose;
}

test('the selector covers post, comment and note text', () => {
    assert.equal(PROSE, '.m-prose, .m-comment-body, .m-note-body');
});

test('each table in text is wrapped once, and tables elsewhere are left alone', () => {
    const document = new Document();
    const post = document.body.appendChild(h(document, ['div', { class: 'm-prose' }, ['table', { id: 't1' }]]));
    const comment = document.body.appendChild(h(document, ['div', { class: 'm-comment-body' }, ['div', {}, ['table', { id: 't2' }]]]));
    document.body.appendChild(h(document, ['table', { id: 'chart' }]));
    const made = wrapTables(document, document);
    assert.equal(made.length, 2);
    assert.equal(document.getElementById('t1').parentElement.className, 'm-table-scroll');
    assert.equal(document.getElementById('t2').parentElement.className, 'm-table-scroll');
    assert.equal(post.children[0].className, 'm-table-scroll');
    assert.equal(comment.children[0].children[0].className, 'm-table-scroll');
    assert.equal(document.getElementById('chart').parentElement, document.body);
    assert.deepEqual(wrapTables(document, document), [], 'a second pass wraps nothing again');
});

test('a region is a named tab stop only while its table overflows', () => {
    const document = new Document();
    const region = document.createElement('div');
    Object.assign(region, { scrollWidth: 900, clientWidth: 500 });
    assert.equal(fit(region, 'Table, scrolls sideways'), true);
    assert.equal(region.getAttribute('tabindex'), '0');
    assert.equal(region.getAttribute('role'), 'region');
    assert.equal(region.getAttribute('aria-label'), 'Table, scrolls sideways');
    region.clientWidth = 900;
    assert.equal(fit(region, 'Table, scrolls sideways'), false);
    assert.equal(region.getAttribute('tabindex'), null);
    assert.equal(region.getAttribute('role'), null);
    assert.equal(region.getAttribute('aria-label'), null);
});

test('fitAll fits every region on the page', () => {
    const document = new Document();
    const wide = document.body.appendChild(h(document, ['div', { class: 'm-table-scroll' }]));
    const narrow = document.body.appendChild(h(document, ['div', { class: 'm-table-scroll' }]));
    Object.assign(wide, { scrollWidth: 10, clientWidth: 5 });
    Object.assign(narrow, { scrollWidth: 5, clientWidth: 5 });
    assert.deepEqual(fitAll(document, 'T'), [true, false]);
});

test('a footnote is an <li> in the same text that a #fragment link names', () => {
    const document = new Document();
    postWithFootnote(document);
    const ref = document.querySelector('sup a');
    assert.equal(footnoteFor(document, ref), document.getElementById('fn-1-abc'));
    assert.equal(footnoteFor(document, document.getElementById('plain')), null, 'no such id');
    assert.equal(footnoteFor(document, document.getElementById('malformed')), null, 'a broken escape');
    assert.equal(footnoteFor(document, document.getElementById('bare')), null, 'a bare #');
    assert.equal(footnoteFor(document, document.getElementById('away')), null, 'another page');
    assert.equal(footnoteFor(document, document.getElementById('to-para')), null, 'not a list item');
    assert.equal(footnoteFor(document, document.getElementById('to-outside')), null, 'outside this text');
    assert.equal(footnoteFor(document, document.getElementById('not-in-prose')), null, 'a link outside any text');
    const noHref = document.body.appendChild(h(document, ['a', {}]));
    assert.equal(footnoteFor(document, noHref), null);
});

test("the popover's copy drops the links back to the reference and every id", () => {
    const document = new Document();
    postWithFootnote(document);
    const ref = document.querySelector('sup a');
    const nodes = [...footnoteContent(document.getElementById('fn-1-abc'), ref)];
    assert.equal(nodes.length, 1);
    const para = nodes[0];
    assert.equal(para.getAttribute('id'), null);
    const hrefs = para.querySelectorAll('a').map(a => a.getAttribute('href'));
    assert.deepEqual(hrefs, ['#elsewhere'], 'the back link and the marked back link are gone, other links stay');
    assert.equal(document.getElementById('fn-1-abc').querySelectorAll('a').length, 3, 'the page itself is untouched');
});

test("an element in a post's text with the popover's old id is never used as the popover", () => {
    const document = new Document();
    const planted = document.body.appendChild(h(document, ['div', { class: 'm-prose' }, ['div', { id: 'm-footnote-pop' }]]));
    const pop = popover(document);
    assert.notEqual(pop, planted.children[0]);
    assert.equal(popover(document), pop, 'one per page');
    assert.notEqual(popover(new Document()), pop, 'and one per document');
});

test("the labels come only from a <script>, not from an element in a post's text with its id", () => {
    const document = new Document();
    document.body.appendChild(h(document, ['div', { id: 'm-prose-js', dataset: { tableLabel: 'planted' } }]));
    assert.deepEqual(setup(document, fakeWindow()), { tableLabel: 'Table', footnoteLabel: 'Footnote' });
});

test('popover support is detected', () => {
    const document = new Document();
    assert.equal(popoverSupported(document), true);
    document.popover = false;
    assert.equal(popoverSupported(document), false);
});

test('the popover goes below the link, inside the window, or above it when there is no room below', () => {
    const win = fakeWindow({ width: 400, height: 300 });
    const pop = { offsetWidth: 200, offsetHeight: 100, style: {} };
    assert.deepEqual(place(pop, { left: 50, top: 20, bottom: 40 }, win), { left: 50, top: 46 });
    assert.equal(pop.style.left, '50px');
    assert.equal(pop.style.top, '46px');
    assert.deepEqual(place(pop, { left: 350, top: 20, bottom: 40 }, win), { left: 192, top: 46 }, 'kept inside on the right');
    assert.deepEqual(place(pop, { left: -5, top: 20, bottom: 40 }, win), { left: 8, top: 46 }, 'and on the left');
    assert.deepEqual(place(pop, { left: 50, top: 250, bottom: 270 }, win), { left: 50, top: 144 }, 'above near the bottom');
    assert.deepEqual(place({ offsetWidth: 200, offsetHeight: 290, style: {} }, { left: 50, top: 100, bottom: 120 }, win),
        { left: 50, top: 126 }, 'below when there is no room above either');
});

test('showing a footnote fills one popover, names it, places it and focuses it', () => {
    const document = new Document();
    const win = fakeWindow();
    postWithFootnote(document);
    const ref = document.querySelector('sup a');
    ref.rect = { left: 10, top: 10, bottom: 30 };
    const pop = showFootnote(document, win, ref, document.getElementById('fn-1-abc'), 'Footnote');
    assert.equal(pop.className, 'm-footnote-pop');
    assert.equal(pop.parentElement, document.body);
    assert.equal(pop.getAttribute('popover'), 'auto');
    assert.equal(pop.getAttribute('aria-label'), 'Footnote');
    assert.equal(pop.popoverOpen, true);
    assert.equal(pop.returnTo, ref);
    assert.equal(document.activeElement, pop);
    assert.equal(pop.children.length, 1);
    const again = showFootnote(document, win, ref, document.getElementById('fn-1-abc'), 'Footnote');
    assert.equal(again, pop, 'the same popover is reused');
    assert.equal(document.querySelectorAll('.m-footnote-pop').length, 1);
});

test('a plain click on a footnote link opens it; other clicks and links are left to the browser', () => {
    const document = new Document();
    const win = fakeWindow();
    postWithFootnote(document);
    assert.equal(setupFootnotes(document, win, 'Footnote'), true);
    const ref = document.querySelector('sup a');
    const opened = ref.dispatch('click', { button: 0 });
    assert.equal(opened.defaultPrevented, true);
    assert.equal(popover(document).popoverOpen, true);
    for (const modifier of [{ button: 1 }, { metaKey: true }, { ctrlKey: true }, { shiftKey: true }, { altKey: true }]) {
        assert.equal(ref.dispatch('click', { button: 0, ...modifier }).defaultPrevented, false);
    }
    assert.equal(document.getElementById('plain').dispatch('click', { button: 0 }).defaultPrevented, false);
    assert.equal(document.body.dispatch('click', { button: 0 }).defaultPrevented, false, 'not on a link');
    const text = { closest: undefined };
    document.root.listeners.fire('click', { target: text, button: 0, preventDefault() { throw new Error('no'); } });
});

test('closing the popover returns focus to the link only when focus was in it', () => {
    const document = new Document();
    const win = fakeWindow();
    postWithFootnote(document);
    setupFootnotes(document, win, 'Footnote');
    const ref = document.querySelector('sup a');
    ref.dispatch('click', { button: 0 });
    const pop = popover(document);
    pop.dispatch('toggle', { newState: 'closed' });
    assert.equal(document.activeElement, ref, 'focus back on the link');
    ref.dispatch('click', { button: 0 });
    const inner = pop.children[0];
    inner.focus();
    pop.dispatch('toggle', { newState: 'closed' });
    assert.equal(document.activeElement, ref, 'from inside the popover too');
    const other = document.getElementById('plain');
    other.focus();
    pop.dispatch('toggle', { newState: 'closed' });
    assert.equal(document.activeElement, other, 'focus elsewhere stays put');
    pop.dispatch('toggle', { newState: 'open' });
    pop.returnTo = null;
    pop.focus();
    pop.dispatch('toggle', { newState: 'closed' });
    assert.equal(document.activeElement, pop, 'no link to go back to');
    document.getElementById('plain').dispatch('toggle', { newState: 'closed' });
});

test('without popover support footnote links keep jumping', () => {
    const document = new Document();
    document.popover = false;
    postWithFootnote(document);
    assert.equal(setupFootnotes(document, fakeWindow(), 'Footnote'), false);
    assert.equal(document.querySelector('sup a').dispatch('click', { button: 0 }).defaultPrevented, false);
});

test("setup reads the labels from its script, wraps and fits now, after htmx swaps and after a resize", () => {
    const document = new Document();
    const win = fakeWindow();
    document.body.appendChild(h(document, ['script', { id: 'm-prose-js', dataset: { tableLabel: 'Tableau', footnoteLabel: 'Note' } }]));
    document.body.appendChild(h(document, ['div', { class: 'm-prose' }, ['table', { id: 'first' }]]));
    assert.deepEqual(setup(document, win), { tableLabel: 'Tableau', footnoteLabel: 'Note' });
    const region = document.getElementById('first').parentElement;
    assert.equal(region.className, 'm-table-scroll');

    const swapped = document.body.appendChild(h(document, ['div', { class: 'm-comment-body' }, ['table', { id: 'later' }]]));
    swapped.dispatch('htmx:afterSettle');
    const later = document.getElementById('later').parentElement;
    assert.equal(later.className, 'm-table-scroll');

    Object.assign(region, { scrollWidth: 800, clientWidth: 400 });
    win.fire('resize');
    win.fire('resize');
    assert.equal(win.frames.length, 1, 'one frame per burst of resizes');
    win.runFrames();
    assert.equal(region.getAttribute('aria-label'), 'Tableau');
    win.fire('resize');
    assert.equal(win.frames.length, 1, 'a new burst asks for a new frame');
});

test('setup falls back to English labels without its script', () => {
    const document = new Document();
    assert.deepEqual(setup(document, fakeWindow()), { tableLabel: 'Table', footnoteLabel: 'Footnote' });
    const bare = new Document();
    bare.body.appendChild(h(bare, ['script', { id: 'm-prose-js' }]));
    assert.deepEqual(setup(bare, fakeWindow()), { tableLabel: 'Table', footnoteLabel: 'Footnote' });
});

test('a table that a late web font widens becomes a tab stop', () => {
    const document = new Document();
    const post = document.body.appendChild(h(document, ['div', { class: 'm-prose' }, ['table', { id: 'wide' }]]));
    setup(document, fakeWindow());
    const region = post.children[0];
    assert.equal(region.getAttribute('tabindex'), null);
    Object.assign(region, { scrollWidth: 800, clientWidth: 400 });
    document.fonts.fire('loadingdone');
    assert.equal(region.getAttribute('tabindex'), '0');
});
