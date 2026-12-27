/**
 * Unsent posts and comments survive a mis-tap, a crash or a closed tab, and leaving a page with unsent text asks
 * first.
 *
 * - Drafts: the post composer's title and body (#title, #body), the comment box (#body) and each inline reply box
 *   (#textarea_in_reply_to_<id>) are saved to localStorage as they are typed, per page and per field, and put back
 *   into an empty field when the page is opened again. A draft is dropped when its form is sent (an inline reply: when
 *   htmx swaps its box away, on Comment or Cancel), after MAX_AGE_MS, and when the member logs out, so it does not
 *   outlive the session on a shared computer.
 * - Switching post type or community in the composer opens another page. The title, body, tags and community are
 *   carried over in sessionStorage, not cookies: browsers drop a cookie over about 4 KB, which would lose a long body.
 * - Leaving a page while a tracked field holds unsent text asks the browser's "leave this page?" question.
 *
 * When storage is unavailable (private windows, blocked site data) nothing is kept or carried over; the question is
 * still asked.
 */

export const PREFIX = 'piefed-draft:';
export const CARRY_PREFIX = 'piefed-carry:';
export const MAX_AGE_MS = 14 * 24 * 60 * 60 * 1000;
export const CARRIED_FIELDS = ['title', 'body', 'tags', 'communities'];
const CARRY_LINKS = '#type_of_post a, form #community_picker a';
const REPLY_BOX = 'textarea[id^="textarea_in_reply_to_"]';

/** The named storage, or null when the browser refuses it (reading window.localStorage itself can throw). */
export function storageOf(win, name) {
    try {
        const storage = win[name];
        const probe = PREFIX + 'probe';
        storage.setItem(probe, '1');
        storage.removeItem(probe);
        return storage;
    } catch (e) {
        return null;
    }
}

/** The storage key for a field's draft on the page at `pathname`. */
export function keyFor(pathname, field) {
    return PREFIX + pathname + '#' + field.id;
}

/** The fields of `form` whose text is kept: a body, the title beside it, an inline reply box. */
export function draftFields(form) {
    const fields = [];
    const body = form.querySelector('textarea#body');
    if (body) {
        fields.push(body);
        const title = form.querySelector('input#title');
        if (title) {
            fields.push(title);
        }
    }
    const reply = form.querySelector(REPLY_BOX);
    if (reply) {
        fields.push(reply);
    }
    return fields;
}

/** Keeps `value` under `key` with the time, or drops the draft when it is blank. Never throws. */
export function save(storage, key, value, now) {
    try {
        if (value.trim()) {
            storage.setItem(key, JSON.stringify({ v: value, t: now }));
        } else {
            storage.removeItem(key);
        }
    } catch (e) {
        // full or refused: the draft is a convenience, the page goes on without it
    }
}

/** The saved text under `key`, or null when there is none; one too old or not ours is removed. */
export function load(storage, key, now) {
    const raw = storage.getItem(key);
    if (raw === null) {
        return null;
    }
    try {
        const draft = JSON.parse(raw);
        if (typeof draft.v === 'string' && typeof draft.t === 'number' && now - draft.t <= MAX_AGE_MS) {
            return draft.v;
        }
    } catch (e) {
        // not JSON: dropped below
    }
    storage.removeItem(key);
    return null;
}

/** The storage's keys that start with `prefix`, collected first, since removing one shifts the others. */
function keysWith(storage, prefix) {
    const keys = [];
    for (let i = 0; i < storage.length; i++) {
        const key = storage.key(i);
        if (key !== null && key.startsWith(prefix)) {
            keys.push(key);
        }
    }
    return keys;
}

/** Drops every draft older than MAX_AGE_MS, or unreadable. */
export function sweep(storage, now) {
    keysWith(storage, PREFIX).forEach(key => load(storage, key, now));
}

/** Drops every draft. */
export function clearAll(storage) {
    keysWith(storage, PREFIX).forEach(key => storage.removeItem(key));
}

/**
 * Switching post type or community: keeps the four composer fields for the page the link opens. `carried` is told
 * when they all were, so leaving for that page does not ask about text that is not being lost.
 */
export function setupCarry(doc, session, carried = () => {}) {
    doc.querySelectorAll(CARRY_LINKS).forEach(link => {
        link.addEventListener('click', () => {
            try {
                CARRIED_FIELDS.forEach(id => {
                    const field = doc.getElementById(id);
                    if (field) {
                        session.setItem(CARRY_PREFIX + id, field.value);
                    }
                });
                carried();
            } catch (e) {
                // refused: the next page opens empty, as without a script, and leaving still asks
            }
        });
    });
}

/** On the composer, puts carried fields back, once. Returns whether any was. */
export function restoreCarried(doc, session) {
    if (!doc.getElementById('type_of_post')) {
        return false;
    }
    let restored = false;
    CARRIED_FIELDS.forEach(id => {
        const value = session.getItem(CARRY_PREFIX + id);
        session.removeItem(CARRY_PREFIX + id);
        const field = doc.getElementById(id);
        if (field && value) {
            field.value = value;
            restored = true;
        }
    });
    return restored;
}

/** Whether `field` holds text the member typed and has not sent. */
export function unsent(field) {
    return field.isConnected !== false && field.value.trim() !== '' && field.value !== field.defaultValue;
}

/**
 * Starts all of it on a page. The returned `scan` tracks forms added since, and `prune` forgets fields that have left
 * the page; both also run on htmx's events.
 */
export function setupDrafts(doc, win, now = () => Date.now()) {
    const storage = storageOf(win, 'localStorage');
    const session = storageOf(win, 'sessionStorage');
    const tracked = [];
    const forms = new Set();
    let leaving = false;

    if (session) {
        setupCarry(doc, session, () => { leaving = true; });
        restoreCarried(doc, session);
    }
    if (storage) {
        sweep(storage, now());
    }

    function track(form) {
        if (forms.has(form)) {
            return;
        }
        const fields = draftFields(form);
        if (fields.length === 0) {
            return;
        }
        forms.add(form);
        const keys = fields.map(field => keyFor(win.location.pathname, field));
        fields.forEach((field, i) => {
            tracked.push(field);
            if (!storage) {
                return;
            }
            if (field.value.trim() === '') {
                const draft = load(storage, keys[i], now());
                if (draft !== null) {
                    field.value = draft;
                }
            } else if (field.value !== field.defaultValue) {
                save(storage, keys[i], field.value, now());   // carried over from another composer page
            }
            field.addEventListener('input', () => save(storage, keys[i], field.value, now()));
        });
        if ((form.getAttribute('method') || '').toLowerCase() === 'post') {
            form.addEventListener('submit', () => {
                leaving = true;
                if (storage) {
                    keys.forEach(key => storage.removeItem(key));
                }
            });
        }
    }

    // An inline reply is sent, or cancelled, by htmx swapping its box out of the page; a preview leaves it in place.
    // Once a request has settled, a field that has left the page has had its say: its draft goes.
    function prune() {
        for (let i = tracked.length - 1; i >= 0; i--) {
            if (tracked[i].isConnected === false) {
                if (storage) {
                    storage.removeItem(keyFor(win.location.pathname, tracked[i]));
                }
                tracked.splice(i, 1);
            }
        }
    }

    function scan() {
        doc.querySelectorAll('form').forEach(track);
    }

    scan();
    doc.addEventListener('htmx:load', scan);   // inline reply boxes arrive later
    doc.addEventListener('htmx:afterSettle', prune);
    win.addEventListener('beforeunload', event => {
        if (!leaving && tracked.some(unsent)) {
            event.preventDefault();
            event.returnValue = '';   // older browsers show the question only when this is set
        }
    });
    doc.addEventListener('click', event => {
        const link = event.target && event.target.closest ? event.target.closest('a[href$="/auth/logout"]') : null;
        if (link && storage) {
            clearAll(storage);
        }
    });
    return { tracked, scan, prune };
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupDrafts(window.document, window);
}
/* node:coverage enable */
