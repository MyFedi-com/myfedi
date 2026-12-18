// Tests of app/static/js/menu_fit.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { Document, fakeWindow, h } from './fake_dom.mjs';
import { MARGIN, fit, setupMenuFit, shiftFor, viewportWidth } from '../../app/static/js/menu_fit.js';

const rect = (left, width) => ({ left, right: left + width, width, top: 0, bottom: 10, height: 10 });

test('a panel inside the window stays put', () => {
    assert.equal(shiftFor(rect(100, 320), 1000), 0);
    assert.equal(shiftFor(rect(MARGIN, 320), 328 + MARGIN), 0);
});

test('a panel past the start edge moves right, to the margin', () => {
    assert.equal(shiftFor(rect(-96, 320), 480), 96 + MARGIN);
    assert.equal(shiftFor(rect(3, 320), 480), MARGIN - 3);
});

test('a panel past the end edge moves left, but never past the start margin', () => {
    assert.equal(shiftFor(rect(300, 320), 480), 480 - MARGIN - 620);
    assert.equal(shiftFor(rect(100, 500), 480), MARGIN - 100);   // wider than the room: lined up with the start
    assert.equal(shiftFor(rect(0, 10), 100, 0), 0);
});

test('the viewport width leaves the scrollbar out, or is the window width when there is none to read', () => {
    const win = fakeWindow({ width: 500 });
    win.document = new Document();
    assert.equal(viewportWidth(win), 500);
    win.document.documentElement.clientWidth = 485;
    assert.equal(viewportWidth(win), 485);
});

// A menu whose panel, as a browser lays it out, sits at `base` plus whatever translate it has been given.
function page({ left = -96, width = 320, viewport = 480 } = {}) {
    const document = new Document();
    const win = fakeWindow({ width: viewport });
    win.document = document;
    const details = document.body.appendChild(h(document, ['details', { class: 'm-menu' },
        ['summary', {}], ['div', { class: 'm-menu-panel' }]]));
    const panel = details.querySelector('.m-menu-panel');
    const layout = { left };
    panel.getBoundingClientRect = () => rect(layout.left + (parseFloat(panel.style.translate) || 0), width);
    const open = value => {
        details.open = value;
        if (value) details.setAttribute('open', '');
        else details.removeAttribute('open');
    };
    return { document, win, details, panel, open, layout };
}

test('fit moves a panel inside, keeps the same move when fitted again, and drops it when closed', () => {
    const { win, details, panel, open } = page();
    open(true);
    assert.equal(fit(details, win), 96 + MARGIN);
    assert.equal(panel.style.translate, `${96 + MARGIN}px 0`);
    assert.equal(panel.dataset.fitShift, String(96 + MARGIN));
    assert.equal(fit(details, win), 96 + MARGIN);   // measured where it is, less its own move: no drift
    assert.equal(panel.style.translate, `${96 + MARGIN}px 0`);
    open(false);
    assert.equal(fit(details, win), 0);
    assert.equal(panel.style.translate, '');
    assert.equal(panel.dataset.fitShift, undefined);
});

test('a moved panel that fits where the stylesheet puts it loses its move', () => {
    const { win, details, panel, open, layout } = page();
    open(true);
    fit(details, win);
    layout.left = 100;   // the button moved, say the window grew
    assert.equal(fit(details, win), 0);
    assert.equal(panel.style.translate, '');
    assert.equal(panel.dataset.fitShift, undefined);
});

test('fit leaves a panel that fits unmoved, and a menu without a panel alone', () => {
    const { document, win, details, panel, open } = page({ left: 100 });
    open(true);
    assert.equal(fit(details, win), 0);
    assert.equal(panel.style.translate, '');
    const bare = document.body.appendChild(h(document, ['details', { class: 'm-menu' }]));
    bare.open = true;
    assert.equal(fit(bare, win), 0);
});

test('opening a menu, its actions loading and a resize each fit it', () => {
    const { document, win, details, panel, open, layout } = page();
    assert.equal(setupMenuFit(document, win), true);
    open(true);
    details.dispatch('toggle');
    assert.equal(panel.style.translate, undefined);   // measured on the next frame, once laid out
    win.runFrames();
    assert.equal(panel.style.translate, `${96 + MARGIN}px 0`);
    layout.left = -150;   // its actions arrived and it grew wider, from the same end edge
    panel.dispatch('htmx:afterSettle');
    win.runFrames();
    assert.equal(panel.style.translate, `${150 + MARGIN}px 0`);
    layout.left = -20;    // the window was resized
    win.fire('resize');
    win.runFrames();
    assert.equal(panel.style.translate, `${20 + MARGIN}px 0`);
    open(false);
    details.dispatch('toggle');
    win.runFrames();
    assert.equal(panel.style.translate, '');
});

test('other toggles and swaps are left alone', () => {
    const { document, win, panel } = page();
    setupMenuFit(document, win);
    const fold = document.body.appendChild(h(document, ['details', { class: 'm-side-fold' }]));
    fold.open = true;
    fold.dispatch('toggle');
    const elsewhere = document.body.appendChild(h(document, ['div', { class: 'm-feed' }]));
    elsewhere.dispatch('htmx:afterSettle');
    document.root.dispatch('toggle', { target: {} });          // a target that is not an element
    document.root.dispatch('htmx:afterSettle', { target: {} });
    win.fire('resize');                        // no menu open
    win.runFrames();
    assert.equal(win.frames.length, 0);
    assert.equal(panel.style.translate, undefined);
});
