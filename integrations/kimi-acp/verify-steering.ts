/** Exercise the installed ACP owner against the upstream in-memory model fixture. */
import assert from 'node:assert/strict';
import { mkdtemp, readFile, readdir, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createTestClient } from './test/_helpers/acpClient';
import { writeFakeModelConfig } from './test/_helpers/fakeModelConfig';
import { createScriptedProvider } from './test/_helpers/scriptedProvider';

const home = await mkdtemp(join(tmpdir(), 'kimi-owner-verification-'));
const entered = Promise.withResolvers<void>(), release = Promise.withResolvers<void>();
let client: Awaited<ReturnType<typeof createTestClient>> | undefined;
try {
  await writeFakeModelConfig(home);
  const scripted = createScriptedProvider();
  const gatedResponse = { parts: [{ type: 'text' as const, text: 'Acknowledged' }],
    onStream: async () => { entered.resolve(); await release.promise; } };
  scripted.mockNextProviderResponse(gatedResponse);
  scripted.mockNextText('Finished');
  client = await createTestClient({ homeDir: home, extraSeeds: [scripted.seed] });
  await client.send('initialize', { protocolVersion: 1, clientCapabilities: {} });
  const { sessionId } = await client.send('session/new', { cwd: home, mcpServers: [] }) as { sessionId: string };
  const request = { sessionId, expectedRequestId: 'original-request', requestId: 'correction',
    input: [{ type: 'text', text: 'Amend the request' }] };
  const prompt = client.send('session/prompt', { sessionId, _meta: { 'ribbon-field/prompt-id': request.expectedRequestId },
    prompt: [{ type: 'text', text: 'Start the request' }] });
  await entered.promise;
  assert.deepEqual(await client.send('_ribbon/steer', { ...request, expectedRequestId: 'retired', requestId: 'obsolete-input' }),
    { accepted: false, promptRequestId: 'retired' });
  const accepted = { accepted: true, promptRequestId: request.expectedRequestId };
  assert.deepEqual(await client.send('_ribbon/steer', request), accepted);
  assert.deepEqual(await client.send('_ribbon/steer', request), accepted);
  release.resolve();
  assert.deepEqual(await prompt, { stopReason: 'end_turn' });
  assert.deepEqual(await client.send('_ribbon/steer', { ...request, requestId: 'late' }),
    { accepted: false, promptRequestId: request.expectedRequestId });
  assert.equal(scripted.callCount(), 2);
  assert.equal(scripted.callHistory()[1]?.filter(message => message.role === 'user' &&
    message.content.some(part => part.type === 'text' && part.text === 'Amend the request')).length, 1);
  await client.close();
  client = undefined;
  const [workspace] = (await readdir(join(home, 'sessions'))).filter(name => !name.startsWith('.'));
  const wire = await readFile(join(home, 'sessions', workspace!, sessionId, 'agents/main/wire.jsonl'), 'utf8');
  const records = wire.trim().split('\n').map(line => JSON.parse(line));
  assert.equal(records.filter(row => row.type === 'turn.prompt').length, 1);
  assert.equal(records.filter(row => row.type === 'turn.steer' && row.messageId === 'correction' && row.turnId === 0).length, 1);
} finally {
  release.resolve();
  if (client) await client.close();
  await rm(home, { recursive: true, force: true });
}
