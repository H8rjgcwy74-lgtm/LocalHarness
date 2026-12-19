// Minimal DSH / Cordis plugin that works through Local Harness's compatibility host.
// The imports below are mapped to dsh_host/shim/* by dsh_host/loader.mjs.
import { defineTool } from '@deepseek-ai/dsh-tools';

export const name = 'hello-dsh-plugin';
export const inject = ['tools'];

export function apply(ctx) {
  ctx.tools.register(defineTool({
    name: 'greet',
    description: 'Greet someone by name.',
    parameters: {
      name: { type: 'string', required: true, description: 'The name to greet' },
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: value }],
    },
    async execute(args) {
      return `Hello, ${args.name}!`;
    },
  }));

  ctx.tools.register(defineTool({
    name: 'workspace_list',
    description: 'List files in the Local Harness workspace.',
    parameters: {
      path: { type: 'string', required: false, description: 'Relative path inside the workspace' },
    },
    output: {
      schema: { type: 'array', items: { type: 'string' } },
      render: (_args, value) => [{ type: 'text', text: value.join('\n') }],
    },
    async execute(args) {
      const rel = args && args.path ? args.path : '.';
      return await ctx.workspace.list(rel);
    },
  }));
}
