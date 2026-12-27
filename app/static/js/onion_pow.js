/**
 * Onion login and registration: solves the form's proof-of-work before it is sent. The bot challenge (anoobis.js)
 * uses the same solver.
 *
 * The form's hidden pow_nonce input carries the challenge's salt and difficulty (data-salt, data-bits). The nonce
 * sought is the first of 0, 1, 2 ... written in base 36 for which sha256("<salt>:<nonce>") starts with at least
 * `bits` zero bits: app/onion_guard.py's verify_pow makes the same check (tests/js/onion_pow.test.mjs and
 * tests/test_onion_pow.py share a vector). No library: crypto.subtle only.
 *
 * Every browser dependency is passed in, so the tests drive it all under node. Only the bootstrap at the bottom
 * touches real globals.
 */

export const BATCH = 64;    // hashes in flight at once: one await per hash would cost more than the hash

/** How many zero bits `bytes` starts with. */
export function leadingZeroBits(bytes) {
    let bits = 0;
    for (const byte of bytes) {
        if (byte === 0) {
            bits += 8;
            continue;
        }
        return bits + Math.clz32(byte) - 24;
    }
    return bits;
}

/** The nonce at `index` in counting order. */
export function nonceAt(index) {
    return index.toString(36);
}

/**
 * The first nonce that meets `bits`, in counting order whatever `batch` is, so it is the one the Python reference
 * finds. `digest(bytes)` resolves to an ArrayBuffer.
 */
export async function solve(salt, bits, digest, batch = BATCH) {
    const encoder = new TextEncoder();
    for (let start = 0; ; start += batch) {
        const nonces = Array.from({ length: batch }, (_, offset) => nonceAt(start + offset));
        const hashes = await Promise.all(nonces.map(nonce => digest(encoder.encode(`${salt}:${nonce}`))));
        const found = hashes.findIndex(hash => leadingZeroBits(new Uint8Array(hash)) >= bits);
        if (found >= 0) return nonces[found];
    }
}

/**
 * Holds the form's submit until the proof is solved, then sends it. Where crypto.subtle is missing (it is only
 * offered to secure contexts) or a hash fails, the page's hidden link to the no-JavaScript wait step is shown
 * instead; without crypto.subtle the form is not held at all.
 */
export function setupOnionPow({ document, subtle }) {
    const nonce = document.querySelector('input[name="pow_nonce"]');
    if (!nonce) return false;
    const offerWait = () => {
        const fallback = document.getElementById('onion_pow_fallback');
        if (fallback) fallback.hidden = false;
    };
    if (!subtle) {
        offerWait();
        return false;
    }
    const form = nonce.form;
    // A browser can restore an old value into the field (Firefox does, on reload, for hidden inputs): it belongs to
    // an old challenge, so it is cleared, and only this page's own solve counts.
    nonce.value = '';
    let solved = false;
    let solving = false;
    // Back to a page the browser kept in its back-forward cache: the script does not run again, and the proof it
    // solved was spent by the submit that left the page. It is forgotten, so the next submit solves afresh.
    document.defaultView.addEventListener('pageshow', event => {
        if (!event.persisted) return;
        solved = false;
        nonce.value = '';
    });
    form.addEventListener('submit', async event => {
        if (solved) return;                   // this is the resubmit after the solve, let it go
        event.preventDefault();
        if (solving) return;
        solving = true;
        const submitter = event.submitter ?? undefined;
        if (submitter) submitter.disabled = true;
        try {
            nonce.value = await solve(nonce.dataset.salt, Number(nonce.dataset.bits),
                                      data => subtle.digest('SHA-256', data));
            solved = true;
        } catch {
            offerWait();
        } finally {
            solving = false;
            if (submitter) submitter.disabled = false;
        }
        if (solved) form.requestSubmit(submitter);
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupOnionPow({ document: window.document, subtle: window.crypto?.subtle });
}
/* node:coverage enable */
