import test from 'node:test';
import assert from 'node:assert/strict';
import { SDK_VERSION, completeJudge, safeFailure } from '../benchmarks/pi/pi_judge.mjs';
import { refreshLogin } from '../benchmarks/pi/pi_refresh.mjs';

const request = {
  messages: [{ role: 'user', content: 'Original AACR prompt' }],
  temperature: 0, max_tokens: 3000, top_p: 0.95,
  extra_body: { chat_template_kwargs: { enable_thinking: false } },
};
const response = {
  provider: 'openai', model: 'gpt-6.1-sol',
  content: [{ type: 'thinking', thinking: 'private reasoning' }, { type: 'text', text: 'Rationale\n[1]' }],
  stopReason: 'stop', usage: { input: 1, output: 2 },
};
function runtime(result = response) {
  return {
    isUsingSubscription: () => true,
    checkAuth: async () => ({ type: 'oauth' }),
    getModel: (provider, model) => ({ provider, id: model }),
    complete: async (...args) => { runtime.lastCall = args; return result; },
  };
}

test('preserves AACR prompt while omitting subscription-rejected sampling options', async () => {
  const result = await completeJudge(runtime(), request);
  assert.equal(result.text, 'Rationale\n[1]');
  assert.deepEqual(runtime.lastCall[0], { provider: 'openai', id: 'gpt-6.1-sol' });
  assert.equal(runtime.lastCall[1].messages[0].content, request.messages[0].content);
  const { onResponse, ...options } = runtime.lastCall[2];
  assert.deepEqual(options, { transport: 'sse', maxRetries: 0 });
  // The Python transport refuses an answer without exactly these.
  const { provider, model, subscription, sdk_version, pi_ai_version, stop_reason } = result.metadata;
  assert.deepEqual({ provider, model, subscription, sdk_version, pi_ai_version, stop_reason }, {
    provider: 'openai', model: 'gpt-6.1-sol', subscription: true,
    sdk_version: SDK_VERSION, pi_ai_version: SDK_VERSION, stop_reason: 'stop',
  });
  // The evidence says which of AACR's options the judge never got.
  const sent = Object.keys({ ...request, ...request.extra_body }).filter(
    (name) => !['messages', 'extra_body'].includes(name));
  assert.deepEqual(result.metadata.effective_options.unsupported_upstream_options.toSorted(), sent.toSorted());
  assert.equal(result.metadata.effective_options.temperature, null);
});

test('rejects anything but a subscription login without attempting completion', async () => {
  for (const login of [{ isUsingSubscription: () => false }, { checkAuth: async () => ({ type: 'api_key' }) }]) {
    const r = { ...runtime(), ...login, complete: () => assert.fail('must not use fallback') };
    await assert.rejects(completeJudge(r, request), { category: 'authentication' });
  }
});

test('rejects SDK errors, aborted results, absent and nontext output', async () => {
  for (const [value, category] of [
    [{ ...response, stopReason: 'error' }, 'transport'],
    [{ ...response, stopReason: 'aborted' }, 'transport'],
    [undefined, 'transport'],
    [{ ...response, stopReason: 'toolUse' }, 'output'],
    [{ ...response, content: [{ type: 'text', text: '' }] }, 'output'],
    [{ ...response, content: [{ type: 'toolCall', id: 't' }] }, 'output'],
  ]) {
    const r = { ...runtime(), complete: async () => value };
    await assert.rejects(completeJudge(r, request), { category });
  }
});

test('retains HTTP status and distinguishes authentication rejection', async () => {
  const r = runtime();
  r.complete = async (_model, _context, options) => {
    await options.onResponse({ status: 401, headers: { Authorization: 'Bearer private' } });
    return { ...response, stopReason: 'error', errorMessage: 'private token' };
  };
  const saved = safeFailure(await completeJudge(r, request).catch((error) => error));
  assert.deepEqual([saved.category, saved.http_status, saved.stop_reason], ['authentication', 401, 'error']);
  assert.equal(JSON.stringify(saved).includes('private'), false);
});

test('rejects completion identity different from selected judge', async () => {
  const r = runtime({ ...response, provider: 'openai-codex' });
  await assert.rejects(completeJudge(r, request), { category: 'runtime' });
});

test('host refresh asks Pi for the pinned judge model with the requested validity', async () => {
  const calls = [];
  const r = runtime();
  r.getAuth = async (...args) => { calls.push(args); return { auth: { apiKey: 'token' }, source: 'OAuth' }; };
  await refreshLogin(r, 1_800_000);
  assert.deepEqual(calls, [[{ provider: 'openai', id: 'gpt-6.1-sol' }, { minOAuthValidityMs: 1_800_000 }]]);
});

test('host refresh fails without a subscription login or when Pi cannot refresh', async () => {
  const absent = runtime();
  absent.isUsingSubscription = () => false;
  absent.getAuth = () => assert.fail('must not refresh another credential');
  await assert.rejects(refreshLogin(absent, 1_800_000), { category: 'authentication' });
  for (const getAuth of [async () => { throw Object.assign(new Error('Bearer secret'), { code: 'oauth' }); },
                         async () => undefined, async () => ({ auth: { apiKey: 'k' }, source: 'env' })]) {
    const r = runtime();
    r.getAuth = getAuth;
    const failure = safeFailure(await refreshLogin(r, 1_800_000).catch((error) => error));
    assert.equal(failure.category, 'authentication');
    assert.equal(JSON.stringify(failure).includes('secret'), false);
  }
});

test('asks for the judge slot\'s model and effort, and refuses another judge', async () => {
  const slot = { harness: 'pi', provider: 'openai', model: 'gpt-7', effort: 'high' };
  const r = runtime({ ...response, model: 'gpt-7' });
  const result = await completeJudge(r, request, slot);
  assert.deepEqual(runtime.lastCall[0], { provider: 'openai', id: 'gpt-7' });
  assert.equal(runtime.lastCall[2].reasoningEffort, 'high');
  assert.equal(result.metadata.model, 'gpt-7');
  assert.equal(result.metadata.effective_options.reasoning, 'high');
  // The default slot sends no effort and refuses a response from another model.
  await assert.rejects(completeJudge(runtime({ ...response, model: 'gpt-7' }), request), { category: 'runtime' });
  assert.equal('reasoningEffort' in runtime.lastCall[2], false);
  for (const bad of [{ ...slot, provider: 'openrouter' }, { ...slot, effort: 'extreme' }, { ...slot, extra: 1 }]) {
    await assert.rejects(completeJudge(runtime(), request, bad), { category: 'request' });
  }
});
