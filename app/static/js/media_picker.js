/**
 * The compose form's "Insert image" on modern pages, and the markdown editor when the member turned it on. Classic's
 * media_library.js needs Bootstrap's dropdowns and shows its buttons only on hover; this is the same library for
 * keyboards too. Uploads go to the alpha API, as classic's do.
 */

export const LIST = '/api/alpha/user/media?limit=50';
export const UPLOAD = '/api/alpha/upload/image';
export const DELETE = '/api/alpha/image/delete';

/** The Markdown for an image put between `before` and `after`, on a line of its own unless the text is empty. */
export function markdownFor(before, after, alt, url) {
    const lead = before.trim().length === 0 ? '' : '\n';
    const trail = after.trim().length === 0 && before.trim().length === 0 ? '' : '\n';
    // Brackets in the description would end the markdown's alt text early
    return `${lead}![${alt.replace(/[[\]]/g, '')}](${url})${trail}`;
}

/** Puts the image at the textarea's cursor, moves the cursor after it, and returns the Markdown. */
export function insertAt(textarea, alt, url) {
    const at = textarea.selectionStart;
    const before = textarea.value.substring(0, at);
    const after = textarea.value.substring(at);
    const markdown = markdownFor(before, after, alt, url);
    textarea.value = before + markdown + after;
    textarea.focus();
    textarea.setSelectionRange(at + markdown.length, at + markdown.length);
    return markdown;
}

/**
 * The dialog of the member's images: each is a button that inserts `![description](url)` at the cursor, with a delete
 * button that asks once more before it deletes. Its words come from the dialog's data attributes.
 */
export class MediaPicker {
    constructor(document, fetch, dialog, textarea) {
        this.document = document;
        this.fetch = fetch;
        this.dialog = dialog;
        this.textarea = textarea;
        this.list = dialog.querySelector('.m-media-list');
        this.status = dialog.querySelector('[aria-live]');
        this.alt = dialog.querySelector('input[type="text"]');
        this.file = dialog.querySelector('input[type="file"]');
        this.text = dialog.dataset;
    }

    /** Shows a message in the dialog's status region, or clears it. */
    say(message) {
        this.status.textContent = message || '';
    }

    /** Opens the dialog and loads the images. */
    open() {
        this.dialog.showModal();
        return this.load();
    }

    /** Lists the member's images, and returns how many there are. */
    async load() {
        this.say(this.text.loading);
        let media;
        try {
            const response = await this.fetch(LIST, { credentials: 'same-origin' });
            if (!response.ok) {
                throw new Error(String(response.status));
            }
            media = (await response.json()).media || [];
        } catch {
            this.say(this.text.errorLoading);
            return 0;
        }
        this.list.replaceChildren(...media.map(image => this.item(image)));
        this.say(media.length ? '' : this.text.noImages);
        return media.length;
    }

    /** One image's row: the button that inserts it and the one that deletes it. */
    item(image) {
        const document = this.document;
        const row = document.createElement('li');
        const pick = document.createElement('button');
        pick.type = 'button';
        pick.className = 'm-media-pick';
        const thumb = document.createElement('img');
        thumb.src = image.url;
        thumb.alt = '';
        thumb.loading = 'lazy';
        const name = document.createElement('span');
        name.textContent = image.name;
        pick.append(thumb, name);
        pick.addEventListener('click', () => this.pick(image));
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'm-link-button';
        remove.textContent = this.text.delete;
        remove.addEventListener('click', () => this.remove(image, remove));
        row.append(pick, remove);
        return row;
    }

    /** Closes the dialog and inserts the image, described by the dialog's text or else its file name. */
    pick(image) {
        const alt = this.alt.value.trim() || image.name;
        this.alt.value = '';
        this.dialog.close();
        return insertAt(this.textarea, alt, image.url);
    }

    /** Deletes the image on the button's second press; the first only asks. Returns whether it was deleted. */
    async remove(image, button) {
        if (!('armed' in button.dataset)) {
            button.dataset.armed = '';
            button.textContent = this.text.confirmDelete;
            return false;
        }
        try {
            const response = await this.fetch(DELETE, {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ file: image.url }),
            });
            if (!response.ok) {
                throw new Error(String(response.status));
            }
        } catch {
            this.say(this.text.deleteError);
            return false;
        }
        await this.load();
        return true;
    }

    /** Uploads the chosen file, if it is an image, and lists it. Returns whether it was uploaded. */
    async upload(FormData) {
        const file = this.file.files[0];
        if (!file) {
            this.say(this.text.selectFile);
            return false;
        }
        if (!file.type.startsWith('image/')) {
            this.say(this.text.selectImage);
            return false;
        }
        this.say(this.text.uploading);
        const form = new FormData();
        form.append('file', file);
        try {
            const response = await this.fetch(UPLOAD, { method: 'POST', credentials: 'same-origin', body: form });
            if (!response.ok) {
                throw new Error(String(response.status));
            }
        } catch {
            this.say(this.text.uploadError);
            return false;
        }
        this.file.value = '';
        await this.load();
        this.say(this.text.uploadSuccess);
        return true;
    }
}

/**
 * Starts the markdown editor (classic's DownArea); its image tool opens the picker instead. Returns whether it does.
 */
export function startEditor(DownArea, textarea, openPicker) {
    new DownArea({ elem: textarea, resize: DownArea.RESIZE_VERTICAL, hide: ['heading', 'bold-italic'], value: textarea.value });
    const wrapper = textarea.closest('.downarea');
    const tool = wrapper ? wrapper.querySelector('.downarea-toolbar-tool[data-action="image"]') : null;
    if (!tool || !openPicker) {
        return false;
    }
    const fresh = tool.cloneNode(true);   // drops DownArea's own handler
    tool.replaceWith(fresh);
    fresh.addEventListener('click', event => {
        event.preventDefault();
        event.stopPropagation();
        openPicker();
    });
    return true;
}

/**
 * Wires the button, the dialog and the editor. The button is drawn hidden and only this shows it; without scripts the
 * form takes an image as an attachment instead. Returns the picker, or null.
 */
export function setupMediaPicker(document, fetch, FormData, DownArea) {
    const button = document.querySelector('[data-media-picker]');
    const textarea = button ? document.getElementById(button.dataset.mediaPicker) : null;
    const dialog = document.getElementById('m-media-dialog');
    let picker = null;
    if (button && textarea && dialog && typeof dialog.showModal === 'function') {
        picker = new MediaPicker(document, fetch, dialog, textarea);
        button.hidden = false;
        button.addEventListener('click', () => picker.open());
        dialog.querySelector('[data-upload]').addEventListener('click', () => picker.upload(FormData));
        dialog.querySelector('[data-close]').addEventListener('click', () => dialog.close());
    }
    const editor = document.querySelector('textarea[data-markdown-editor]');
    if (editor && DownArea) {
        startEditor(DownArea, editor, picker && editor === textarea ? () => picker.open() : null);
    }
    return picker;
}

/* node:coverage disable */
if (typeof window !== 'undefined') {
    setupMediaPicker(window.document, window.fetch.bind(window), window.FormData, window.DownArea);
}
/* node:coverage enable */
