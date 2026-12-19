// Local Harness DSH/Cordis compatibility host (experimental).
// Protocol: newline-delimited JSON on stdin/stdout.
// Requests: load / call / cancel / list_tools / shutdown. Plugin console output goes to stderr.

import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import readline from 'node:readline';
import { pathToFileURL } from 'node:url';
import { Context, Service } from './shim/cordis.mjs';

const MAX_RESULT_CHARS = 20000;
const DEFAULT_CALL_TIMEOUT_MS = 120000;
const MAX_CALL_TIMEOUT_MS = 600000;
const MAX_SCHEMA_DEPTH = 32;

function safeJson(value) {
  try {
    if (typeof value === 'string') return value;
    return JSON.stringify(value);
  } catch (_) {
    return String(value);
  }
}

function rawLog(level, prefix, args) {
  const text = args.map((a) => safeJson(a)).join(' ');
  process.stderr.write(`[${level}]${prefix ? ` [${prefix}]` : ''} ${text}\n`);
}

function logInfo(prefix, ...args) {
  rawLog('info', prefix, args);
}

function logError(prefix, err) {
  const msg = err && err.stack ? err.stack : String(err);
  rawLog('error', prefix, [msg]);
}

// Plugins call console.log() while loading; stdout is our protocol channel.
const _stdoutWrite = process.stdout.write.bind(process.stdout);
console.log = (...args) => logInfo('plugin', ...args);
console.info = (...args) => logInfo('plugin', ...args);
console.warn = (...args) => rawLog('warn', 'plugin', args);
console.error = (...args) => rawLog('error', 'plugin', args);
console.debug = (...args) => rawLog('debug', 'plugin', args);

function send(obj) {
  _stdoutWrite(JSON.stringify(obj) + '\n');
}

function makeLogger(prefix) {
  const fn = (...args) => logInfo(prefix, ...args);
  fn.info = (...args) => logInfo(prefix, ...args);
  fn.warn = (...args) => rawLog('warn', prefix, args);
  fn.error = (...args) => rawLog('error', prefix, args);
  fn.debug = (...args) => rawLog('debug', prefix, args);
  fn.child = (sub) => makeLogger(`${prefix}:${sub}`);
  return fn;
}

function cloneJSON(value) {
  try {
    return JSON.parse(JSON.stringify(value));
  } catch (_) {
    return {};
  }
}

function convertField(field) {
  if (!field || typeof field !== 'object') return { type: 'string' };
  const out = {};
  if (field.type) out.type = Array.isArray(field.type) ? field.type : String(field.type);
  if (field.description !== undefined) out.description = String(field.description);
  if (Array.isArray(field.enum)) out.enum = field.enum;
  if (field.default !== undefined) out.default = field.default;
  if (field.items) out.items = convertField(field.items);
  if (field.properties && typeof field.properties === 'object') {
    out.type = 'object';
    out.properties = {};
    const req = [];
    for (const [k, v] of Object.entries(field.properties)) {
      out.properties[k] = convertField(v);
      if (v && v.required === true) req.push(k);
    }
    if (req.length) out.required = req;
  }
  if (field.additionalProperties !== undefined) out.additionalProperties = field.additionalProperties;
  if (!out.type) out.type = 'string';
  return out;
}

function toJsonSchema(parameters) {
  if (!parameters || typeof parameters !== 'object' || Array.isArray(parameters)) {
    return { type: 'object', properties: {} };
  }
  if (parameters.type === 'object' && parameters.properties && typeof parameters.properties === 'object') {
    return cloneJSON(parameters);
  }
  const properties = {};
  const required = [];
  for (const [name, field] of Object.entries(parameters)) {
    if (name === 'type' && typeof field === 'string') continue;
    properties[name] = convertField(field);
    if (field && field.required === true) required.push(name);
  }
  const schema = { type: 'object', properties };
  if (required.length) schema.required = required;
  return schema;
}

function jsonTypeName(value) {
  if (value === null) return 'null';
  if (Array.isArray(value)) return 'array';
  if (typeof value === 'number' && Number.isInteger(value)) return 'integer';
  return typeof value;
}

function matchesType(value, type) {
  switch (type) {
    case 'string': return typeof value === 'string';
    case 'number': return typeof value === 'number' && Number.isFinite(value);
    case 'integer': return typeof value === 'number' && Number.isInteger(value);
    case 'boolean': return typeof value === 'boolean';
    case 'array': return Array.isArray(value);
    case 'object': return value !== null && typeof value === 'object' && !Array.isArray(value);
    case 'null': return value === null;
    default: return true; // unknown type keyword: stay lenient
  }
}

function deepEqual(a, b) {
  if (a === b) return true;
  if (typeof a !== typeof b || a === null || b === null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
      if (!deepEqual(a[i], b[i])) return false;
    }
    return true;
  }
  if (typeof a === 'object') {
    const ka = Object.keys(a);
    const kb = Object.keys(b);
    if (ka.length !== kb.length) return false;
    for (const k of ka) {
      if (!Object.prototype.hasOwnProperty.call(b, k) || !deepEqual(a[k], b[k])) return false;
    }
    return true;
  }
  return false;
}

function shortJson(value, max = 160) {
  let s;
  try {
    s = JSON.stringify(value);
  } catch (_) {
    s = String(value);
  }
  if (s === undefined) s = String(value);
  return s.length > max ? `${s.slice(0, max)}…` : s;
}

// Lightweight JSON Schema subset validator (no third-party deps).
// Supports type(s), properties, nested required, items, enum, const,
// additionalProperties (false or schema), min/max length, min/max number,
// min/max items. Unknown keywords are ignored to avoid rejecting valid plugins.
function validateValue(value, schema, pathStr, depth) {
  const where = pathStr || 'arguments';
  if (depth > MAX_SCHEMA_DEPTH) return `${where}: schema is too deeply nested`;
  if (schema === undefined || schema === null || schema === true) return '';
  if (schema === false) return `${where}: value is not allowed`;
  if (typeof schema !== 'object' || Array.isArray(schema)) return '';

  const types = [];
  if (typeof schema.type === 'string') types.push(schema.type);
  else if (Array.isArray(schema.type)) {
    for (const t of schema.type) if (typeof t === 'string') types.push(t);
  }
  if (types.length && !types.some((t) => matchesType(value, t))) {
    return `${where}: expected ${types.join(' or ')}, got ${jsonTypeName(value)}`;
  }
  if (Array.isArray(schema.enum) && schema.enum.length
      && !schema.enum.some((e) => deepEqual(e, value))) {
    return `${where}: must be one of ${shortJson(schema.enum)}`;
  }
  if (Object.prototype.hasOwnProperty.call(schema, 'const')
      && !deepEqual(schema.const, value)) {
    return `${where}: must equal ${shortJson(schema.const)}`;
  }
  if (typeof value === 'string') {
    if (typeof schema.minLength === 'number' && value.length < schema.minLength) {
      return `${where}: must be at least ${schema.minLength} character(s)`;
    }
    if (typeof schema.maxLength === 'number' && value.length > schema.maxLength) {
      return `${where}: must be at most ${schema.maxLength} character(s)`;
    }
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    if (typeof schema.minimum === 'number' && value < schema.minimum) {
      return `${where}: must be >= ${schema.minimum}`;
    }
    if (typeof schema.maximum === 'number' && value > schema.maximum) {
      return `${where}: must be <= ${schema.maximum}`;
    }
    if (typeof schema.exclusiveMinimum === 'number' && value <= schema.exclusiveMinimum) {
      return `${where}: must be > ${schema.exclusiveMinimum}`;
    }
    if (typeof schema.exclusiveMaximum === 'number' && value >= schema.exclusiveMaximum) {
      return `${where}: must be < ${schema.exclusiveMaximum}`;
    }
  }
  if (Array.isArray(value)) {
    if (typeof schema.minItems === 'number' && value.length < schema.minItems) {
      return `${where}: must contain at least ${schema.minItems} item(s)`;
    }
    if (typeof schema.maxItems === 'number' && value.length > schema.maxItems) {
      return `${where}: must contain at most ${schema.maxItems} item(s)`;
    }
    if (schema.items && typeof schema.items === 'object' && !Array.isArray(schema.items)) {
      for (let i = 0; i < value.length; i++) {
        const child = pathStr ? `${pathStr}[${i}]` : `[${i}]`;
        const err = validateValue(value[i], schema.items, child, depth + 1);
        if (err) return err;
      }
    }
  }
  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    const props = (schema.properties && typeof schema.properties === 'object'
      && !Array.isArray(schema.properties)) ? schema.properties : {};
    const req = Array.isArray(schema.required) ? schema.required : [];
    for (const r of req) {
      if (typeof r !== 'string') continue;
      if (!Object.prototype.hasOwnProperty.call(value, r)) {
        return `missing required argument: ${pathStr ? `${pathStr}.${r}` : r}`;
      }
    }
    for (const key of Object.keys(value)) {
      const child = pathStr ? `${pathStr}.${key}` : key;
      if (Object.prototype.hasOwnProperty.call(props, key)) {
        const err = validateValue(value[key], props[key], child, depth + 1);
        if (err) return err;
      } else if (schema.additionalProperties === false) {
        return `unexpected argument: ${child}`;
      } else if (schema.additionalProperties && typeof schema.additionalProperties === 'object'
                 && !Array.isArray(schema.additionalProperties)) {
        const err = validateValue(value[key], schema.additionalProperties, child, depth + 1);
        if (err) return err;
      }
    }
  }
  return '';
}

function validateArgs(schema, args) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    return 'arguments must be a JSON object';
  }
  return validateValue(args, schema, '', 0);
}

function blocksToText(value) {
  if (value === undefined || value === null) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (Array.isArray(value)) {
    return value.map(blocksToText).filter((s) => s !== '').join('\n');
  }
  if (typeof value === 'object') {
    if (value.type === 'text' && typeof value.text === 'string') return value.text;
    if (value.type === 'image') return '[image]';
    if (value.type === 'audio') return '[audio]';
    if (value.type === 'resource' || value.type === 'resource_link') {
      return value.text || value.uri || value.name || '[resource]';
    }
    return JSON.stringify(value, null, 2);
  }
  return String(value);
}

function clampText(text) {
  const s = String(text ?? '');
  if (s.length <= MAX_RESULT_CHARS) return s;
  return (
    s.slice(0, MAX_RESULT_CHARS) +
    `\n… [truncated: ${s.length - MAX_RESULT_CHARS} more chars]`
  );
}

function makeWorkspaceService(workspace) {
  let base = path.resolve(workspace);
  try {
    base = fs.realpathSync(base);
  } catch (_) {
    /* keep resolved path */
  }
  const inside = (p) => p === base || p.startsWith(base + path.sep);
  const resolveSafe = (rel) => {
    const p = path.resolve(base, String(rel ?? '.'));
    if (!inside(p)) throw new Error(`workspace path escapes workspace: ${rel}`);
    return p;
  };
  const realCheck = async (rel) => {
    const p = resolveSafe(rel);
    let real = null;
    try {
      real = await fsp.realpath(p);
    } catch (_) {
      real = null;
    }
    if (real) {
      if (!inside(real)) throw new Error(`workspace symlink escapes workspace: ${rel}`);
      return real;
    }
    // 目标不存在或 realpath 失败：逐级向上找到真实存在的祖先并校验其真实路径。
    // 任何悬空软链/无法解析的软链条目都会被拒绝；只返回已验证在 workspace 内的真实路径。
    let cur = p;
    while (cur !== base) {
      let st = null;
      try {
        st = await fsp.lstat(cur);
      } catch (_) {
        st = null;
      }
      if (st) {
        let realCur = null;
        try {
          realCur = await fsp.realpath(cur);
        } catch (_) {
          realCur = null;
        }
        if (!realCur || !inside(realCur)) {
          throw new Error(`workspace symlink escapes workspace: ${rel}`);
        }
        return path.join(realCur, path.relative(cur, p));
      }
      const parent = path.dirname(cur);
      if (parent === cur) break;
      cur = parent;
    }
    return path.join(base, path.relative(base, p));
  };
  // 同步版 realCheck：与异步方法保持同样的 realpath / 悬空软链 / 真实路径检查
  const realCheckSync = (rel) => {
    const p = resolveSafe(rel);
    let real = null;
    try {
      real = fs.realpathSync(p);
    } catch (_) {
      real = null;
    }
    if (real) {
      if (!inside(real)) throw new Error(`workspace symlink escapes workspace: ${rel}`);
      return real;
    }
    let cur = p;
    while (cur !== base) {
      let st = null;
      try {
        st = fs.lstatSync(cur);
      } catch (_) {
        st = null;
      }
      if (st) {
        let realCur = null;
        try {
          realCur = fs.realpathSync(cur);
        } catch (_) {
          realCur = null;
        }
        if (!realCur || !inside(realCur)) {
          throw new Error(`workspace symlink escapes workspace: ${rel}`);
        }
        return path.join(realCur, path.relative(cur, p));
      }
      const parent = path.dirname(cur);
      if (parent === cur) break;
      cur = parent;
    }
    return path.join(base, path.relative(base, p));
  };
  // 最终打开阶段加 O_NOFOLLOW，进一步压缩“校验后到打开前”被换成软链的窗口。
  const NFLAG = fs.constants.O_NOFOLLOW || 0;
  const readText = async (p, enc) => {
    const fh = await fsp.open(p, fs.constants.O_RDONLY | NFLAG);
    try {
      return await fh.readFile({ encoding: enc });
    } finally {
      await fh.close();
    }
  };
  const readTextSync = (p, enc) => {
    const fd = fs.openSync(p, fs.constants.O_RDONLY | NFLAG);
    try {
      return fs.readFileSync(fd, enc);
    } finally {
      fs.closeSync(fd);
    }
  };
  const writeData = async (p, data, opts, append) => {
    const o = (typeof opts === 'string') ? { encoding: opts } : (opts || {});
    const flags = fs.constants.O_WRONLY | fs.constants.O_CREAT
      | (append ? fs.constants.O_APPEND : fs.constants.O_TRUNC) | NFLAG;
    const mode = (typeof o.mode === 'number') ? o.mode : 0o666;
    const fh = await fsp.open(p, flags, mode);
    try {
      await fh.writeFile(data, o.encoding ? { encoding: o.encoding } : undefined);
    } finally {
      await fh.close();
    }
  };
  return {
    root: base,
    cwd: base,
    resolve: resolveSafe,
    readFile: async (rel, enc = 'utf8') => readText(await realCheck(rel), enc),
    readFileSync: (rel, enc = 'utf8') => readTextSync(realCheckSync(rel), enc),
    writeFile: async (rel, data, opts) => writeData(await realCheck(rel), data, opts, false),
    appendFile: async (rel, data, opts) => writeData(await realCheck(rel), data, opts, true),
    exists: async (rel) => {
      try {
        await fsp.access(await realCheck(rel));
        return true;
      } catch (_) {
        return false;
      }
    },
    list: async (rel = '.') => {
      const p = await realCheck(rel);
      const names = await fsp.readdir(p);
      return names;
    },
    readdir: async (rel = '.') => {
      const p = await realCheck(rel);
      return fsp.readdir(p, { withFileTypes: true });
    },
    stat: async (rel) => {
      const p = await realCheck(rel);
      return fsp.stat(p);
    },
    mkdir: async (rel, opts = { recursive: true }) => fsp.mkdir(await realCheck(rel), opts),
    remove: async (rel, opts = {}) => fsp.rm(await realCheck(rel), { recursive: false, ...opts }),
  };
}

function makeStorageService() {
  const data = new Map();
  return {
    get: (key, fallback = undefined) => (data.has(String(key)) ? data.get(String(key)) : fallback),
    set: (key, value) => {
      data.set(String(key), value);
      return value;
    },
    has: (key) => data.has(String(key)),
    delete: (key) => data.delete(String(key)),
    clear: () => data.clear(),
    keys: () => [...data.keys()],
    values: () => [...data.values()],
    entries: () => [...data.entries()],
  };
}

function makeScheduler(ctx) {
  const timers = new Map();
  const clear = (id) => {
    const t = timers.get(id);
    if (!t) return;
    timers.delete(id);
    if (t.kind === 'interval') clearInterval(t.handle);
    else clearTimeout(t.handle);
  };
  ctx._addDisposer(() => {
    for (const id of [...timers.keys()]) clear(id);
  });
  return {
    setTimeout: (fn, ms, ...args) => {
      const handle = setTimeout(() => {
        timers.delete(handle);
        fn(...args);
      }, ms);
      timers.set(handle, { kind: 'timeout', handle });
      return handle;
    },
    setInterval: (fn, ms, ...args) => {
      const handle = setInterval(fn, ms, ...args);
      timers.set(handle, { kind: 'interval', handle });
      return handle;
    },
    clearTimeout: clear,
    clearInterval: clear,
    sleep: (ms) => new Promise((r) => setTimeout(r, ms)),
  };
}

function makeToolsService(state, ctx) {
  return {
    register(tool) {
      if (!tool || typeof tool.name !== 'string' || typeof tool.execute !== 'function') {
        throw new TypeError('ctx.tools.register expects a tool from defineTool');
      }
      const name = tool.name;
      if (state.tools.has(name)) throw new Error(`duplicate tool name: ${name}`);
      const schema = toJsonSchema(tool.parameters || tool.inputSchema || tool.input_schema || tool.args);
      const entry = {
        tool,
        name,
        description: String(tool.description || ''),
        schema,
      };
      state.tools.set(name, entry);
      const dispose = () => {
        if (state.tools.get(name) === entry) state.tools.delete(name);
      };
      ctx._addDisposer(dispose);
      return dispose;
    },
    unregister(name) {
      state.tools.delete(String(name));
      return true;
    },
    get(name) {
      const e = state.tools.get(String(name));
      return e ? e.tool : undefined;
    },
    list() {
      return [...state.tools.values()].map((e) => e.tool);
    },
    has(name) {
      return state.tools.has(String(name));
    },
  };
}

async function resolveEntry(pluginPath) {
  const abs = path.resolve(String(pluginPath));
  const st = await fsp.stat(abs);
  if (st.isFile()) {
    if (/\.ts$/i.test(abs)) {
      throw new Error('TypeScript plugin entry is not supported; build it to JavaScript first');
    }
    if (!/\.(mjs|js|cjs)$/i.test(abs)) {
      throw new Error('unsupported plugin entry (expected .mjs/.js/.cjs)');
    }
    return pathToFileURL(abs).href;
  }
  if (!st.isDirectory()) throw new Error('plugin path must be a file or directory');
  let pkg = null;
  try {
    pkg = JSON.parse(await fsp.readFile(path.join(abs, 'package.json'), 'utf8'));
  } catch (e) {
    if (e && e.code !== 'ENOENT') throw new Error(`invalid package.json: ${e.message}`);
  }
  let rel = '';
  if (pkg && typeof pkg.main === 'string') rel = pkg.main;
  if (!rel && pkg && typeof pkg.module === 'string') rel = pkg.module;
  if (!rel && pkg && pkg.exports) {
    const ex = pkg.exports;
    if (typeof ex === 'string') rel = ex;
    else if (ex && typeof ex === 'object') {
      const dot = Object.prototype.hasOwnProperty.call(ex, '.') ? ex['.'] : ex;
      if (typeof dot === 'string') rel = dot;
      else if (dot && typeof dot === 'object') {
        rel = dot.import || dot.default || dot.node || dot.require || '';
      }
    }
  }
  if (!rel) {
    for (const cand of ['index.mjs', 'index.js', 'index.cjs']) {
      if (fs.existsSync(path.join(abs, cand))) {
        rel = cand;
        break;
      }
    }
  }
  if (!rel) {
    throw new Error('no JavaScript entry found (set package.json main/module/exports or add index.mjs)');
  }
  const entry = path.resolve(abs, rel);
  if (/\.ts$/i.test(entry)) {
    throw new Error('TypeScript plugin entry is not supported; build it to JavaScript first');
  }
  if (!fs.existsSync(entry)) throw new Error(`plugin entry not found: ${entry}`);
  return pathToFileURL(entry).href;
}

function injectNames(spec) {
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

const pluginStates = new Map();
let rootCtx = null;
let workspaceService = null;

async function applyPlugin(plugin, ctx, config) {
  if (typeof plugin === 'function') {
    const isClass = plugin.prototype && plugin.prototype instanceof Service;
    if (isClass) {
      if (plugin.length >= 2) return new plugin(ctx, config);
      return new plugin(ctx);
    }
    const r = plugin(ctx, config);
    if (r && typeof r.then === 'function') await r;
    return r;
  }
  if (plugin && typeof plugin.apply === 'function') {
    const r = plugin.apply(ctx, config);
    if (r && typeof r.then === 'function') await r;
    return r;
  }
  throw new Error('plugin module does not export apply(ctx, config) or a default plugin');
}

async function loadOne(def) {
  const id = String(def.id || def.name || `plugin-${pluginStates.size + 1}`);
  const state = {
    id,
    name: String(def.name || id),
    path: String(def.path || ''),
    status: 'loaded',
    error: '',
    tools: new Map(),
    ctx: null,
  };
  try {
    if (!def.path) throw new Error('plugin path is empty');
    const href = await resolveEntry(def.path);
    const mod = await import(`${href}?lh=${Date.now()}`);
    let plugin;
    let injectSpec;
    if (mod.default !== undefined) {
      plugin = mod.default;
      injectSpec = (plugin && plugin.inject) ?? mod.inject;
    } else if (typeof mod.apply === 'function') {
      plugin = {
        name: mod.name,
        inject: mod.inject,
        Config: mod.Config,
        apply: mod.apply.bind(mod),
      };
      injectSpec = mod.inject;
    } else {
      throw new Error('module does not export apply or a default plugin');
    }

    const ctx = new Context(rootCtx);
    ctx._pluginId = id;
    ctx.config = def.config && typeof def.config === 'object' ? def.config : {};
    ctx._overrides.set('logger', makeLogger(id));
    ctx._overrides.set('tools', makeToolsService(state, ctx));
    ctx._overrides.set('storage', makeStorageService());
    ctx._overrides.set('scheduler', makeScheduler(ctx));
    ctx._overrides.set('workspace', workspaceService);
    state.ctx = ctx;

    for (const dep of injectNames(injectSpec)) {
      if (!ctx._hasService(dep)) throw new Error(`missing required service: ${dep}`);
    }
    rootCtx._children.push(ctx);

    await applyPlugin(plugin, ctx, ctx.config);
    ctx.emit('ready');
    state.status = 'loaded';
    logInfo(id, `loaded (${state.tools.size} tool(s))`);
  } catch (e) {
    state.status = 'error';
    state.error = `${e && e.name ? e.name + ': ' : ''}${e && e.message ? e.message : String(e)}`;
    logError(id, e);
  }
  pluginStates.set(id, state);
  return state;
}

function publicState(state) {
  return {
    id: state.id,
    name: state.name,
    path: state.path,
    status: state.status,
    error: state.error,
    tools: [...state.tools.values()].map((e) => ({
      name: e.name,
      description: e.description,
      input_schema: e.schema,
    })),
  };
}

function flatTools() {
  const out = [];
  for (const state of pluginStates.values()) {
    if (state.status !== 'loaded') continue;
    for (const entry of state.tools.values()) {
      out.push({
        plugin_id: state.id,
        plugin_name: state.name,
        tool: entry.name,
        description: entry.description,
        input_schema: entry.schema,
      });
    }
  }
  return out;
}

async function handleLoad(params) {
  // Dispose any previous plugins (load is normally called once per process).
  for (const state of [...pluginStates.values()].reverse()) {
    if (!state.ctx) continue;
    try {
      await state.ctx.dispose();
    } catch (e) {
      logError(state.id, e);
    }
  }
  pluginStates.clear();

  const ws = String(params.workspace || process.cwd());
  workspaceService = makeWorkspaceService(ws);
  rootCtx = new Context(null);
  rootCtx.rootState.logError = (where, err) => logError(where, err);
  rootCtx.rootState.services.set('workspace', workspaceService);
  rootCtx.rootState.provided.add('workspace');
  rootCtx.rootState.loadPlugin = async (plugin, config, parent) => {
    const child = new Context(parent);
    child.config = config && typeof config === 'object' ? config : {};
    parent._children.push(child);
    await applyPlugin(plugin, child, child.config);
    child.emit('ready');
    return child;
  };

  const plugins = Array.isArray(params.plugins) ? params.plugins : [];
  for (const def of plugins) {
    const state = await loadOne(def);
    logInfo('host', `${state.id}: ${state.status}${state.error ? ' — ' + state.error : ''}`);
  }
  return {
    ok: true,
    plugins: [...pluginStates.values()].map(publicState),
    tools: flatTools(),
  };
}

const activeCalls = new Map(); // callId -> { controller, timer, timedOut }
let anonCallSeq = 0;

function callTimeoutMs(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return DEFAULT_CALL_TIMEOUT_MS;
  return Math.min(Math.max(Math.round(n), 1), MAX_CALL_TIMEOUT_MS);
}

function abortActiveCalls(reason) {
  for (const rec of activeCalls.values()) {
    try {
      rec.controller.abort(new Error(reason));
    } catch (_) {
      /* ignore */
    }
  }
}

async function handleCall(params) {
  const pluginId = String(params.plugin || '');
  const toolName = String(params.tool || '');
  const state = pluginStates.get(pluginId);
  if (!state) return { ok: false, is_error: true, text: `plugin not loaded: ${pluginId}` };
  if (state.status !== 'loaded') {
    return { ok: false, is_error: true, text: `plugin not available: ${state.error || state.status}` };
  }
  const entry = state.tools.get(toolName);
  if (!entry) return { ok: false, is_error: true, text: `unknown tool: ${toolName}` };
  const args = (params.arguments === undefined || params.arguments === null) ? {} : params.arguments;
  const bad = validateArgs(entry.schema, args);
  if (bad) return { ok: false, is_error: true, text: `invalid arguments: ${bad}` };

  const rawCallId = String(params.call_id ?? '').trim();
  const callKey = rawCallId || `anon-${++anonCallSeq}`;
  if (activeCalls.has(callKey)) {
    return { ok: false, is_error: true, text: `call already in progress: ${callKey}` };
  }
  const timeoutMs = callTimeoutMs(params.timeout_ms);
  const controller = new AbortController();
  const rec = { controller, timer: null, timedOut: false };
  activeCalls.set(callKey, rec);
  let rejectAbort = null;
  const abortPromise = new Promise((_, reject) => {
    rejectAbort = reject;
  });
  abortPromise.catch(() => {});
  controller.signal.addEventListener('abort', () => {
    const reason = controller.signal.reason;
    let detail;
    if (rec.timedOut) detail = `call timed out after ${timeoutMs}ms`;
    else if (reason instanceof Error && reason.message) detail = reason.message;
    else if (typeof reason === 'string' && reason) detail = reason;
    else detail = 'call cancelled';
    const err = new Error(detail);
    err.lhAbortKind = rec.timedOut ? 'timeout' : 'cancelled';
    if (rejectAbort) rejectAbort(err);
  }, { once: true });
  rec.timer = setTimeout(() => {
    rec.timedOut = true;
    try {
      controller.abort(new Error('timeout'));
    } catch (_) {
      /* ignore */
    }
  }, timeoutMs);
  if (rec.timer && typeof rec.timer.unref === 'function') rec.timer.unref();

  try {
    const execPromise = Promise.resolve().then(() => entry.tool.execute(args, {
      signal: controller.signal,
      callId: callKey,
      pluginId,
      workspace: workspaceService ? workspaceService.root : '',
    }));
    const result = await Promise.race([execPromise, abortPromise]);
    let rendered;
    if (entry.tool.output && typeof entry.tool.output.render === 'function') {
      const renderPromise = Promise.resolve().then(
        () => entry.tool.output.render(args, result));
      rendered = await Promise.race([renderPromise, abortPromise]);
    } else {
      rendered = result;
    }
    return { ok: true, is_error: false, text: clampText(blocksToText(rendered)) };
  } catch (e) {
    if (e && e.lhAbortKind) {
      const tag = e.lhAbortKind === 'timeout' ? 'DSH_PLUGIN_TIMEOUT' : 'DSH_PLUGIN_CANCELLED';
      logInfo(`${pluginId}/${toolName}`, `${tag}: ${e.message}`);
      return { ok: false, is_error: true, text: clampText(`[${tag}] ${e.message}`) };
    }
    const msg = `${e && e.name ? e.name + ': ' : ''}${e && e.message ? e.message : String(e)}`;
    logError(`${pluginId}/${toolName}`, e);
    return { ok: false, is_error: true, text: clampText(`[DSH_PLUGIN_ERROR] ${msg}`) };
  } finally {
    if (rec.timer) clearTimeout(rec.timer);
    if (activeCalls.get(callKey) === rec) activeCalls.delete(callKey);
  }
}

async function handleCancel(params) {
  const callId = String(params.call_id ?? '').trim();
  const rec = callId ? activeCalls.get(callId) : null;
  if (!rec) return { ok: true, cancelled: false };
  const reason = String(params.reason || 'cancelled').slice(0, 300);
  try {
    rec.controller.abort(new Error(reason));
  } catch (_) {
    /* ignore */
  }
  return { ok: true, cancelled: true };
}

async function handleShutdown() {
  abortActiveCalls('host shutting down');
  for (const state of [...pluginStates.values()].reverse()) {
    if (!state.ctx) continue;
    try {
      await state.ctx.dispose();
    } catch (e) {
      logError(state.id, e);
    }
  }
  pluginStates.clear();
  return { ok: true };
}

const handlers = {
  load: handleLoad,
  list_tools: async () => ({ ok: true, tools: flatTools() }),
  call: handleCall,
  cancel: handleCancel,
  shutdown: handleShutdown,
};

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

let pendingLines = 0;
let stdinClosed = false;
let exiting = false;

function maybeExit() {
  if (!stdinClosed || pendingLines > 0 || exiting) return;
  exiting = true;
  setImmediate(() => process.exit(0));
}

async function dispatch(line) {
  let msg;
  try {
    msg = JSON.parse(line);
  } catch (e) {
    send({ id: null, error: `invalid JSON: ${e.message}` });
    return;
  }
  const id = msg.id ?? null;
  const method = String(msg.method || '');
  const fn = handlers[method];
  if (!fn) {
    send({ id, error: `unknown method: ${method}` });
    return;
  }
  try {
    const result = await fn(msg.params || {});
    send({ id, result });
    if (method === 'shutdown') {
      exiting = true;
      setImmediate(() => process.exit(0));
    }
  } catch (e) {
    logError(`method ${method}`, e);
    send({ id, error: `${e && e.name ? e.name + ': ' : ''}${e && e.message ? e.message : String(e)}` });
  }
}

rl.on('line', (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  pendingLines += 1;
  dispatch(trimmed).finally(() => {
    pendingLines -= 1;
    maybeExit();
  });
});

rl.on('close', () => {
  stdinClosed = true;
  maybeExit();
});

process.on('uncaughtException', (err) => {
  logError('uncaughtException', err);
});
process.on('unhandledRejection', (err) => {
  logError('unhandledRejection', err);
});

logInfo('host', `started pid=${process.pid}`);
