// A conversation's page in the modern UI: when a message arrives in it, the list is asked for again, which marks the
// messages read (chat.chat_conversation), so only the conversation on the page is ever reloaded. The list's box keeps
// to its newest message by CSS. The stream is the notification server's, reopened after a break as classic does.
export const RETRY_MS = 1000;
export const RETRIES = 1000;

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
