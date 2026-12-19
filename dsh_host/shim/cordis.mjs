// Minimal Cordis-compatible Context / Service / Schema used by DSH plugins.
// This is intentionally a small compatibility host, not a full Cordis runtime.

function logError(ctx, where, err) {
  try {
    const root = ctx && ctx.rootState;
    if (root && typeof root.logError === 'function') {
      root.logError(where, err);
    }
  } catch (_) {
    /* ignore logging failure */
  }
}

function normalizeInject(spec) {
  if (!spec) return [];
  if (Array.isArray(spec)) return spec.map(String);
  if (typeof spec === 'object') {
    if (Array.isArray(spec.required) || Array.isArray(spec.optional)) {
      return Array.isArray(spec.required) ? spec.required.map(String) : [];
    }
    return Object.keys(spec).filter((k) => spec[k]);
  }
  return [];
}

export class Context {
  constructor(parent = null) {
    this.parent = parent || null;
    this.rootState = parent
      ? parent.rootState
      : { services: new Map(), provided: new Set(), listeners: new Map(), logError: null, loadPlugin: null };
    this._overrides = new Map();
    this._disposers = [];
    this._children = [];
    this.config = {};
    this._pluginId = parent ? parent._pluginId || '' : '';

    return new Proxy(this, {
      get(target, prop) {
        if (typeof prop === 'string') {
          if (target._overrides.has(prop)) return target._overrides.get(prop);
          if (target.rootState.provided.has(prop) || target.rootState.services.has(prop)) {
            return target.rootState.services.get(prop);
          }
        }
        const value = Reflect.get(target, prop, target);
        return typeof value === 'function' ? value.bind(target) : value;
      },
      set(target, prop, value) {
        target[prop] = value;
        return true;
      },
      has(target, prop) {
        if (typeof prop === 'string') {
          if (target._overrides.has(prop)) return true;
          if (target.rootState.provided.has(prop) || target.rootState.services.has(prop)) return true;
        }
        return Reflect.has(target, prop);
      },
    });
  }

  _addDisposer(fn) {
    if (typeof fn === 'function') this._disposers.push(fn);
    return fn;
  }

  _hasService(name) {
    const n = String(name);
    if (this._overrides.has(n)) return true;
    return this.rootState.provided.has(n) || this.rootState.services.has(n);
  }

  provide(name, value) {
    const n = String(name);
    this.rootState.provided.add(n);
    if (arguments.length >= 2 && value !== undefined) {
      this.rootState.services.set(n, value);
    }
    return this;
  }

  set(name, value) {
    const n = String(name);
    this.rootState.provided.add(n);
    this.rootState.services.set(n, value);
    return this;
  }

  get(name) {
    const n = String(name);
    if (this._overrides.has(n)) return this._overrides.get(n);
    return this.rootState.services.get(n);
  }

  inject(deps, callback) {
    const names = normalizeInject(deps);
    for (const n of names) {
      if (!this._hasService(n)) throw new Error(`missing required service: ${n}`);
    }
    if (typeof callback === 'function') {
      const r = callback(this);
      if (r && typeof r.then === 'function') return r;
    }
    return this;
  }

  on(event, listener) {
    const key = String(event);
    if (typeof listener !== 'function') throw new TypeError('ctx.on expects a function');
    let list = this.rootState.listeners.get(key);
    if (!list) {
      list = [];
      this.rootState.listeners.set(key, list);
    }
    const entry = { fn: listener, ctx: this };
    list.push(entry);
    const dispose = () => {
      const cur = this.rootState.listeners.get(key);
      if (!cur) return;
      const i = cur.indexOf(entry);
      if (i >= 0) cur.splice(i, 1);
    };
    this._addDisposer(dispose);
    return dispose;
  }

  once(event, listener) {
    let dispose = null;
    const wrapped = (...args) => {
      if (dispose) dispose();
      return listener.apply(this, args);
    };
    dispose = this.on(event, wrapped);
    return dispose;
  }

  emit(event, ...args) {
    const list = this.rootState.listeners.get(String(event));
    if (!list || !list.length) return [];
    const out = [];
    for (const entry of [...list]) {
      try {
        out.push(entry.fn.apply(entry.ctx, args));
      } catch (e) {
        logError(this, `event ${event}`, e);
      }
    }
    return out;
  }

  bail(event, ...args) {
    const list = this.rootState.listeners.get(String(event));
    if (!list || !list.length) return undefined;
    for (const entry of [...list]) {
      try {
        const r = entry.fn.apply(entry.ctx, args);
        if (r !== undefined) return r;
      } catch (e) {
        logError(this, `event ${event}`, e);
      }
    }
    return undefined;
  }

  async serial(event, ...args) {
    const list = this.rootState.listeners.get(String(event));
    if (!list || !list.length) return [];
    const out = [];
    for (const entry of [...list]) {
      try {
        out.push(await entry.fn.apply(entry.ctx, args));
      } catch (e) {
        logError(this, `event ${event}`, e);
      }
    }
    return out;
  }

  async parallel(event, ...args) {
    const list = this.rootState.listeners.get(String(event));
    if (!list || !list.length) return [];
    return Promise.all(
      [...list].map(async (entry) => {
        try {
          return await entry.fn.apply(entry.ctx, args);
        } catch (e) {
          logError(this, `event ${event}`, e);
          return undefined;
        }
      }),
    );
  }

  async waterfall(event, ...args) {
    const list = this.rootState.listeners.get(String(event));
    if (!list || !list.length) return undefined;
    let value = args[0];
    for (const entry of [...list]) {
      try {
        const next = await entry.fn.apply(entry.ctx, [value, ...args.slice(1)]);
        if (next !== undefined) value = next;
      } catch (e) {
        logError(this, `event ${event}`, e);
      }
    }
    return value;
  }

  effect(callback) {
    if (typeof callback !== 'function') throw new TypeError('ctx.effect expects a function');
    const result = callback(this);
    const dispose =
      typeof result === 'function'
        ? () => {
            try {
              result();
            } catch (e) {
              logError(this, 'effect dispose', e);
            }
          }
        : typeof result === 'object' && result && typeof result.dispose === 'function'
          ? () => {
              try {
                result.dispose();
              } catch (e) {
                logError(this, 'effect dispose', e);
              }
            }
          : null;
    if (dispose) this._addDisposer(dispose);
    return dispose || (() => {});
  }

  plugin(plugin, config) {
    if (typeof this.rootState.loadPlugin !== 'function') {
      throw new Error('ctx.plugin is not available in this host');
    }
    return this.rootState.loadPlugin(plugin, config, this);
  }

  async dispose() {
    const children = this._children.splice(0);
    for (const child of children.reverse()) {
      try {
        await child.dispose();
      } catch (e) {
        logError(this, 'child dispose', e);
      }
    }
    const list = this._disposers.splice(0);
    for (const fn of list.reverse()) {
      try {
        await fn();
      } catch (e) {
        logError(this, 'dispose', e);
      }
    }
  }
}

export class Service {
  static inject = [];

  constructor(ctx, name) {
    if (ctx && typeof ctx.provide === 'function') {
      const n =
        typeof name === 'string' && name
          ? name
          : (this.constructor && this.constructor.name) || '';
      if (n) ctx.provide(n, this);
    }
  }
}

function fieldSchema() {
  const node = {
    _schema: true,
    default() {
      return node;
    },
    description() {
      return node;
    },
    required() {
      return node;
    },
    hidden() {
      return node;
    },
    min() {
      return node;
    },
    max() {
      return node;
    },
    role() {
      return node;
    },
    comment() {
      return node;
    },
    deprecate() {
      return node;
    },
    experimental() {
      return node;
    },
  };
  return node;
}

export const Schema = {
  any: fieldSchema,
  string: fieldSchema,
  number: fieldSchema,
  natural: fieldSchema,
  percent: fieldSchema,
  boolean: fieldSchema,
  array: fieldSchema,
  dict: fieldSchema,
  object(shape) {
    const node = fieldSchema();
    node.dict = shape || {};
    return node;
  },
  union() {
    return fieldSchema();
  },
  intersect() {
    return fieldSchema();
  },
  const() {
    return fieldSchema();
  },
  is() {
    return true;
  },
  validate() {
    return true;
  },
};

export default { Context, Service, Schema };
