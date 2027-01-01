/**
 * Post, comment and note text in the modern UI. Two enhancements over text that already reads without them:
 *
 * - each table goes in a region that scrolls sideways;
 * - a link to a footnote in the same text opens the footnote beside it, in a popover. Without popover support the link
 *   jumps to the footnote.
 */

export const PROSE = '.m-prose, .m-comment-body, .m-note-body';
const REGION = 'm-table-scroll';
// Each page's popover, kept here rather than found by id: text from a post could carry an element with any id
const pops = new WeakMap();

/** Gives each table in `root`'s text a region, unless it has one. Returns the regions made. */
export function wrapTables(document, root) {
    const made = [];
    for (const table of root.querySelectorAll(PROSE.split(', ').map(p => `${p} table`).join(', '))) {
        if (table.parentElement && table.parentElement.classList.contains(REGION)) {
            continue;
        }
        const region = document.createElement('div');
        region.className = REGION;
        table.parentNode.insertBefore(region, table);
        region.appendChild(table);
        made.push(region);
    }
    return made;
}

/**
 * Makes a region focusable and named while its table overflows it, so a keyboard can scroll it, and a plain box
 * otherwise, so a table that fits is not one more tab stop. Returns whether it overflows.
 */
export function fit(region, label) {
    if (region.scrollWidth > region.clientWidth) {
        region.setAttribute('tabindex', '0');
        region.setAttribute('role', 'region');
        region.setAttribute('aria-label', label);
        return true;
    }
    region.removeAttribute('tabindex');
    region.removeAttribute('role');
    region.removeAttribute('aria-label');
    return false;
}

/** Fits every region on the page. */
export function fitAll(document, label) {
    return [...document.querySelectorAll(`.${REGION}`)].map(region => fit(region, label));
}

/**
 * The footnote a click on `link` should show: an <li> in the same text whose id the link's #fragment names, else
 * null.
 */
export function footnoteFor(document, link) {
    const href = link.getAttribute('href') || '';
    const prose = link.closest(PROSE);
    if (!href.startsWith('#') || href.length < 2 || !prose) {
        return null;
    }
    let id;
    try {
        id = decodeURIComponent(href.slice(1));
    } catch (e) {
        return null;
    }
    const target = document.getElementById(id);
    if (!target || target.tagName !== 'LI' || !prose.contains(target)) {
        return null;
    }
    return target;
}

/**
 * The footnote's content for the popover: a copy, without the links that lead back to the reference and without ids,
 * which would be on the page twice.
 */
export function footnoteContent(footnote, link) {
    const backIds = new Set();
    for (let node = link; node && node !== footnote.ownerDocument.body; node = node.parentElement) {
        if (node.id) {
            backIds.add(`#${node.id}`);
        }
    }
    const copy = footnote.cloneNode(true);
    for (const anchor of copy.querySelectorAll('a[href^="#"]')) {
        if (backIds.has(anchor.getAttribute('href')) || anchor.classList.contains('footnoteBackLink')) {
            anchor.remove();
        }
    }
    copy.removeAttribute('id');
    for (const node of copy.querySelectorAll('[id]')) {
        node.removeAttribute('id');
    }
    return copy.childNodes;
}

/** Whether the browser has the popover API. */
export function popoverSupported(document) {
    const probe = document.createElement('div');
    return typeof probe.showPopover === 'function';
}

/** Puts the popover below the link, inside the window; above it when there is no room below. */
export function place(pop, rect, win) {
    const margin = 8;
    const width = pop.offsetWidth;
    const height = pop.offsetHeight;
    const left = Math.max(margin, Math.min(rect.left, win.innerWidth - width - margin));
    let top = rect.bottom + 6;
    if (top + height > win.innerHeight - margin && rect.top - height - 6 >= margin) {
        top = rect.top - height - 6;
    }
    pop.style.left = `${left}px`;
    pop.style.top = `${top}px`;
    return { left, top };
}

/** The page's one popover, made on first use. */
export function popover(document) {
    let pop = pops.get(document);
    if (!pop) {
        pop = document.createElement('div');
        pops.set(document, pop);
        pop.className = 'm-footnote-pop';
        pop.setAttribute('popover', 'auto');
        pop.setAttribute('tabindex', '-1');
        document.body.appendChild(pop);
    }
    return pop;
}

/** Opens the popover with the footnote beside `link`, and moves focus into it. */
export function showFootnote(document, win, link, footnote, label) {
    const pop = popover(document);
    pop.replaceChildren(...footnoteContent(footnote, link));
    pop.setAttribute('aria-label', label);
    pop.returnTo = link;
    pop.showPopover();
    place(pop, link.getBoundingClientRect(), win);
    pop.focus();
    return pop;
}

/**
 * Opens a footnote on a plain click of its link; a click with a modifier key stays the browser's. Escape or a click
 * outside closes it. Returns false without popover support.
 */
export function setupFootnotes(document, win, label) {
    if (!popoverSupported(document)) {
        return false;
    }
    document.addEventListener('click', event => {
        const link = event.target.closest && event.target.closest('a[href^="#"]');
        if (!link || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
            return;
        }
        const footnote = footnoteFor(document, link);
        if (!footnote) {
            return;
        }
        event.preventDefault();
        showFootnote(document, win, link, footnote, label);
    });
    // Closing with Escape or a click outside: focus goes back to the link, if it was in the popover
    document.addEventListener('toggle', event => {
        const pop = event.target;
        if (pop === pops.get(document) && event.newState === 'closed' && pop.returnTo
                && (document.activeElement === pop || pop.contains(document.activeElement))) {
            pop.returnTo.focus();
        }
    }, true);
    return true;
}

/**
 * Starts both on a page, and keeps the tables fitted as htmx brings in more text, the window is resized and a web
 * font arrives, which can make a table wider than the font it replaces did. The labels are on the module's own script
 * tag, translated.
 */
export function setup(document, win) {
    const script = document.querySelector('script[id="m-prose-js"]');   // a <script>, which no post's text can be
    const tableLabel = (script && script.dataset.tableLabel) || 'Table';
    const footnoteLabel = (script && script.dataset.footnoteLabel) || 'Footnote';
    wrapTables(document, document);
    fitAll(document, tableLabel);
    // Comments and cards htmx brings in later (lazy comments, Continue this thread, a feed's next page)
    document.addEventListener('htmx:afterSettle', event => {
        wrapTables(document, event.target);
        fitAll(document, tableLabel);
    });
    let pending = false;
    win.addEventListener('resize', () => {
        if (!pending) {
            pending = true;
            win.requestAnimationFrame(() => {
                pending = false;
                fitAll(document, tableLabel);
            });
        }
    });
    document.fonts.addEventListener('loadingdone', () => fitAll(document, tableLabel));
    setupFootnotes(document, win, footnoteLabel);
    return { tableLabel, footnoteLabel };
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setup(window.document, window);
}
/* node:coverage enable */
