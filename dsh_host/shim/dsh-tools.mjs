// Compatibility shim for @deepseek-ai/dsh-tools (defineTool).
export const TOOL_MARKER = Symbol.for('local-harness.dsh.tool');

export function defineTool(defOrName, options) {
  const def =
    typeof defOrName === 'string' ? { name: defOrName, ...(options || {}) } : defOrName;
  if (!def || typeof def !== 'object') {
    throw new TypeError('defineTool expects an object');
  }
  if (typeof def.name !== 'string' || !def.name.trim()) {
    throw new TypeError('defineTool: name must be a non-empty string');
  }
  if (typeof def.execute !== 'function') {
    throw new TypeError(`defineTool(${def.name}): execute must be a function`);
  }
  return { ...def, [TOOL_MARKER]: true };
}

export default { defineTool };
