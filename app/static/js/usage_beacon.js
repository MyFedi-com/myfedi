/**
 * Signed-out pages: tells the server once an hour (on every page where the browser refuses storage) that this browser
 * ran the page's script, for the admin's count of visitors that are browsers rather than crawlers (app/usage_stats.py,
 * record_script_run).
 *
 * Every browser dependency is passed in, so the tests drive it all under node. Only the bootstrap at the bottom
 * touches real globals.
 */

export const KEY = 'usage-beacon-hour';

/**
 * Sends the beacon unless one went this hour. The hour (UTC) of the last one is kept in localStorage; where storage
 * is refused the beacon goes anyway. Returns whether one was sent.
 */
export function sendBeacon({ document, storage, navigator, now }) {
    const script = document.getElementById('usage-beacon');
    if (!script || typeof navigator.sendBeacon !== 'function') return false;
    const hour = now().toISOString().slice(0, 13);
    try {
        if (storage.getItem(KEY) === hour) return false;
        storage.setItem(KEY, hour);
    } catch {
        // storage refused (a private window, a blocked site): one beacon a page, still counted once an hour
    }
    return navigator.sendBeacon(script.dataset.url);
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    let storage;
    try {
        storage = window.localStorage;
    } catch {
        storage = null;
    }
    sendBeacon({ document: window.document, storage, navigator: window.navigator, now: () => new Date() });
}
/* node:coverage enable */
