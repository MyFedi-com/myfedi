// Tests of app/templates/notifs.js, the notification stream that base.html and compat_base.html include for a signed-in
// member: a new direct message reloads its conversation, which marks its messages read, so it must do so only on that
// conversation's own page.
// Run: npm run test:js.
//
// notifs.js is a template of a classic script: its few placeholders are filled in and it runs in a vm context.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const template = readFileSync(new URL('../../app/templates/notifs.js', import.meta.url), 'utf8');
const source = template.replace(/\{\{[^}]*\}\}/g, 'x');

/** Runs notifs.js on a page at `pathname`; returns the stream it opened and the addresses it fetched. */
function page(pathname) {
    const fetched = [];
    const streams = [];
    const context = {
        location: { pathname, href: `https://site.example${pathname}` },
        console: { log() {} },
        document: { getElementById: () => null, getElementsByClassName: () => [] },
        fetch: (url) => { fetched.push(url); return new Promise(() => {}); },
        setTimeout() {},
        EventSource: function EventSource(url) { this.url = url; this.close = () => {}; streams.push(this); },
    };
    vm.runInNewContext(source, context);
    const arrive = (data) => streams.at(-1).onmessage({ data: JSON.stringify(data) });
    return { fetched, arrive };
}

test('a new message reloads its conversation on that conversation\'s page', () => {
    for (const path of ['/chat/5', '/chat/5/']) {
        const { fetched, arrive } = page(path);
        arrive({ conversation: 5 });
        assert.deepEqual(fetched, ['/chat/refresh-conversation/5'], path);
    }
});

test('on any other page, another conversation\'s included, a new message is left unread', () => {
    for (const path of ['/', '/notifications', '/chat/6', '/chat/50', '/chat/5x', '/post/5', '/u/someone/chat/5']) {
        const { fetched, arrive } = page(path);
        arrive({ conversation: 5 });
        assert.deepEqual(fetched, [], path);
    }
});

test('an event without a conversation reloads none', () => {
    const { fetched, arrive } = page('/chat/5');
    arrive({ other: true });
    assert.deepEqual(fetched, []);
});
