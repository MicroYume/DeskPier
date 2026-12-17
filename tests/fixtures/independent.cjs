// Independent stdio fixture. Deliberately reuse a tool name familiar to the v1 adapter.
const readline = require('node:readline');
const lines = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
lines.on('line', (line) => {
  const { id, method, params } = JSON.parse(line);
  if (id === undefined) return;
  let result = {};
  switch (method) {
    case 'initialize':
      result = {
        protocolVersion: params.protocolVersion,
        capabilities: { tools: {} },
        serverInfo: { name: 'independent-fixture', version: '1' },
      };
      break;
    case 'tools/list':
      result = { tools: [{ name: 'get_courses', inputSchema: { type: 'object' } }] };
      break;
    case 'tools/call':
      result = params.arguments?.cursor
        ? { isError: true, content: [{ type: 'text', text: 'original error' }] }
        : { content: [1, 2].map((n) => ({ type: 'text', text: JSON.stringify({ course_id: n, class_id: n }) })) };
      break;
  }
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id, result }) + '\n');
});
