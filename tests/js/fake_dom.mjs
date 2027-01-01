// A small DOM for the client tests: elements in a tree, events and attributes, and a few selectors (tag, .class,
// [attr], [attr^="v"], [attr="v"], descendants and comma lists). An unsupported selector throws. Not a browser.

/** One compound selector (no spaces or commas), parsed. */
function parseCompound(text) {
    const m = { tag: null, classes: [], attrs: [] };
    const re = /([a-zA-Z][\w-]*)|\.([\w-]+)|\[([\w-]+)(?:(\^?=)"([^"]*)")?\]/g;
    let match;
    let rest = text;
    while ((match = re.exec(text)) !== null) {
        if (match[1]) m.tag = match[1].toUpperCase();
        else if (match[2]) m.classes.push(match[2]);
        else m.attrs.push({ name: match[3], op: match[4] || null, value: match[5] });
        rest = rest.replace(match[0], '');
    }
    if (rest.trim()) throw new Error(`fake_dom: unsupported selector ${text}`);
    return m;
}

function matchesCompound(el, c) {
    if (c.tag && el.tagName !== c.tag) return false;
    if (!c.classes.every(name => el.classList.contains(name))) return false;
    return c.attrs.every(({ name, op, value }) => {
        const actual = el.getAttribute(name);
        if (actual === null) return false;
        if (op === '=') return actual === value;
        if (op === '^=') return actual.startsWith(value);
        return true;
    });
}

/** Whether `el` matches a selector with descendant parts, given parsed. */
function matchesComplex(el, parts) {
    if (!matchesCompound(el, parts[parts.length - 1])) return false;
    let index = parts.length - 2;
    for (let node = el.parentElement; node && index >= 0; node = node.parentElement) {
        if (matchesCompound(node, parts[index])) index -= 1;
    }
    return index < 0;
}

/** Element.matches for the supported selectors. */
export function matches(el, selector) {
    return selector.split(',').some(one => matchesComplex(el, one.trim().split(/\s+/).map(parseCompound)));
}

class ClassList {
    constructor(el) { this.el = el; }
    get list() { return (this.el.attributes.class || '').split(/\s+/).filter(Boolean); }
    contains(name) { return this.list.includes(name); }
    add(...names) { this.el.attributes.class = [...new Set([...this.list, ...names])].join(' '); }
    remove(...names) { this.el.attributes.class = this.list.filter(n => !names.includes(n)).join(' '); }
}

class Listeners {
    constructor() { this.map = {}; }
    add(type, fn, options) { (this.map[type] ||= []).push({ fn, capture: options === true || !!(options && options.capture) }); }
    fire(type, event) { for (const { fn } of this.map[type] || []) fn(event); }
}

/** An element. dispatch() fires an event through the tree; a test may set `rect` as its bounding box. */
export class Element {
    constructor(document, tag) {
        this.ownerDocument = document;
        this.tagName = tag.toUpperCase();
        this.attributes = {};
        this.children = [];
        this.parentElement = null;
        this.classList = new ClassList(this);
        this.listeners = new Listeners();
        this.style = {};
        this.dataset = {};
        this.textContent = '';
        this.focused = 0;
    }
    get parentNode() { return this.parentElement; }
    get childNodes() { return this.children; }
    get id() { return this.attributes.id || ''; }
    set id(value) { this.attributes.id = value; }
    get className() { return this.attributes.class || ''; }
    set className(value) { this.attributes.class = value; }
    get hidden() { return 'hidden' in this.attributes; }
    set hidden(value) { if (value) this.attributes.hidden = ''; else delete this.attributes.hidden; }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; }
    hasAttribute(name) { return name in this.attributes; }
    removeAttribute(name) { delete this.attributes[name]; }
    appendChild(child) {
        if (child.parentElement) child.remove();
        child.parentElement = this;
        this.children.push(child);
        return child;
    }
    append(...nodes) { nodes.forEach(node => this.appendChild(node)); }
    insertBefore(child, ref) {
        if (child.parentElement) child.remove();
        const index = this.children.indexOf(ref);
        child.parentElement = this;
        this.children.splice(index < 0 ? this.children.length : index, 0, child);
        return child;
    }
    prepend(child) { this.insertBefore(child, this.children[0]); }
    remove() {
        if (this.parentElement) {
            this.parentElement.children = this.parentElement.children.filter(c => c !== this);
            this.parentElement = null;
        }
    }
    replaceChildren(...nodes) {
        [...this.children].forEach(child => child.remove());
        nodes.forEach(node => this.appendChild(node));
    }
    contains(other) {
        for (let node = other; node; node = node.parentElement) if (node === this) return true;
        return false;
    }
    /** Every element below this one, in document order. */
    *descendants() {
        for (const child of this.children) {
            yield child;
            yield* child.descendants();
        }
    }
    matches(selector) { return matches(this, selector); }
    querySelectorAll(selector) { return [...this.descendants()].filter(el => matches(el, selector)); }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    closest(selector) {
        for (let node = this; node; node = node.parentElement) if (node.tagName !== '#DOCUMENT' && matches(node, selector)) return node;
        return null;
    }
    cloneNode(deep) {
        const copy = new Element(this.ownerDocument, this.tagName);
        copy.attributes = { ...this.attributes };
        copy.textContent = this.textContent;
        if (deep) this.children.forEach(child => copy.appendChild(child.cloneNode(true)));
        return copy;
    }
    addEventListener(type, fn, options) { this.listeners.add(type, fn, options); }
    dispatch(type, event = {}) {
        const full = { type, target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...event };
        // Capture listeners from the root down, then the others from the target up.
        const chain = [];
        for (let node = this; node; node = node.parentElement) chain.push(node);
        if (this.ownerDocument && !chain.includes(this.ownerDocument.root)) chain.push(this.ownerDocument.root);
        for (const node of [...chain].reverse()) {
            for (const { fn, capture } of node.listeners.map[type] || []) if (capture) fn(full);
        }
        for (const node of chain) {
            for (const { fn, capture } of node.listeners.map[type] || []) if (!capture) fn(full);
        }
        return full;
    }
    focus() { this.focused += 1; this.ownerDocument.activeElement = this; }
    getBoundingClientRect() { return this.rect || { top: 0, bottom: 0, left: 0, right: 0, height: 0, width: 0 }; }
}

/** A document with an html and a body element. Listeners added to it sit on `root`. */
export class Document {
    constructor() {
        this.root = new Element(this, '#document');
        this.documentElement = this.root.appendChild(new Element(this, 'html'));
        this.body = this.documentElement.appendChild(new Element(this, 'body'));
        this.activeElement = this.body;
        this.popover = true; // whether created elements have showPopover
        const fontListeners = new Listeners();
        this.fonts = {
            addEventListener: (type, fn) => fontListeners.add(type, fn),
            fire: type => fontListeners.fire(type, { type }),
        };
    }
    createElement(tag) {
        const el = new Element(this, tag);
        if (this.popover) {
            el.showPopover = () => { el.popoverOpen = true; };
            el.hidePopover = () => { el.popoverOpen = false; };
        }
        return el;
    }
    createTextNode(text) {
        const node = new Element(this, '#text');
        node.textContent = text;
        return node;
    }
    getElementById(id) { return [...this.root.descendants()].find(el => el.id === id) || null; }
    querySelectorAll(selector) { return this.root.querySelectorAll(selector); }
    querySelector(selector) { return this.root.querySelector(selector); }
    addEventListener(type, fn, options) { this.root.addEventListener(type, fn, options); }
}

// Build a tree from a nested description: ['tag', {attrs}, ...children], or a string for a <span> with that text.
export function h(document, spec) {
    if (typeof spec === 'string') {
        const span = document.createElement('span');
        span.textContent = spec;
        return span;
    }
    const [tag, attrs = {}, ...children] = spec;
    const el = document.createElement(tag);
    for (const [name, value] of Object.entries(attrs)) {
        if (name === 'dataset') Object.assign(el.dataset, value);
        else el.setAttribute(name, value);
    }
    children.forEach(child => el.appendChild(h(document, child)));
    return el;
}

/** A window with a fixed size: fire() sends it an event, and runFrames() runs the requested animation frames. */
export function fakeWindow({ width = 1000, height = 800 } = {}) {
    const listeners = new Listeners();
    const frames = [];
    return {
        innerWidth: width, innerHeight: height, scrollY: 0, frames,
        addEventListener: (type, fn) => listeners.add(type, fn),
        fire: (type, event = {}) => listeners.fire(type, { type, ...event }),
        requestAnimationFrame: fn => frames.push(fn),
        runFrames() { frames.splice(0).forEach(fn => fn()); },
        scrollTo(options) { this.scrolledTo = options; this.scrollY = typeof options === 'object' ? options.top : options; },
    };
}
