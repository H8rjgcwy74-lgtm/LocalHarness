// ESM resolve hook: map DSH / Cordis bare imports to the local compatibility shim.
const SHIM = new URL('./shim/', import.meta.url);
const MAP = {
  '@deepseek-ai/cordis': new URL('cordis.mjs', SHIM).href,
  '@deepseek-ai/dsh-tools': new URL('dsh-tools.mjs', SHIM).href,
};

export async function resolve(specifier, context, nextResolve) {
  if (Object.prototype.hasOwnProperty.call(MAP, specifier)) {
    return { url: MAP[specifier], shortCircuit: true };
  }
  return nextResolve(specifier, context);
}
