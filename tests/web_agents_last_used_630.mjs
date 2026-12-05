// kittrial-5bb.630 r2 (codexrev M1): classify the old keys of agents taken from a REAL roster response.
// argv: agentsBulk.js URL, JSON file of {now_ms, agents}. Prints one JSON object: per agent, the superseded keys as
// [credential id, kind, inUse, ticked], and the display moment (ISO) the page would show for each key's last use.
import { readFileSync } from 'node:fs';
const [bulkUrl, inputPath] = process.argv.slice(2);
const bulk = await import(bulkUrl);
const input = JSON.parse(readFileSync(inputPath, 'utf8'));
const out = {};
for (const agent of input.agents) {
  out[agent.id] = {
    superseded: bulk.supersededKeys(agent, input.now_ms).map((e) => [e.credential.id, e.kind, e.inUse, e.ticked]),
    shown: (agent.credentials || []).map((c) => [c.id, typeof bulk.isoOf === 'function' ? bulk.isoOf(c.last_used) : null]),
  };
}
console.log(JSON.stringify(out));
