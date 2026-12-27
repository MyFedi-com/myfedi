// Tests of app/static/js/scripts.js on a page without set_theme.js or the classic navbar: the modern UI's
// compatibility shell. Run: npm run test:js.
//
// The file is a classic script, not a module, so it runs in a vm context with a small fake document. Most of its
// setups find nothing to set up there; runSetups logs the ones that throw, and the fake console keeps what it logs.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../../app/static/js/scripts.js', import.meta.url), 'utf8');

function element(id) {
    const listeners = {};
    return {
        id, value: '', style: {}, dataset: {},
        classList: { contains: () => false, add() {}, remove() {}, toggle() {} },
        addEventListener: (name, handler) => { listeners[name] = handler; },
        setAttribute() {},
        fire: name => listeners[name]({}),
    };
}

/** Run scripts.js on a page holding only the elements named by `ids`; ready() fires DOMContentLoaded. */
function compatPage(ids = []) {
    const elements = Object.fromEntries(ids.map(id => [id, element(id)]));
    const listeners = {};
    const errors = [];
    const document = {
        body: element('body'),
        getElementById: id => elements[id] || null,
        querySelector: () => null,
        querySelectorAll: () => [],
        addEventListener: (name, handler) => { listeners[name] = handler; },
    };
    const window = {
        addEventListener() {},
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        location: { href: '/' },
    };
    const context = vm.createContext({
        document, window, navigator: { userAgent: 'node' }, localStorage: { getItem: () => null, setItem() {} },
        location: window.location, console: { ...console, error: (...args) => errors.push(args.join(' ')) },
        setInterval: () => 0, clearInterval() {}, setTimeout: () => 0, clearTimeout() {},
        MutationObserver: class { observe() {} disconnect() {} },
        IntersectionObserver: class { observe() {} disconnect() {} },
        Intl,
        setupUserMentionSuggestions() {},   // user-mentions.js, which the page loads before this file
    });
    vm.runInContext(source, context);   // throws if the file stops at its top level
    return { context, elements, errors, ready: () => listeners.DOMContentLoaded() };
}

test('the file runs to its end without set_theme.js and without the install button', () => {
    const { context } = compatPage();
    // defined near the end of the file: only there if nothing above them stopped it
    assert.equal(vm.runInContext('typeof copyIcon', context), 'function');
    assert.equal(vm.runInContext('typeof checkmark', context), 'function');
});

test('the create community form fills its url from the name', () => {
    const page = compatPage(['community_name', 'url']);
    page.ready();
    page.elements.community_name.value = 'Night Owls  Club';
    page.elements.community_name.fire('keyup');
    assert.equal(page.elements.url.value, 'night_owls_club');
});

test('the classic navbar and light/dark setups skip quietly when their buttons are missing', () => {
    const page = compatPage();
    page.ready();
    for (const name of ['setupMobileNav', 'setupLightDark']) {
        assert.ok(!page.errors.some(line => line.startsWith(name + '()')), page.errors.join('\n'));
    }
});
