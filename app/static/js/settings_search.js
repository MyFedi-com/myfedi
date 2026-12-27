/** "Find a setting" on the settings page. The box is drawn hidden and only this script shows it. */

/**
 * A section's settings, each an array of its elements: a hint (`.field_hint`) goes with the field before it, and
 * headings belong to none.
 */
export function groupsOf(section) {
    const groups = [];
    for (const child of section.children) {
        if (/^H[1-6]$/.test(child.tagName)) {
            continue;
        }
        if (child.classList.contains('field_hint') && groups.length) {
            groups[groups.length - 1].push(child);
        } else {
            groups.push([child]);
        }
    }
    return groups;
}

/** Whether a setting's label and hints hold every one of `words`. */
export function matches(group, words) {
    const text = group.map(element => element.textContent).join(' ').toLowerCase();
    return words.every(word => text.includes(word));
}

/**
 * Hides the settings that do not match, and any section left empty. Returns how many words were asked for and how
 * many settings match.
 */
export function applyQuery(sections, query) {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    let shown = 0;
    for (const section of sections) {
        let any = false;
        for (const group of groupsOf(section)) {
            const visible = matches(group, words);
            group.forEach(element => { element.hidden = !visible; });
            if (visible) {
                shown += 1;
                any = true;
            }
        }
        section.hidden = !any;
    }
    return { words: words.length, shown };
}

/** The status sentence for a result, or '' when nothing was asked. */
export function describe(status, result) {
    if (!result.words) {
        return '';
    }
    if (!result.shown) {
        return status.dataset.none;
    }
    return (result.shown === 1 ? status.dataset.one : status.dataset.many).replace('{n}', String(result.shown));
}

/** Shows the box and wires it; Enter in it does not send the settings form. Returns false where the page has none. */
export function setupSettingsSearch(document) {
    const box = document.querySelector('.settings_search');
    if (!box) {
        return false;
    }
    const input = box.querySelector('input');
    const status = box.querySelector('[aria-live]');
    const sections = [...document.querySelectorAll('form section[id]')];
    box.hidden = false;
    input.addEventListener('input', () => {
        status.textContent = describe(status, applyQuery(sections, input.value));
    });
    input.addEventListener('keydown', event => {
        if (event.key === 'Enter') {
            event.preventDefault();
        }
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupSettingsSearch(window.document);
}
/* node:coverage enable */
