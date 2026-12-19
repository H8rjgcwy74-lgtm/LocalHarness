// Register the DSH/Cordis import aliases before loading the host.
import { register } from 'node:module';

register(new URL('./loader.mjs', import.meta.url).href, import.meta.url);
await import('./host.mjs');
