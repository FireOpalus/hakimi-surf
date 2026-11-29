/**
 * Shared Fake DOM harness for Admin UI JS runtime tests.
 *
 * Compatible with both Node.js (Linux CI) and macOS JavaScriptCore (`jsc`)
 * without requiring CommonJS/ESM loaders. Callers inject `const ALL_IDS = [...]`
 * before evaluating this file (see `tests/js_runtime.py:load_admin_dom_harness`).
 */

class DOMException extends Error {
  constructor(msg, name = 'Error') {
    super(msg);
    this.name = name;
  }
}

function _dataAttrToDatasetKey(attr) {
  return attr.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

function _matchesSimpleSelector(node, rawSelector) {
  let sel = rawSelector.trim();
  if (!sel) return false;
  if (sel.includes(':not([id])')) {
    if (node.id) return false;
    sel = sel.replace(/:not\(\[id\]\)/g, '');
  }
  const attrMatches = [];
  sel = sel.replace(/\[([^\]]+)\]/g, (_, inner) => {
    attrMatches.push(inner.trim());
    return '';
  });
  for (const attrExpr of attrMatches) {
    const eqIdx = attrExpr.indexOf('=');
    const attrName = eqIdx >= 0 ? attrExpr.slice(0, eqIdx).trim() : attrExpr;
    const expectedVal =
      eqIdx >= 0 ? attrExpr.slice(eqIdx + 1).trim().replace(/^['"]|['"]$/g, '') : null;
    const hasAttr = attrName in node.attrs;
    const dsKey = attrName.startsWith('data-') ? _dataAttrToDatasetKey(attrName) : null;
    const hasDataset = dsKey !== null && dsKey in node.dataset && node.dataset[dsKey] !== undefined;
    if (!hasAttr && !hasDataset) return false;
    if (expectedVal !== null) {
      const actual = hasAttr ? String(node.attrs[attrName]) : String(node.dataset[dsKey]);
      if (actual !== expectedVal) return false;
    }
  }
  const classes = sel.split('.');
  const tag = classes.shift();
  if (tag && tag !== '*' && node.tagName.toLowerCase() !== tag.toLowerCase()) {
    return false;
  }
  for (const cls of classes) {
    if (!cls) continue;
    if (!node._classes.has(cls)) return false;
  }
  return true;
}

const domHarness = {
  _bubbling: false,
  _closestFallback: null,
  scheduledTimers: [],
  _nextTimerId: 1,
  setBubbling(enabled) {
    this._bubbling = Boolean(enabled);
  },
  setClosestFallback(fn) {
    this._closestFallback = typeof fn === 'function' ? fn : null;
  },
  recordTimeouts() {
    this.scheduledTimers.length = 0;
    this._nextTimerId = 1;
    globalThis.setTimeout = (fn, ms) => {
      const id = this._nextTimerId++;
      this.scheduledTimers.push({ id, fn, ms, cleared: false });
      return id;
    };
    globalThis.clearTimeout = (id) => {
      const item = this.scheduledTimers.find((t) => t.id === id);
      if (item) item.cleared = true;
    };
    return this.scheduledTimers;
  },
  setIntervalHandlers(setFn, clearFn) {
    if (typeof setFn === 'function') globalThis.setInterval = setFn;
    if (typeof clearFn === 'function') globalThis.clearInterval = clearFn;
  },
};

class MockNode {
  constructor(tag, ns) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.namespaceURI = ns || null;
    this.children = [];
    this.childNodes = this.children;
    this.parentElement = null;
    this.parentNode = null;
    this.attrs = {};
    this.dataset = {};
    this.listeners = {};
    this._text = '';
    this.data = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.inert = false;
    this.open = false;
    this.value = '';
    this._className = '';
    this.tabIndex = 0;
    this.options = [];
    this.selectedOptions = [];
    this.selectedIndex = 0;
    this.valueAsNumber = 0;
    this.files = [];
    this.content = { firstElementChild: null };
    this._classes = new Set();
    this.classList = {
      add: (...cs) => {
        for (const c of cs) {
          if (c) this._classes.add(c);
        }
        this._className = [...this._classes].join(' ');
      },
      remove: (...cs) => {
        for (const c of cs) this._classes.delete(c);
        this._className = [...this._classes].join(' ');
      },
      toggle: (c, f) => {
        const on = f === undefined ? !this._classes.has(c) : Boolean(f);
        if (on) this._classes.add(c);
        else this._classes.delete(c);
        this._className = [...this._classes].join(' ');
        return on;
      },
      contains: (c) => this._classes.has(c),
    };
  }
  get className() {
    return this._className;
  }
  set className(v) {
    this._className = String(v ?? '');
    this._classes = new Set(this._className.split(/\s+/).filter(Boolean));
  }
  get firstChild() {
    return this.children[0] || null;
  }
  get firstElementChild() {
    return this.children.find((c) => c.nodeType === 1) || null;
  }
  get lastElementChild() {
    for (let i = this.children.length - 1; i >= 0; i--) {
      if (this.children[i].nodeType === 1) return this.children[i];
    }
    return null;
  }
  get textContent() {
    if (this.nodeType === 3) return this.data;
    return this.children.length
      ? this._text + this.children.map((c) => c.textContent).join('')
      : this._text;
  }
  set textContent(v) {
    const s = String(v ?? '');
    if (this.nodeType === 3) {
      this.data = s;
      this._text = s;
      return;
    }
    this._text = s;
    this.children.length = 0;
  }
  setAttribute(k, v) {
    if (k === 'class') this.className = String(v);
    this.attrs[k] = String(v);
  }
  getAttribute(k) {
    return this.attrs[k] ?? null;
  }
  hasAttribute(k) {
    return k in this.attrs;
  }
  removeAttribute(k) {
    delete this.attrs[k];
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n instanceof MockNode) {
        n.parentElement = this;
        n.parentNode = this;
        this.children.push(n);
        if (n.tagName === 'OPTION') this.options.push(n);
      } else {
        const t = new MockNode('#text');
        t.data = String(n);
        t._text = String(n);
        t.parentElement = this;
        t.parentNode = this;
        this.children.push(t);
      }
    }
  }
  prepend(...nodes) {
    const prev = [...this.children];
    this.children.length = 0;
    this.append(...nodes);
    for (const n of prev) this.children.push(n);
  }
  after(...nodes) {
    if (!this.parentNode) return;
    const arr = this.parentNode.children;
    const idx = arr.indexOf(this);
    if (idx < 0) return;
    const wrapped = nodes.map((n) => {
      if (n instanceof MockNode) {
        n.parentElement = this.parentNode;
        n.parentNode = this.parentNode;
        if (n.id) byId.set(n.id, n);
        return n;
      }
      const t = new MockNode('#text');
      t.data = String(n);
      t._text = String(n);
      t.parentElement = this.parentNode;
      t.parentNode = this.parentNode;
      return t;
    });
    arr.splice(idx + 1, 0, ...wrapped);
  }
  replaceWith(next) {
    if (!this.parentNode) return;
    const arr = this.parentNode.children;
    const idx = arr.indexOf(this);
    if (idx < 0) return;
    next.parentElement = this.parentNode;
    next.parentNode = this.parentNode;
    arr.splice(idx, 1, next);
    this.parentNode = null;
    this.parentElement = null;
  }
  replaceChildren(...nodes) {
    this.children.length = 0;
    this.options = [];
    this._text = '';
    this.append(...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
    this.parentElement = null;
  }
  cloneNode(deep = false) {
    const c = new MockNode(this.tagName, this.namespaceURI);
    c.className = this.className;
    c.attrs = { ...this.attrs };
    c.dataset = { ...this.dataset };
    c._text = this._text;
    c.data = this.data;
    if (deep) {
      for (const ch of this.children) c.append(ch.cloneNode(true));
    }
    return c;
  }
  compareDocumentPosition(other) {
    if (!this.parentNode || this.parentNode !== other.parentNode) return 0;
    const a = this.parentNode.children.indexOf(this);
    const b = this.parentNode.children.indexOf(other);
    return a < b ? 4 : 2;
  }
  reset() {}
  add(opt) {
    this.append(opt);
  }
  matches(sel) {
    for (const part of sel.split(',')) {
      const cleaned = part.trim().replace(/^:scope\s*>\s*/, '');
      if (_matchesSimpleSelector(this, cleaned)) return true;
    }
    return false;
  }
  addEventListener(evt, fn) {
    (this.listeners[evt] ||= []).push(fn);
  }
  dispatch(evt, extra = {}) {
    let stopped = false;
    const event = {
      target: this,
      currentTarget: this,
      preventDefault() {},
      stopPropagation() {
        stopped = true;
      },
      ...extra,
    };
    for (const fn of this.listeners[evt] || []) fn(event);
    if (domHarness._bubbling && !stopped && this.parentElement) {
      this.parentElement.dispatchBubble(evt, event);
    }
  }
  dispatchBubble(evt, event) {
    let stopped = false;
    const origStop = event.stopPropagation;
    event.currentTarget = this;
    event.stopPropagation = () => {
      stopped = true;
      origStop();
    };
    for (const fn of this.listeners[evt] || []) fn(event);
    if (!stopped && this.parentElement) {
      this.parentElement.dispatchBubble(evt, event);
    }
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
  querySelectorAll(sel) {
    const branches = sel
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    const directOnly = branches.length > 0 && branches.every((b) => b.startsWith(':scope >'));
    const parsed = branches.map((b) => {
      const scoped = b.startsWith(':scope >');
      const clean = b.replace(/^:scope\s*>\s*/, '').trim();
      const tokens = clean.split(/\s+/).filter(Boolean);
      return { scoped, tokens };
    });
    const matchesBranch = (el, branch, isDirectChild) => {
      if (branch.scoped && !isDirectChild) return false;
      const { tokens } = branch;
      if (!tokens.length || !_matchesSimpleSelector(el, tokens[tokens.length - 1])) return false;
      let cur = el.parentElement;
      for (let i = tokens.length - 2; i >= 0; i--) {
        let found = false;
        while (cur) {
          if (cur.nodeType === 1 && _matchesSimpleSelector(cur, tokens[i])) {
            found = true;
            cur = cur.parentElement;
            break;
          }
          cur = cur.parentElement;
        }
        if (!found) return false;
      }
      return true;
    };
    const out = [];
    const traverse = (node, depth) => {
      for (const c of node.children) {
        if (c.nodeType !== 1) continue;
        for (const branch of parsed) {
          if (matchesBranch(c, branch, depth === 0)) {
            out.push(c);
            break;
          }
        }
        if (!directOnly) traverse(c, depth + 1);
      }
    };
    traverse(this, 0);
    return out;
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur.nodeType === 1 && cur.matches(sel)) return cur;
      cur = cur.parentElement;
    }
    if (typeof domHarness._closestFallback === 'function') {
      return domHarness._closestFallback(this, sel);
    }
    return null;
  }
  showModal() {
    this.open = true;
  }
  close() {
    this.open = false;
  }
  focus() {
    this._focused = true;
  }
  select() {}
  scrollIntoView() {
    this._scrolled = true;
  }
}

MockNode.DOCUMENT_POSITION_FOLLOWING = 4;
const Node = MockNode;

class Option extends MockNode {
  constructor(label, value) {
    super('option');
    this._text = String(label ?? '');
    this.value = value !== undefined ? String(value) : this._text;
  }
}

class AbortController {
  constructor() {
    this.signal = { aborted: false };
  }
  abort() {
    this.signal.aborted = true;
  }
}

const byId = new Map();
if (typeof ALL_IDS !== 'undefined' && Array.isArray(ALL_IDS)) {
  for (const id of ALL_IDS) {
    const n = new MockNode('div');
    n.id = id;
    byId.set(id, n);
  }
}

function walk(node, acc = []) {
  acc.push(node);
  for (const c of node.children || []) walk(c, acc);
  return acc;
}

function assert(cond, msg) {
  if (!cond) throw new Error('ASSERT FAILED: ' + msg);
}

async function flush(ticks = 12) {
  for (let i = 0; i < ticks; i++) await Promise.resolve();
}

function emitOk(marker) {
  if (typeof print === 'function') print(marker);
  else console.log(marker);
}

if (!globalThis.__HAKIMI_DOM_NO_GLOBALS__) {
  globalThis.document = {
    body: new MockNode('body'),
    documentElement: new MockNode('html'),
    hidden: false,
    activeElement: null,
    title: '',
    getElementById(id) {
      if (byId.has(id)) return byId.get(id);
      const app = byId.get('app');
      if (app) {
        for (const n of walk(app)) {
          if (n.id === id) return n;
        }
      }
      return null;
    },
    createElement(tag) {
      return new MockNode(tag);
    },
    createElementNS(ns, tag) {
      return new MockNode(tag, ns);
    },
    createTextNode(t) {
      const n = new MockNode('#text');
      n.data = String(t);
      n._text = String(t);
      return n;
    },
    addEventListener() {},
    querySelectorAll() {
      return [];
    },
  };
  globalThis.window = {
    addEventListener() {},
    scrollTo() {},
    matchMedia: () => ({ matches: false }),
  };
  globalThis.location = { hash: '', pathname: '/admin' };
  globalThis.history = { replaceState() {}, pushState() {} };
  globalThis.setTimeout = () => 0;
  globalThis.clearTimeout = () => {};
  globalThis.setInterval = () => 1;
  globalThis.clearInterval = () => {};
}
