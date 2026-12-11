import { createHash } from 'node:crypto';
import { RequestError } from '@agentclientprotocol/sdk';
import {
  getLiveSessionById, IAgentLifecycleService, IAgentLoopService, MAIN_AGENT_ID, type Scope,
} from '@moonshot-ai/agent-core-v2';
import { acpBlocksToContentParts } from './convert';
import type { ContentBlock } from '@agentclientprotocol/sdk';

interface SteeringRequest {
  sessionId: string;
  expectedRequestId: string;
  requestId: string;
  input: ContentBlock[];
}

export function parseSteering(value: unknown): SteeringRequest {
  const body = (value ?? {}) as Partial<SteeringRequest>;
  if ([body.sessionId, body.expectedRequestId, body.requestId].some(id =>
      typeof id !== 'string' || id.length === 0 || id.length > 200) ||
      !Array.isArray(body.input) || !body.input.length || body.input.length > 64 ||
      body.input.some(block => !(block?.type === 'text' && typeof block.text === 'string' ||
          block?.type === 'image' && typeof block.data === 'string' && typeof block.mimeType === 'string'))) {
    throw RequestError.invalidParams(undefined, 'Invalid conditional steering request.');
  }
  return body as SteeringRequest;
}

export function conditionalSteering(core: Scope) {
  const receipts = new Map<string, { digest: string; promptRequestId: string; accepted: boolean }>();
  return (request: SteeringRequest) => {
    const key = JSON.stringify([request.sessionId, request.requestId]);
    const digest = createHash('sha256').update(JSON.stringify([request.expectedRequestId, request.input])).digest('hex');
    const receipt = receipts.get(key);
    if (receipt) {
      if (receipt.digest !== digest) throw RequestError.invalidParams(undefined, 'Steering request identity conflict.');
      return { accepted: receipt.accepted, promptRequestId: receipt.promptRequestId };
    }
    const session = getLiveSessionById(core.accessor, request.sessionId);
    const actor = session?.accessor.get(IAgentLifecycleService).handleOf(MAIN_AGENT_ID);
    const loop = actor?.accessor.get(IAgentLoopService);
    const state = loop?.snapshot();
    if (!loop || state?.state !== 'running' || state.activePromptId !== request.expectedRequestId ||
        state.paused || state.hasPendingRequests || loop.promptHandle(request.requestId)) {
      return { accepted: false, promptRequestId: request.expectedRequestId };
    }
    // No await between the comparison and submission. Both address the one live agent loop.
    loop.sendNow({ role: 'user', content: acpBlocksToContentParts(request.input),
      attributes: { promptId: request.requestId, origin: { kind: 'user' } } });
    const result = { accepted: true, promptRequestId: request.expectedRequestId };
    receipts.set(key, { digest, ...result });
    if (receipts.size > 1024) receipts.delete(receipts.keys().next().value!);
    return result;
  };
}
