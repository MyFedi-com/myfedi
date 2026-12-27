// Tests of app/static/js/chat_live.js: a new message reloads its own conversation's page and no other, since reloading
// marks the messages read. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { RETRIES, RETRY_MS, createChatLive } from '../../app/static/js/chat_live.js';

/** An open conversation 5 with fake fetch, EventSource and setTimeout; arrive() delivers a message on the stream. */
function page({ ok = true, status = { textContent: '' } } = {}) {
    const fetched = [];
    const streams = [];
    const waits = [];
    const list = { innerHTML: 'old', dataset: { conversation: '5', refresh: '/refresh/5', stream: 'https://push.example/s', arrived: 'New message' } };
    createChatLive({
        list, status,
        fetch: async url => { fetched.push(url); return { ok, text: async () => 'new' }; },
        EventSource: function EventSource(url) { this.url = url; this.close = () => { this.closed = true; }; streams.push(this); },
        setTimeout: (again, ms) => waits.push({ again, ms }),
    }).open();
    return { fetched, streams, waits, list, status, arrive: data => streams.at(-1).onmessage({ data: JSON.stringify(data) }) };
}

test('a message in this conversation reloads the list and says so', async () => {
    const { arrive, fetched, list, status, streams } = page();
    assert.equal(streams[0].url, 'https://push.example/s');
    await arrive({ conversation: 5 });
    assert.deepEqual(fetched, ['/refresh/5']);
    assert.equal(list.innerHTML, 'new');
    assert.equal(status.textContent, 'New message');
});

test('a message elsewhere, or another kind of event, leaves everything unread', async () => {
    const { arrive, fetched } = page();
    await arrive({ conversation: 55 });
    await arrive({ notifs_changed: true });
    assert.deepEqual(fetched, []);
});

test('an answer that is not a page changes nothing, and a page without a status region still reloads', async () => {
    const failed = page({ ok: false });
    await failed.arrive({ conversation: 5 });
    assert.equal(failed.list.innerHTML, 'old');
    const quiet = page({ status: null });
    await quiet.arrive({ conversation: 5 });
    assert.equal(quiet.list.innerHTML, 'new');
});

test('a broken stream is closed and opened again, a limited number of times', () => {
    const { streams, waits } = page();
    for (let i = 1; i < RETRIES; i += 1) {
        streams.at(-1).onerror();
        assert.equal(streams.at(-1).closed, true);
        assert.equal(waits.at(-1).ms, RETRY_MS);
        waits.at(-1).again();
    }
    streams.at(-1).onerror();
    assert.equal(waits.length, RETRIES - 1);
    assert.equal(streams.length, RETRIES);
});
