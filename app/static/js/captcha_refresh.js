/**
 * The registration captcha's "New code" button: a code that is hard to read, or to hear, can be swapped for another
 * without losing what the form already holds. The button is drawn hidden and only this script shows it, so without
 * JavaScript there is no button that does nothing.
 */

/**
 * Makes the button ask its data-url for a fresh uuid, image and audio, put them in place, empty the answer box and
 * move focus to it. A status line tells a screen reader what happened. Returns false where there is no button.
 */
export function setupCaptchaRefresh({ document, fetch }) {
    const button = document.getElementById('captcha-refresh-button');
    if (!button) {
        return false;
    }
    const status = document.getElementById('captcha-status');
    const image = document.getElementById('captcha-image');
    const uuid = document.getElementById('captcha-uuid');
    const audio = document.querySelector('#registration_captcha audio');
    const answer = document.querySelector('#registration_captcha input[name="captcha"]');
    button.hidden = false;
    button.addEventListener('click', async () => {
        button.disabled = true;
        try {
            const response = await fetch(button.dataset.url, { credentials: 'same-origin', cache: 'no-store' });
            if (!response.ok) {
                throw new Error(String(response.status));
            }
            const captcha = await response.json();
            uuid.value = captcha.uuid;
            image.src = captcha.image;
            if (audio) {
                audio.src = captcha.audio;
            }
            if (answer) {
                answer.value = '';
                answer.focus();
            }
            status.textContent = button.dataset.done;
        } catch {
            status.textContent = button.dataset.failed;
        } finally {
            button.disabled = false;
        }
    });
    return true;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupCaptchaRefresh({ document: window.document, fetch: window.fetch.bind(window) });
}
/* node:coverage enable */
