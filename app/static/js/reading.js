/**
 * Where you stopped, and what is new, on a post's page. Kept in this browser only, one entry per post in
 * localStorage: the scroll position (y), when the post was last visited by the server's clock (s), and when the entry
 * was last touched by this device's (t). Comments are compared with `s`, so a device's wrong clock does not matter.
 *
 * - Back on a post opened at the top, a "Continue where you left off" button scrolls to where the reader was. It
 *   never scrolls by itself, and goes once used or once the reader scrolls.
 * - Others' comments posted since the last visit are marked New, and a line above the comments says how many, with a
 *   link to the first. Comments htmx brings in later are marked against the same visit. The first visit marks nothing.
 */

export const KEY = 'm-reading';
export const KEEP_MS = 30 * 24 * 60 * 60 * 1000;
export const KEEP_MAX = 500;

/** Every post's entry, or {} when there are none or they cannot be read. */
export function load(storage) {
    try {
        const value = JSON.parse(storage.getItem(KEY) || '{}');
        return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
    } catch (e) {
        return {};
    }
}

/** The entries touched within KEEP_MS, the newest KEEP_MAX of them. */
export function prune(entries, now) {
    const kept = Object.entries(entries)
        .filter(([, entry]) => entry && typeof entry.t === 'number' && now - entry.t <= KEEP_MS)
        .sort(([, a], [, b]) => b.t - a.t)
        .slice(0, KEEP_MAX);
    return Object.fromEntries(kept);
}

/** Stores the entries. Returns false when the browser refuses; never throws. */
export function save(storage, entries) {
    try {
        storage.setItem(KEY, JSON.stringify(entries));
        return true;
    } catch (e) {
        return false;   // storage full or blocked: nothing kept, nothing broken
    }
}

/** A date's milliseconds, or null when it is not one. */
function time(value) {
    const ms = Date.parse(value);
    return Number.isNaN(ms) ? null : ms;
}

/**
 * Marks the comments in `root` posted after `seen` (not the reader's own, not ones already looked at). Returns how
 * many it marked, and the first of them in page order.
 */
export function markNew(document, root, seen, label) {
    const since = time(seen);
    let count = 0;
    let first = null;
    if (since === null) {
        return { count, first };
    }
    const items = [...root.querySelectorAll('li.m-comment-item')];
    if (root.matches && root.matches('li.m-comment-item')) {
        items.unshift(root);
    }
    for (const item of items) {
        if (item.dataset.readingChecked) {
            continue;
        }
        item.dataset.readingChecked = '1';
        const posted = time(item.getAttribute('data-posted'));
        const article = item.querySelector('article.m-comment');
        if (posted === null || posted <= since || !article || article.classList.contains('m-comment-mine')) {
            continue;
        }
        item.classList.add('m-comment-new');
        const head = article.querySelector('.m-comment-head');
        if (head) {
            const mark = document.createElement('span');
            mark.className = 'm-chip m-comment-new-mark';
            mark.textContent = label;
            head.prepend(mark);
        }
        count += 1;
        first = first || item;
    }
    return { count, first };
}

/** The line above the comments: how many are new, and a link to the first. One line, updated as more arrive. */
export function summarise(document, section, state, strings) {
    if (!section || !state.count) {
        return null;
    }
    let line = section.querySelector('p.m-new-comments');
    if (!line) {
        line = document.createElement('p');
        line.className = 'm-new-comments';
        line.setAttribute('role', 'status');
        section.prepend(line);
    }
    const words = document.createElement('span');
    words.textContent = (state.count === 1 ? strings.one : strings.many).replace('{n}', String(state.count));
    const jump = document.createElement('a');
    jump.setAttribute('href', `#${state.first.id}`);
    jump.textContent = strings.jump;
    line.replaceChildren(words, document.createTextNode(' '), jump);
    return line;
}

/**
 * The entries with this post's position, for when the page is hidden or left: kept if the reader is more than a
 * screen down, else dropped.
 */
export function remember(entries, postId, win, now) {
    const entry = { ...(entries[postId] || {}), t: now };
    if (win.scrollY > win.innerHeight) {
        entry.y = Math.round(win.scrollY);
    } else {
        delete entry.y;
    }
    return { ...entries, [postId]: entry };
}

/**
 * Shows the button for a stored position more than a screen down, unless the page has already scrolled or its address
 * names a place in it. Returns the button, or null.
 */
export function offerResume(document, win, entry, label) {
    if (!entry || typeof entry.y !== 'number' || entry.y <= win.innerHeight || win.scrollY > 0
            || (win.location && win.location.hash)) {
        return null;
    }
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'm-button m-resume';
    button.textContent = label;
    const go = () => button.remove();
    button.addEventListener('click', () => {
        go();
        win.scrollTo({ top: entry.y });
    });
    win.addEventListener('scroll', go, { once: true });
    document.body.appendChild(button);
    return button;
}

/**
 * Starts all of it on a post's page; the post, the server's time and the translated words are on the module's own
 * script tag. Returns null on any other page.
 */
export function setup(document, win, storage, now = Date.now()) {
    const script = document.querySelector('script[id="m-reading-js"]');   // a <script>, which no post's text can be
    if (!script || !script.dataset.post) {
        return null;
    }
    const postId = script.dataset.post;
    const strings = {
        newLabel: script.dataset.new || 'New', one: script.dataset.one || '1 new comment since your last visit',
        many: script.dataset.many || '{n} new comments since your last visit', jump: script.dataset.jump || 'Go to the first',
        resume: script.dataset.resume || 'Continue where you left off',
    };
    let entries = prune(load(storage), now);
    const previous = entries[postId];
    const section = document.querySelector('section[id="post_replies"]');
    const state = { count: 0, first: null };
    const add = found => {
        state.count += found.count;
        state.first = state.first || found.first;
        summarise(document, section, state, strings);
    };
    if (previous && previous.s && section) {
        add(markNew(document, section, previous.s, strings.newLabel));
        document.addEventListener('htmx:afterSettle', event => {
            if (section.contains(event.target)) {
                add(markNew(document, event.target, previous.s, strings.newLabel));
            }
        });
    }
    entries = { ...entries, [postId]: { ...(previous || {}), s: script.dataset.now, t: now } };
    save(storage, entries);
    offerResume(document, win, previous, strings.resume);
    const leave = () => {
        entries = prune(remember(load(storage), postId, win, Date.now()), Date.now());
        save(storage, entries);
    };
    win.addEventListener('pagehide', leave);
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') {
            leave();
        }
    });
    return { postId, previous, state };
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    let storage = null;
    try {
        storage = window.localStorage;   // reading it throws where site data is blocked
    } catch (e) {
        storage = { getItem: () => null, setItem: () => {} };
    }
    setup(window.document, window, storage);
}
/* node:coverage enable */
