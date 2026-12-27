/** A conversation's page in the modern UI: shows a message as it arrives. The stream is the notification server's. */

export const RETRY_MS = 1000;
export const RETRIES = 1000;

/**
 * The live view of one conversation's list; call `open()` to start it. A message in this conversation asks for the
 * list again, which marks its messages read (chat.chat_conversation), so a message in any other is ignored. A broken
 * stream is reopened after RETRY_MS, up to RETRIES times.
 */
export function createChatLive({ list, status, fetch, EventSource, setTimeout }) {
    const { conversation, refresh, stream, arrived } = list.dataset;
    let tries = 0;

    async function reload() {
        const response = await fetch(refresh);
        if (!response.ok) {
            return;
        }
        list.innerHTML = await response.text();
        if (status) {
            status.textContent = arrived;
        }
    }

    function open() {
        const source = new EventSource(stream);
        source.onmessage = event => {
            const data = JSON.parse(event.data);
            return String(data.conversation) === conversation ? reload() : undefined;
        };
        source.onerror = () => {
            source.close();
            tries += 1;
            if (tries < RETRIES) {
                setTimeout(open, RETRY_MS);
            }
        };
    }

    return { open };
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    const list = window.document.getElementById('conversation');
    if (list?.dataset.stream) {
        createChatLive({
            list,
            status: window.document.getElementById('sr_status'),
            fetch: url => window.fetch(url, { headers: { 'X-PF-UI': 'modern' } }),
            EventSource: window.EventSource,
            setTimeout: window.setTimeout.bind(window),
        }).open();
    }
}
/* node:coverage enable */
