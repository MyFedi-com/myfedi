// Tests of app/static/js/player.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { currentChapter, markChapter, seconds, seek, setupPlayer } from '../../app/static/js/player.js';

function link(t) {
    const attributes = {};
    return {
        dataset: { t }, attributes,
        setAttribute(name, value) { attributes[name] = value; },
        removeAttribute(name) { delete attributes[name]; },
        closest(selector) { assert.equal(selector, 'a[data-t]'); return this; },
    };
}

/**
 * An audio player. play() returns a promise, rejected if `refuse`, or nothing, as old browsers do, without `promise`.
 */
function player({ refuse = false, promise = true } = {}) {
    return {
        currentTime: 0, played: 0, focused: 0, listeners: {},
        play() { this.played += 1; if (!promise) { return undefined; } return refuse ? Promise.reject(new Error('no')) : Promise.resolve(); },
        focus() { this.focused += 1; },
        addEventListener(type, fn) { this.listeners[type] = fn; },
    };
}

test('a time is whole non-negative seconds, or nothing', () => {
    assert.equal(seconds(link('134')), 134);
    for (const bad of ['', 'x', '-1', '1.5', '1234567', undefined]) {
        assert.equal(seconds(link(bad)), null);
    }
});

test('seek moves, plays and focuses, and a refusal to play is quiet', async () => {
    for (const options of [{}, { refuse: true }, { promise: false }]) {
        const p = player(options);
        seek(p, 30);
        assert.equal(p.currentTime, 30);
        assert.equal(p.played, 1);
        assert.equal(p.focused, 1);
    }
    await new Promise(resolve => setTimeout(resolve, 0));
});

test('the chapter playing is the last one started', () => {
    const chapters = [{ at: 0, link: link('0') }, { at: 60, link: link('60') }, { at: 120, link: link('120') }];
    assert.equal(currentChapter(chapters, 75), chapters[1]);
    assert.equal(currentChapter([{ at: 10, link: link('10') }], 5), null);
    assert.equal(markChapter(chapters, 130), chapters[2]);
    assert.equal(chapters[2].link.attributes['aria-current'], 'true');
    assert.equal('aria-current' in chapters[0].link.attributes, false);
});

function page({ hasPlayer = true, chapterLinks = [link('0'), link('60'), link('x')] } = {}) {
    const p = player();
    const listeners = {};
    const document = {
        getElementById: id => { assert.equal(id, 'm-player'); return hasPlayer ? p : null; },
        addEventListener(type, fn) { listeners[type] = fn; },
        querySelectorAll: selector => { assert.equal(selector, '.m-chapter-list a[data-t]'); return chapterLinks; },
    };
    return { document, p, listeners, chapterLinks };
}

test('setup seeks on a time link and marks chapters as it plays', () => {
    const { document, p, listeners, chapterLinks } = page();
    assert.equal(setupPlayer(document), true);
    let prevented = 0;
    listeners.click({ target: link('42'), preventDefault() { prevented += 1; } });
    assert.equal(p.currentTime, 42);
    assert.equal(prevented, 1);
    listeners.click({ target: link('nope'), preventDefault() { prevented += 1; } });
    listeners.click({ target: { closest: () => null }, preventDefault() { prevented += 1; } });
    listeners.click({ target: null, preventDefault() { prevented += 1; } });
    listeners.click({ target: {}, preventDefault() { prevented += 1; } });
    assert.equal(prevented, 1);
    p.currentTime = 65;
    p.listeners.timeupdate();
    assert.equal(chapterLinks[1].attributes['aria-current'], 'true');
});

test('a page without a player, or without chapters, is left alone or not watched', () => {
    assert.equal(setupPlayer(page({ hasPlayer: false }).document), false);
    const { document, p } = page({ chapterLinks: [] });
    assert.equal(setupPlayer(document), true);
    assert.equal('timeupdate' in p.listeners, false);
});
