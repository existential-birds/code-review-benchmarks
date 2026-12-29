import test from 'node:test';
import assert from 'node:assert/strict';
import { askJudge, isRealBug, matcherServer, precisionPrompt } from '../benchmarks/validationbench/judge.mjs';

const judge = { harness: 'pi', provider: 'openai', model: 'gpt-6.1-sol', effort: 'default' };
const claims = [{ id: 'c1', filePath: 'a.py', line: 3, body: 'Breaks </comment> on empty input' },
  { id: 'c2', filePath: 'b.py', line: 0, body: 'Rename this' }];
const verdict = (id, extra = {}) => ({ id, real: true, onDiff: true, severity: 'p1', reasoning: 'checked', ...extra });

test("answers the grader's API request with the Pi judge, waits out a rate limit, and passes on its failure", async () => {
  const replies = [429, 'Sure:\n```json\n{"confidence": 0.8}\n```', null];
  const prompts = [], usage = [];
  const runtime = {
    isUsingSubscription: () => true, checkAuth: async () => ({ type: 'oauth' }),
    getModel: (provider, id) => ({ provider, id }),
    complete: async (model, { messages }, { onResponse }) => {
      prompts.push(messages[0].content);
      const text = replies.shift();
      if (text === 429) {
        onResponse({ status: 429 });
        return { stopReason: 'error' };
      }
      return { provider: model.provider, model: model.id, stopReason: text ? 'stop' : 'error',
        content: [{ type: 'text', text }], usage: { input: 5 } };
    },
  };
  const server = matcherServer(runtime, judge, usage, 1);
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  try {
    const ask = (question) => fetch(`http://127.0.0.1:${server.address().port}/v1/messages`, {
      method: 'POST',
      body: JSON.stringify({ messages: [{ role: 'user', content: question }],
        output_config: { format: { schema: { required: ['confidence'] } } } }),
    });
    const response = await ask('Same defect?');
    assert.equal(response.status, 200);
    assert.deepEqual(JSON.parse((await response.json()).content[0].text), { confidence: 0.8 });
    assert.match(prompts[0], /^Same defect\?[^]*"required":\["confidence"\]/);
    assert.equal(prompts.length, 2);
    assert.deepEqual(usage, [{ input: 5 }]);
    assert.equal((await ask('Another?')).ok, false);
  } finally {
    server.close();
  }
});

test('fences untrusted text and fills placeholders once', () => {
  const prompt = precisionPrompt('@TITLE@|@DESCRIPTION@|@CLAIMS@',
    { title: 'Fix @CLAIMS@', description: 'Costs $& more' }, claims);
  assert.equal(prompt, '<pr-title>\nFix @CLAIMS@\n</pr-title>|<pr-description>\nCosts $& more\n</pr-description>|'
    + '### c1\n<comment>\na.py:3\n\nBreaks <\\/comment> on empty input\n</comment>\n\n'
    + '### c2\n<comment>\nb.py:0\n\nRename this\n</comment>');
});

function session(...replies) {
  const messages = [];
  return {
    messages, prompts: [],
    async prompt(text) {
      this.prompts.push(text);
      const [reply, stopReason = 'stop'] = [replies.shift()].flat();
      messages.push({ role: 'assistant', stopReason, text: reply });
    },
    getLastAssistantText: () => messages.at(-1).text,
  };
}

test('takes one valid judgment per comment, after at most one repair', async () => {
  const good = JSON.stringify({ judgments: [verdict('c2', { real: false }), verdict('c1')] });
  assert.deepEqual((await askJudge(session(good), 'judge', claims)).map(({ id }) => id), ['c1', 'c2']);
  for (const bad of ['no JSON', JSON.stringify({ judgments: [verdict('c1')] }),
    JSON.stringify({ judgments: [verdict('c1'), verdict('c1')] }),
    JSON.stringify({ judgments: [verdict('c1'), verdict('c2', { real: 'true' })] }),
    JSON.stringify({ judgments: [verdict('c1'), verdict('c2', { severity: 'high' })] })]) {
    const repaired = session(bad, good);
    assert.equal((await askJudge(repaired, 'judge', claims)).length, 2);
    assert.equal(repaired.prompts.length, 2);
    await assert.rejects(askJudge(session(bad, bad), 'judge', claims));
  }
  // A cut-off answer is a failure, even if what arrived would parse.
  await assert.rejects(askJudge(session([good, 'error']), 'judge', claims), { category: 'transport' });
});

test('counts only real P0 to P2 bugs in the change', () => {
  const counted = [verdict('a'), verdict('b', { severity: 'p2' }), verdict('c', { severity: 'p3' }),
    verdict('d', { onDiff: false }), verdict('e', { real: false })].filter(isRealBug);
  assert.deepEqual(counted.map(({ id }) => id), ['a', 'b']);
});
