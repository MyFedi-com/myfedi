// Tests of app/static/js/media_picker.js. Run: npm run test:js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DELETE, LIST, MediaPicker, UPLOAD, insertAt, markdownFor, setupMediaPicker, startEditor } from '../../app/static/js/media_picker.js';

/** The few parts of an element the picker uses. */
class Element {
    constructor(tag) {
        this.tag = tag;
        this.children = [];
        this.listeners = {};
        this.dataset = {};
        this.hidden = false;
        this.textContent = '';
    }

    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    addEventListener(type, fn) { this.listeners[type] = fn; }
    click() { return this.listeners.click({ preventDefault() {}, stopPropagation() {} }); }
}

const TEXT = {
    loading: 'Loading', errorLoading: 'Could not load', noImages: 'None yet', delete: 'Delete',
    confirmDelete: 'Delete for good?', deleteError: 'Could not delete', selectFile: 'Pick a file',
    selectImage: 'Pick an image', uploading: 'Uploading', uploadError: 'Upload failed', uploadSuccess: 'Uploaded',
};

/** A textarea with its cursor at `at`. */
function textarea(value = '', at = value.length) {
    return {
        value, selectionStart: at, focused: 0, range: null,
        focus() { this.focused += 1; },
        setSelectionRange(start, end) { this.range = [start, end]; },
    };
}

/** The picker's dialog, found by the selectors the script uses. */
function dialog() {
    const parts = {
        '.m-media-list': new Element('ul'),
        '[aria-live]': new Element('p'),
        'input[type="text"]': { value: '' },
        'input[type="file"]': { value: 'x', files: [] },
        '[data-upload]': new Element('button'),
        '[data-close]': new Element('button'),
    };
    return {
        parts, dataset: { ...TEXT }, open: false,
        querySelector: selector => parts[selector],
        showModal() { this.open = true; },
        close() { this.open = false; },
    };
}

const documentFor = () => ({ createElement: tag => new Element(tag) });

function answer(body, ok = true) {
    return { ok, status: ok ? 200 : 500, json: async () => body };
}

/** A fetch that gives `answers` in turn (an Error is thrown) and records its calls. */
function recorder(...answers) {
    const calls = [];
    const fetch = async (url, options) => {
        calls.push([url, options]);
        const next = answers.shift();
        if (next instanceof Error) {
            throw next;
        }
        return next;
    };
    return { fetch, calls };
}

function picker(fetch, area = textarea()) {
    const box = dialog();
    return { picker: new MediaPicker(documentFor(), fetch, box, area), box, area };
}

test('markdown goes on a line of its own unless the box is empty, and brackets leave the description', () => {
    assert.equal(markdownFor('', '', 'a [b]', 'u'), '![a b](u)');
    assert.equal(markdownFor('text', '', 'a', 'u'), '\n![a](u)\n');
    assert.equal(markdownFor('', 'more', 'a', 'u'), '![a](u)\n');
});

test('inserting puts the markdown at the cursor and the cursor after it', () => {
    const area = textarea('ab', 1);
    const markdown = insertAt(area, 'pic', '/i.png');
    assert.equal(area.value, `a${markdown}b`);
    assert.deepEqual(area.range, [1 + markdown.length, 1 + markdown.length]);
    assert.equal(area.focused, 1);
});

test('opening lists the images as buttons, and picking one inserts it with the description given', async () => {
    const { fetch, calls } = recorder(answer({ media: [{ url: '/a.png', name: 'a.png' }] }));
    const { picker: p, box, area } = picker(fetch);
    assert.equal(await p.open(), 1);
    assert.equal(box.open, true);
    assert.equal(calls[0][0], LIST);
    const [row] = box.parts['.m-media-list'].children;
    const [pick, remove] = row.children;
    assert.equal(pick.type, 'button');
    assert.equal(pick.children[0].alt, '');
    assert.equal(pick.children[1].textContent, 'a.png');
    assert.equal(remove.textContent, 'Delete');
    assert.equal(box.parts['[aria-live]'].textContent, '');
    box.parts['input[type="text"]'].value = '  a bench  ';
    pick.click();
    assert.equal(area.value, '![a bench](/a.png)');
    assert.equal(box.open, false);
    assert.equal(box.parts['input[type="text"]'].value, '');
});

test('without a description the file name is the alt text', () => {
    const { picker: p, area } = picker(recorder().fetch);
    p.pick({ url: '/b.png', name: 'b.png' });
    assert.equal(area.value, '![b.png](/b.png)');
});

test('no images, an error answer, a failed fetch, and an answer without a list', async () => {
    let { picker: p, box } = picker(recorder(answer({ media: [] })).fetch);
    assert.equal(await p.load(), 0);
    assert.equal(box.parts['[aria-live]'].textContent, 'None yet');
    ({ picker: p, box } = picker(recorder(answer({}, false)).fetch));
    assert.equal(await p.load(), 0);
    assert.equal(box.parts['[aria-live]'].textContent, 'Could not load');
    ({ picker: p, box } = picker(recorder(new Error('offline')).fetch));
    assert.equal(await p.load(), 0);
    ({ picker: p, box } = picker(recorder(answer({})).fetch));
    assert.equal(await p.load(), 0);
    assert.equal(box.parts['[aria-live]'].textContent, 'None yet');
});

test('delete asks once more, then deletes and lists again', async () => {
    const { fetch, calls } = recorder(answer({}), answer({ media: [] }));
    const { picker: p, box } = picker(fetch);
    const button = new Element('button');
    assert.equal(await p.remove({ url: '/a.png' }, button), false);
    assert.equal(button.textContent, 'Delete for good?');
    assert.equal(calls.length, 0);
    assert.equal(await p.remove({ url: '/a.png' }, button), true);
    assert.equal(calls[0][0], DELETE);
    assert.deepEqual(JSON.parse(calls[0][1].body), { file: '/a.png' });
    assert.equal(calls[1][0], LIST);
    assert.equal(box.parts['[aria-live]'].textContent, 'None yet');
});

test('a delete the server refuses, or that cannot reach it, says so', async () => {
    for (const failure of [answer({}, false), new Error('offline')]) {
        const { picker: p, box } = picker(recorder(failure).fetch);
        const button = new Element('button');
        button.dataset.armed = '';
        assert.equal(await p.remove({ url: '/a.png' }, button), false);
        assert.equal(box.parts['[aria-live]'].textContent, 'Could not delete');
    }
});

test('the row\'s delete button is wired to delete', async () => {
    const { picker: p } = picker(recorder().fetch);
    const [, remove] = p.item({ url: '/a.png', name: 'a' }).children;
    await remove.click();
    assert.equal(remove.textContent, 'Delete for good?');
});

/** Stands in for FormData. */
class Form {
    constructor() { this.fields = []; }
    append(name, value) { this.fields.push([name, value]); }
}

test('upload checks there is an image, sends it, and lists again', async () => {
    const { fetch, calls } = recorder(answer({}), answer({ media: [] }));
    const { picker: p, box } = picker(fetch);
    const status = box.parts['[aria-live]'];
    assert.equal(await p.upload(Form), false);
    assert.equal(status.textContent, 'Pick a file');
    box.parts['input[type="file"]'].files = [{ type: 'text/plain' }];
    assert.equal(await p.upload(Form), false);
    assert.equal(status.textContent, 'Pick an image');
    const file = { type: 'image/png' };
    box.parts['input[type="file"]'].files = [file];
    assert.equal(await p.upload(Form), true);
    assert.equal(calls[0][0], UPLOAD);
    assert.deepEqual(calls[0][1].body.fields, [['file', file]]);
    assert.equal(box.parts['input[type="file"]'].value, '');
    assert.equal(status.textContent, 'Uploaded');
});

test('an upload the server refuses, or that cannot reach it, says so', async () => {
    for (const failure of [answer({}, false), new Error('offline')]) {
        const { picker: p, box } = picker(recorder(failure).fetch);
        box.parts['input[type="file"]'].files = [{ type: 'image/png' }];
        assert.equal(await p.upload(Form), false);
        assert.equal(box.parts['[aria-live]'].textContent, 'Upload failed');
    }
});

test('say clears with nothing to say', () => {
    const { picker: p, box } = picker(recorder().fetch);
    p.say(undefined);
    assert.equal(box.parts['[aria-live]'].textContent, '');
});

/** The DownArea editor and its textarea, without its wrapper or its image tool if asked. */
function editorParts({ wrapper = true, tool = true } = {}) {
    const made = [];
    function DownArea(args) { made.push(args); }
    DownArea.RESIZE_VERTICAL = 1;
    const toolButton = tool ? {
        replaced: null,
        cloneNode(deep) { assert.equal(deep, true); return new Element('button'); },
        replaceWith(fresh) { this.replaced = fresh; },
    } : null;
    const box = wrapper ? { querySelector: selector => { assert.equal(selector, '.downarea-toolbar-tool[data-action="image"]'); return toolButton; } } : null;
    const area = { value: 'hello', closest: selector => { assert.equal(selector, '.downarea'); return box; } };
    return { DownArea, made, area, toolButton };
}

test('the editor starts on the textarea and its image tool opens the picker', () => {
    const { DownArea, made, area, toolButton } = editorParts();
    let opened = 0;
    assert.equal(startEditor(DownArea, area, () => { opened += 1; }), true);
    assert.deepEqual(made[0], { elem: area, resize: 1, hide: ['heading', 'bold-italic'], value: 'hello' });
    toolButton.replaced.click();
    assert.equal(opened, 1);
});

test('the editor without a picker, a toolbar or an image tool keeps its own', () => {
    let parts = editorParts();
    assert.equal(startEditor(parts.DownArea, parts.area, null), false);
    parts = editorParts({ wrapper: false });
    assert.equal(startEditor(parts.DownArea, parts.area, () => {}), false);
    parts = editorParts({ tool: false });
    assert.equal(startEditor(parts.DownArea, parts.area, () => {}), false);
});

/**
 * A page with the picker's button, textarea and dialog, each of which can be left out; `modal` is showModal support.
 */
function page({ button = true, area = true, box = true, modal = true, editor = false } = {}) {
    const trigger = new Element('button');
    trigger.hidden = true;
    trigger.dataset.mediaPicker = 'body';
    const theBox = dialog();
    if (!modal) {
        delete theBox.showModal;
    }
    const parts = editorParts();
    const theArea = editor ? parts.area : textarea();
    const document = {
        createElement: tag => new Element(tag),
        querySelector: selector => {
            if (selector === '[data-media-picker]') { return button ? trigger : null; }
            assert.equal(selector, 'textarea[data-markdown-editor]');
            return editor ? theArea : null;
        },
        getElementById: id => ({ body: area ? theArea : null, 'm-media-dialog': box ? theBox : null })[id],
    };
    return { document, trigger, theBox, theArea, toolButton: parts.toolButton };
}

test('setup shows the button and wires open, upload and close', async () => {
    const { fetch, calls } = recorder(answer({ media: [] }), answer({ media: [] }));
    const { document, trigger, theBox } = page();
    const p = setupMediaPicker(document, fetch, Form, null);
    assert.ok(p instanceof MediaPicker);
    assert.equal(trigger.hidden, false);
    await trigger.click();
    assert.equal(theBox.open, true);
    await theBox.parts['[data-upload]'].click();
    assert.equal(theBox.parts['[aria-live]'].textContent, 'Pick a file');
    theBox.parts['[data-close]'].click();
    assert.equal(theBox.open, false);
    assert.equal(calls.length, 1);
});

test('setup leaves a page without the parts, or a browser without dialogs, alone', () => {
    for (const missing of [{ button: false }, { area: false }, { box: false }, { modal: false }]) {
        const { document, trigger } = page(missing);
        assert.equal(setupMediaPicker(document, recorder().fetch, Form, null), null);
        assert.equal(trigger.hidden, true);
    }
});

test('setup starts the editor, with the picker on its image tool when they share the textarea', () => {
    const { document, theArea, theBox, toolButton } = page({ editor: true });
    const made = [];
    function DownArea(args) { made.push(args); }
    DownArea.RESIZE_VERTICAL = 1;
    setupMediaPicker(document, recorder(answer({ media: [] })).fetch, Form, DownArea);
    assert.equal(made[0].elem, theArea);
    toolButton.replaced.click();
    assert.equal(theBox.open, true);
    const noPicker = page({ editor: true, button: false });
    setupMediaPicker(noPicker.document, recorder().fetch, Form, DownArea);
    assert.equal(made.length, 2);
    const noDownArea = page({ editor: true });
    assert.ok(setupMediaPicker(noDownArea.document, recorder().fetch, Form, undefined));
});
