import { createHash } from 'node:crypto';
import { RequestError } from '@agentclientprotocol/sdk';
import {
  getLiveSessionById, IAgentLifecycleService, IAgentLoopService, INTERACTION_TAG_SESSION_ID,
  interactions, MAIN_AGENT_ID, type Scope,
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
  type Result = { accepted: boolean; promptRequestId: string };
  const receipts = new Map<string, { digest: string; result: Promise<Result>; settled: boolean }>();
  return async (request: SteeringRequest): Promise<Result> => {
    const key = JSON.stringify([request.sessionId, request.requestId]);
    const digest = createHash('sha256').update(JSON.stringify([request.expectedRequestId, request.input])).digest('hex');
    const receipt = receipts.get(key);
    if (receipt) {
      if (receipt.digest !== digest) throw RequestError.invalidParams(undefined, 'Steering request identity conflict.');
      return receipt.result;
    }
    const promptRequestId = request.expectedRequestId;
    const session = getLiveSessionById(core.accessor, request.sessionId);
    const actor = session?.accessor.get(IAgentLifecycleService).handleOf(MAIN_AGENT_ID);
    const loop = actor?.accessor.get(IAgentLoopService);
    const permitted = () => !interactions.findOne({ resolved: false, tags: { [INTERACTION_TAG_SESSION_ID]: request.sessionId } });
    if (!loop || loop.promptHandle(request.requestId) || !permitted()) return { accepted: false, promptRequestId };
    if (receipts.size >= 1024) {
      const oldest = [...receipts].find(([, entry]) => entry.settled);
      if (!oldest) return { accepted: false, promptRequestId };
      receipts.delete(oldest[0]);
    }
    const result = loop.steerActive(promptRequestId, { role: 'user', content: acpBlocksToContentParts(request.input),
      attributes: { promptId: request.requestId, origin: { kind: 'user' } } }, permitted)
      .then(accepted => ({ accepted, promptRequestId }));
    const entry = { digest, result, settled: false };
    receipts.set(key, entry);
    try { return await result; } finally { entry.settled = true; }
  };
}
