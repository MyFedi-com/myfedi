/** Opening web+ap links on this site: asks the browser, or takes it back. */

const SCHEME = 'web+ap';

/**
 * Wires the two buttons and says in the page what happened. The browser does not tell a page whether it agreed, so a
 * note in local storage says which of the two to show. Returns false where the page has none.
 */
export function setupProtocolHandler(document, navigator, storage) {
    const box = document.getElementById('protocol_handler');
    if (!box) {
        return false;
    }
    const add = document.getElementById('registerProtocolHandler');
    const remove = document.getElementById('unRegisterProtocolHandler');
    const status = box.querySelector('[role="status"]');
    const { url, key } = box.dataset;
    const show = (registered) => { add.hidden = registered; remove.hidden = !registered; };
    show(storage.getItem(key) === 'true');
    add.addEventListener('click', () => {
        if (typeof navigator.registerProtocolHandler !== 'function') {
            status.textContent = status.dataset.unsupported;
            return;
        }
        navigator.registerProtocolHandler(SCHEME, url);
        storage.setItem(key, 'true');
        status.textContent = status.dataset.asked;
        show(true);
        remove.focus();
    });
    remove.addEventListener('click', () => {
        const can = typeof navigator.unregisterProtocolHandler === 'function';
        if (can) {
            navigator.unregisterProtocolHandler(SCHEME, url);
        }
        status.textContent = can ? status.dataset.removed : status.dataset.unsupported;
        storage.removeItem(key);
        show(false);
        add.focus();
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupProtocolHandler(window.document, window.navigator, window.localStorage);
}
/* node:coverage enable */
