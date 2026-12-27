/** Adding a passkey on the modern Security page (classic's is in scripts.js). */

const YEAR = 60 * 60 * 24 * 365;

/** The response, or an error when the server refused. */
async function answered(response) {
    if (!response.ok) {
        throw new Error(response.statusText);
    }
    return response;
}

/**
 * The server's options, the browser's own prompt, then the server's check. Resolves to the account name the server
 * answers with, which the sign-in page reads back from the `passkey` cookie; throws when any step fails.
 */
export async function register(form, device, { fetch, startRegistration }) {
    const options = await (await answered(await fetch(form.dataset.options))).json();
    const credential = await startRegistration({ optionsJSON: options });
    const response = await answered(await fetch(form.dataset.verify, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ response: credential, device }),
    }));
    const name = (await response.text()).trim();
    if (name === 'FAILED') {
        throw new Error('refused');
    }
    return name;
}

/**
 * Shows the form and wires it: it is drawn hidden, since nothing but this script can make a passkey. A failure is
 * said in the page, in the form's alert region. Returns false where there is no form.
 */
export function setupPasskeyAdd(document, location, tools) {
    const form = document.querySelector('#add_passkey');
    if (!form) {
        return false;
    }
    const button = form.querySelector('button');
    const status = form.querySelector('[role="alert"]');
    form.hidden = false;
    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        status.textContent = '';
        button.disabled = true;
        try {
            const name = await register(form, form.querySelector('input').value.trim(), tools);
            document.cookie = `passkey=${encodeURIComponent(name)}; max-age=${YEAR}; path=/`;
            location.href = form.dataset.done;
        } catch {
            status.textContent = status.dataset.failed;
            button.disabled = false;
        }
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupPasskeyAdd(window.document, window.location, {
        fetch: window.fetch.bind(window),
        startRegistration: (options) => window.SimpleWebAuthnBrowser.startRegistration(options),
    });
}
/* node:coverage enable */
