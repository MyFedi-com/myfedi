/**
 * The customizer's preview bridge. Loaded only on a valid preview (app/tokens/preview.py), which names the
 * customizer's origin in this script's data-origin. It talks to that origin alone, checked exactly both ways: a
 * message from anywhere else is ignored, and every message out is addressed to it.
 *
 * In:  {type: 'tokens', set}       compile the set on the server (the generator publishing uses) and show it live
 *      {type: 'select-mode', on}   outline themable elements under the pointer; a click selects one
 *      {type: 'list'}              the selectable elements, for a keyboard alternative to clicking
 *      {type: 'select', index}     select one of the listed elements
 *      {type: 'audit'}             run axe-core in the page
 * Out: ready, applied, failed, selected, elements, audit, audit-failed.
 *
 * Its own elements are found by tag and id together: a post may carry an id (sanitised HTML keeps them), and one
 * named like these must not stand in for them.
 */

export const LIVE_ID = 'm-token-live';
export const LIST_MAX = 200;
/** Roles for elements the templates did not mark with data-token-role, by class. The first match wins. */
export const CLASS_ROLES = [
    ['m-button-secondary', ['surface-raised', 'text', 'control-border']],
    ['m-button', ['accent', 'accent-text']],
    ['m-input', ['surface-raised', 'text', 'control-border']],
    ['m-card', ['surface-raised', 'border']],
    ['m-hint', ['text-muted']],
    ['m-error', ['danger']],
    ...[1, 2, 3, 4, 5, 6, 7, 8].map(n => [`m-flair-${n}`, [`flair-${n}`, 'text']]),
    ['m-chip', ['flair-8', 'text']],
    ['m-mark', ['flair-8', 'text']],
];
const SELECTABLE = '[data-token-role], a[href], ' + CLASS_ROLES.map(([name]) => `.${name}`).join(', ');

/** The token roles of one element: its data-token-role, else its class's, else a link's. */
export function ownRoles(element) {
    const marked = element.getAttribute && element.getAttribute('data-token-role');
    if (marked) {
        return marked.split(/\s+/).filter(Boolean);
    }
    const classes = element.classList;
    if (classes) {
        for (const [name, roles] of CLASS_ROLES) {
            if (classes.contains(name)) {
                return roles;
            }
        }
    }
    return element.tagName === 'A' ? ['link'] : [];
}

/** The nearest element, from `element` up, that has roles, with them. */
export function rolesOf(element) {
    for (let node = element; node; node = node.parentElement) {
        const roles = ownRoles(node);
        if (roles.length) {
            return { element: node, roles };
        }
    }
    return { element: null, roles: [] };
}

/** A short name for an element: its tag and the start of its text. */
export function label(element) {
    const text = (element.getAttribute('aria-label') || element.textContent || '').replace(/\s+/g, ' ').trim();
    return `${element.tagName.toLowerCase()}${text ? `: ${text.slice(0, 60)}` : ''}`;
}

/** The URL that compiles a set for this page's preview, or null when nothing is previewed. */
export function compileUrl(document) {
    const link = document.querySelector('link#m-token-preview');
    return link ? link.getAttribute('href').replace(/\/draft\.css$/, '/compile') : null;
}

/**
 * Compiles `set` on the server and shows it in place of the draft's stylesheet. Resolves to the message to send back,
 * never throws for a refusal.
 */
export async function applySet(document, fetch, set) {
    const url = compileUrl(document);
    if (!url) {
        return { type: 'failed', failures: ['this page has no previewed layer'] };
    }
    let response;
    try {
        response = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(set), credentials: 'omit' });
    } catch {
        return { type: 'failed', failures: ['the preview could not reach the site'] };
    }
    if (!response.ok) {
        const answer = await response.json().catch(() => ({}));
        return { type: 'failed', failures: Array.isArray(answer.failures) ? answer.failures : ['refused'] };
    }
    const css = await response.text();
    const link = document.querySelector('link#m-token-preview');
    let live = document.querySelector(`style#${LIVE_ID}`);
    if (!live) {
        live = document.createElement('style');
        live.id = LIVE_ID;
        link.after(live);
    }
    live.textContent = css;   // text, never markup: a <style>'s content is not parsed as HTML
    link.disabled = true;
    return { type: 'applied' };
}

/** The first LIST_MAX selectable elements, as the customizer lists them. */
export function listElements(document) {
    return [...document.querySelectorAll(SELECTABLE)].slice(0, LIST_MAX)
        .map((element, index) => ({ index, roles: rolesOf(element).roles, label: label(element) }));
}

/** axe-core's violations, cut down to what the customizer shows. */
export function summarise(results) {
    return results.violations.map(violation => ({
        id: violation.id, impact: violation.impact, help: violation.help, nodes: violation.nodes.length,
        targets: violation.nodes.slice(0, 5).map(node => String(node.target)),
    }));
}

/** Loads axe-core (once), runs it over the page and resolves to the message to send back. */
export function audit(window, document, axeUrl) {
    const run = () => window.axe.run(document, { resultTypes: ['violations'] })
        .then(results => ({ type: 'audit', violations: summarise(results) }));
    if (window.axe) {
        return run();
    }
    return new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = axeUrl;
        script.onload = () => resolve(run());
        script.onerror = () => reject(new Error('axe-core did not load'));
        document.head.append(script);
    });
}

/**
 * Listens to the customizer and tells it the page is ready. Returns null when the page is not framed or carries no
 * bridge.
 */
export function setupBridge(window, document, fetch) {
    const script = document.querySelector('script#m-token-bridge');
    if (!script || window.parent === window) {
        return null;
    }
    const origin = script.dataset.origin;
    const post = message => window.parent.postMessage(message, origin);
    let selecting = false;
    let hovered = null;
    let listed = [];
    const select = element => {
        document.querySelectorAll('.m-token-selected').forEach(node => node.classList.remove('m-token-selected'));
        const found = rolesOf(element);
        if (found.element) {
            found.element.classList.add('m-token-selected');
            post({ type: 'selected', roles: found.roles, label: label(found.element) });
        }
    };
    const over = event => {
        if (hovered) {
            hovered.classList.remove('m-token-hover');
        }
        hovered = rolesOf(event.target).element;
        if (hovered) {
            hovered.classList.add('m-token-hover');
        }
    };
    const click = event => {
        event.preventDefault();
        event.stopPropagation();
        select(event.target);
    };
    const handlers = {
        tokens: data => applySet(document, fetch, data.set).then(post),
        'select-mode': data => {
            selecting = data.on === true;
            const method = selecting ? 'addEventListener' : 'removeEventListener';
            document[method]('mouseover', over, true);
            document[method]('click', click, true);
            if (!selecting && hovered) {
                hovered.classList.remove('m-token-hover');
                hovered = null;
            }
        },
        list: () => {
            listed = [...document.querySelectorAll(SELECTABLE)].slice(0, LIST_MAX);
            post({ type: 'elements', elements: listElements(document) });
        },
        select: data => {
            if (Number.isInteger(data.index) && listed[data.index]) {
                select(listed[data.index]);
            }
        },
        audit: () => audit(window, document, script.dataset.axe).then(post,
            error => post({ type: 'audit-failed', reason: String(error.message) })),
    };
    const receive = event => {
        if (event.origin !== origin || event.source !== window.parent) {
            return;   // only the customizer that frames this preview
        }
        const data = event.data;
        const handler = data && typeof data.type === 'string' && Object.hasOwn(handlers, data.type)
            ? handlers[data.type] : null;
        if (handler) {
            handler(data);
        }
    };
    window.addEventListener('message', receive);
    post({ type: 'ready' });
    return receive;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupBridge(window, window.document, window.fetch.bind(window));
}
/* node:coverage enable */
