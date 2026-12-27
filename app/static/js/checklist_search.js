/**
 * A search box for a long list of checkboxes (a MultiCheckboxField with `data-checklist-search`), such as the content
 * languages in the settings. The checkboxes stay the form's own, so what is sent is unchanged, and without scripts
 * the plain list is shown. The words come from the list's data attributes, translated on the server.
 */

/** `text` in lower case without its accents, for matching. */
export function fold(text) {
    return text.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
}

/** The words of a query, folded. */
export function wordsOf(query) {
    return fold(query).split(/\s+/).filter(Boolean);
}

/** Whether an option's name holds every one of `words` (already folded). */
export function optionMatches(name, words) {
    const folded = fold(name);
    return words.every(word => folded.includes(word));
}

/** The list's options: each item with its checkbox and its name. */
export function optionsOf(list) {
    return [...list.querySelectorAll('li')].map(item => ({
        item, box: item.querySelector('input'), name: item.textContent.trim(),
    })).filter(option => option.box);
}

/** `template` with each {key} replaced by its value, the first time it occurs. */
export function fill(template, values) {
    return Object.entries(values).reduce((text, [key, value]) => text.replace(`{${key}}`, String(value)), template);
}

/**
 * Puts the search box before `list` and returns it, or null for a list with no options. What is ticked is shown above
 * the box as buttons that untick it; typing shows only the options whose name holds every word typed. Enter ticks the
 * first unticked match and empties the box; Down moves to the first match; Escape empties the box. "Show all" opens
 * the whole list.
 */
export function setupChecklistSearch(document, list) {
    const words = list.dataset;
    const options = optionsOf(list);
    if (!options.length) {
        return null;
    }
    const make = (tag, attrs = {}, text = '') => {
        const el = document.createElement(tag);
        Object.entries(attrs).forEach(([name, value]) => { if (value !== undefined) el.setAttribute(name, value); });
        el.textContent = text;
        return el;
    };
    const base = list.id;
    const picker = make('div', { class: 'checklist_search' });
    const chosen = make('ul', { class: 'checklist_chosen', 'aria-label': words.checklistChosen });
    const empty = make('p', { class: 'checklist_empty' }, words.checklistEmpty);
    const row = make('div', { class: 'checklist_row' });
    const input = make('input', {
        type: 'search', id: `${base}-search`, class: list.dataset.checklistInputClass, autocomplete: 'off',
        placeholder: words.checklistPlaceholder, 'aria-controls': base, 'aria-describedby': `${base}-status`,
    });
    const toggle = make('button', {
        type: 'button', class: list.dataset.checklistButtonClass, 'aria-controls': base, 'aria-expanded': 'false',
    }, words.checklistAll);
    const status = make('p', { class: 'checklist_status', id: `${base}-status`, 'aria-live': 'polite' });
    input.value = '';
    row.append(input, toggle);
    picker.append(chosen, empty, row, status);
    list.parentElement.insertBefore(picker, list);
    const label = document.querySelector(`label[for="${base}"]`);
    if (label) {
        label.setAttribute('for', input.id);
    }
    let showAll = false;

    function renderChosen() {
        const ticked = options.filter(option => option.box.checked);
        chosen.replaceChildren(...ticked.map(option => {
            const item = make('li');
            const button = make('button', {
                type: 'button', class: 'checklist_chip', 'aria-label': fill(words.checklistRemove, { name: option.name }),
            }, `${option.name} ×`);
            button.addEventListener('click', () => {
                const at = ticked.indexOf(option);
                option.box.checked = false;
                renderChosen();
                status.textContent = fill(words.checklistRemoved, { name: option.name });
                const left = chosen.querySelectorAll('button');
                (left[Math.min(at, left.length - 1)] || input).focus();
            });
            item.appendChild(button);
            return item;
        }));
        chosen.hidden = !ticked.length;
        empty.hidden = !!ticked.length;
    }

    function filter() {
        const query = wordsOf(input.value);
        let shown = 0;
        for (const option of options) {
            option.item.hidden = !optionMatches(option.name, query);
            shown += option.item.hidden ? 0 : 1;
        }
        list.hidden = !query.length && !showAll;
        if (!query.length) {
            status.textContent = '';
        } else if (!shown) {
            status.textContent = words.checklistNone;
        } else {
            status.textContent = fill(shown === 1 ? words.checklistOne : words.checklistMany, { n: shown });
        }
        return options.filter(option => !option.item.hidden);
    }

    input.addEventListener('input', filter);
    input.addEventListener('keydown', event => {
        if (event.key === 'Enter') {
            event.preventDefault();   // never sends the settings form
            const first = filter().find(option => !option.box.checked);
            if (first && input.value.trim()) {
                first.box.checked = true;
                input.value = '';
                filter();
                renderChosen();
                status.textContent = fill(words.checklistAdded, { name: first.name });
            }
        } else if (event.key === 'Escape' && input.value) {
            event.preventDefault();
            input.value = '';
            filter();
        } else if (event.key === 'ArrowDown' && !list.hidden) {
            const first = options.find(option => !option.item.hidden);
            if (first) {
                event.preventDefault();
                first.box.focus();
            }
        }
    });
    toggle.addEventListener('click', () => {
        showAll = !showAll;
        toggle.setAttribute('aria-expanded', String(showAll));
        toggle.textContent = showAll ? words.checklistFewer : words.checklistAll;
        if (showAll) {
            input.value = '';
        }
        filter();
    });
    list.addEventListener('change', renderChosen);
    renderChosen();
    filter();
    return picker;
}

/** Sets up every such list on the page and returns their search boxes. */
export function setupAll(document) {
    return [...document.querySelectorAll('ul[data-checklist-search]')].map(list => setupChecklistSearch(document, list))
        .filter(Boolean);
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupAll(window.document);
}
/* node:coverage enable */
