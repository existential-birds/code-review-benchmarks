// Scores one Validation Bench review in its verifier container, on this suite's Pi judge.
//
// Upstream's unchanged grader matches comments to labelled bugs, asking its model through a local
// stand-in for the Anthropic API. Each comment that matched none is then checked against the pull
// request's code by a Pi agent, with upstream's instruction. The reward is written last, so a review
// whose judge failed partway has no score rather than a low one.
import { spawn } from 'node:child_process';
import { chmod, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { setTimeout as sleep } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { SDK_VERSION, completeJudge, failure, judgeSlot, openJudge, safeFailure } from '../pi/pi_judge.mjs';

const REPOSITORY = '/app';
const GROUND_TRUTH = '/tests/ground_truth.json';
const OUTPUT = '/logs/verifier';
// As upstream: few enough for one agent session to check each against the code.
const CLAIMS_PER_SESSION = 15;
const REAL_SEVERITIES = ['p0', 'p1', 'p2'];
const SEVERITIES = [...REAL_SEVERITIES, 'p3'];

// A failure whose message is this file's own, so it is safe to log.
class JudgingError extends Error {}

// The JSON object in a reply that may wrap it in prose or a code fence.
function jsonIn(text) {
  try {
    return JSON.parse(text.slice(text.indexOf('{'), text.lastIndexOf('}') + 1));
  } catch {
    throw new JudgingError('not valid JSON');
  }
}

// Waits out the login's rate limit, which answers 429 when many requests arrive at once.
async function completeWhenAllowed(runtime, request, judge, delay) {
  for (;;) {
    try {
      return await completeJudge(runtime, request, judge);
    } catch (error) {
      if (error?.http_status !== 429) throw error;
      await sleep(delay * (1 + Math.random()));
      delay = Math.min(delay * 2, 30_000);
    }
  }
}

// Answers the grader's Messages API requests with the Pi judge. The grader drops a request after 45
// seconds and asks again, five times in all, so a repeat joins the request still waiting here.
export function matcherServer(runtime, judge, usage, delay = 2_000) {
  const waiting = new Map();
  const complete = (content) => {
    if (!waiting.has(content)) {
      const request = { messages: [{ role: 'user', content }] };
      const answer = completeWhenAllowed(runtime, request, judge, delay);
      waiting.set(content, answer);
      answer.then(({ metadata }) => usage.push(metadata.usage), () => waiting.delete(content));
    }
    return waiting.get(content);
  };
  return createServer(async (request, response) => {
    const reply = (status, body) => {
      response.writeHead(status, { 'content-type': 'application/json' });
      response.end(JSON.stringify(body));
    };
    try {
      let body = '';
      for await (const chunk of request) body += chunk;
      const { messages, output_config: output } = JSON.parse(body);
      const content = `${messages[0].content}\n\nReply with only a JSON object matching this schema:\n`
        + JSON.stringify(output.format.schema);
      const { text } = await complete(content);
      let answer;
      try {
        answer = jsonIn(text);
      } catch (error) {
        waiting.delete(content);
        throw error;
      }
      reply(200, { content: [{ type: 'text', text: JSON.stringify(answer) }] });
    } catch (error) {
      reply(502, safeFailure(error));
    }
  });
}

async function grade(runtime, judge, usage, directory) {
  const server = matcherServer(runtime, judge, usage);
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  try {
    const grader = spawn('bun', ['/tests/review-score.js', '/logs/artifacts/review.json', GROUND_TRUTH,
      directory, '--precision'], {
      stdio: 'inherit',
      env: { PATH: process.env.PATH, HOME: process.env.HOME, ANTHROPIC_API_KEY: 'unused',
        ANTHROPIC_BASE_URL: `http://127.0.0.1:${server.address().port}` },
    });
    const code = await new Promise((resolve, reject) => grader.on('error', reject).on('exit', resolve));
    if (code !== 0) throw new JudgingError(`The grader exited with ${code}`);
  } finally {
    server.close();
  }
}

// Text the pull request's author or a reviewer wrote, fenced as upstream fences it: its own closing
// tags are broken up, so it can't end the fence early.
function untrusted(tag, text) {
  return `<${tag}>\n${text.replace(new RegExp(`</(${tag})`, 'gi'), '<\\/$1')}\n</${tag}>`;
}

export function precisionPrompt(instruction, pr, claims) {
  const values = {
    TITLE: untrusted('pr-title', pr.title),
    DESCRIPTION: untrusted('pr-description', pr.description),
    CLAIMS: claims.map((claim) =>
      `### ${claim.id}\n${untrusted('comment', `${claim.filePath}:${claim.line}\n\n${claim.body}`)}`).join('\n\n'),
  };
  // One pass, so a placeholder inside untrusted text stays text.
  return instruction.replace(/@(TITLE|DESCRIPTION|CLAIMS)@/g, (_, name) => values[name]);
}

// The reply's judgments in the claims' order; throws unless there is exactly one valid one for each.
export function readJudgments(text, claims) {
  const { judgments } = jsonIn(text ?? '');
  if (!Array.isArray(judgments) || judgments.length !== claims.length) {
    throw new JudgingError(`expected exactly ${claims.length} judgments`);
  }
  return claims.map(({ id }) => {
    const judgment = judgments.find((candidate) => candidate?.id === id);
    if (!judgment) throw new JudgingError(`no judgment for ${id}`);
    if (typeof judgment.real !== 'boolean' || typeof judgment.onDiff !== 'boolean'
        || !SEVERITIES.includes(judgment.severity) || typeof judgment.reasoning !== 'string') {
      throw new JudgingError(`${id} needs boolean real and onDiff, a severity of ${SEVERITIES.join(', ')}, and reasoning`);
    }
    return judgment;
  });
}

export function isRealBug({ real, onDiff, severity }) {
  return real && onDiff && REAL_SEVERITIES.includes(severity);
}

export async function askJudge(session, prompt, claims) {
  const ask = async (text) => {
    await session.prompt(text);
    const stop = session.messages.findLast((message) => message.role === 'assistant')?.stopReason;
    if (stop !== 'stop') throw failure('transport', 'The judge did not finish', { stop_reason: stop });
    return session.getLastAssistantText();
  };
  const reply = await ask(prompt);
  try {
    return readJudgments(reply, claims);
  } catch (error) {
    // One repair turn, as upstream gives its judges.
    return readJudgments(await ask(`That reply can't be used: ${error.message}. `
      + 'Reply again with only the JSON, one judgment per comment.'), claims);
  }
}

// Pull requests and comments are untrusted, so what they talk the agent into running runs as a user
// that can read the checkout but not the judge's login, and can write neither scores nor code.
export function asNobody({ command, cwd }) {
  return {
    command: 'exec setpriv --reuid=65534 --regid=65534 --clear-groups --no-new-privs bash -c "$JUDGE_COMMAND"',
    cwd, env: { PATH: process.env.PATH, HOME: '/tmp', JUDGE_COMMAND: command },
  };
}

// An agent that reads the checkout, and takes nothing from it: no project instructions, skills or extensions.
async function openSession(pi, runtime, judge) {
  const agentDir = '/tmp/judge-agent';
  const settingsManager = pi.SettingsManager.inMemory({ retry: { enabled: true, maxRetries: 6 } });
  const resourceLoader = new pi.DefaultResourceLoader({
    cwd: REPOSITORY, agentDir, settingsManager,
    noExtensions: true, noSkills: true, noPromptTemplates: true, noThemes: true, noContextFiles: true,
  });
  await resourceLoader.reload();
  const model = runtime.getModel(judge.provider, judge.model);
  if (!model) throw failure('runtime', 'Pinned judge model unavailable');
  const { session } = await pi.createAgentSession({
    cwd: REPOSITORY, agentDir, settingsManager, resourceLoader, modelRuntime: runtime, model,
    // Pi's other tools run inside this process, as root.
    tools: ['bash'], customTools: [pi.createBashToolDefinition(REPOSITORY, { spawnHook: asNobody })],
    sessionManager: pi.SessionManager.inMemory(REPOSITORY),
    ...(judge.effort === 'default' ? {} : { thinkingLevel: judge.effort }),
  });
  return session;
}

async function main() {
  const json = async (path) => JSON.parse(await readFile(path, 'utf8'));
  const judge = judgeSlot(await json('/tests/judge.json'));
  const { pi, runtime } = await openJudge();
  await mkdir(OUTPUT, { recursive: true });
  // Closes the scores to the agent's user. The folder below is shared from the host, and Docker on macOS
  // ignores the modes there.
  await chmod('/logs', 0o700);
  const matching = [];
  await grade(runtime, judge, matching, '/tmp/grade');
  const grading = await json('/tmp/grade/grading.json');
  const reward = await json('/tmp/grade/reward.json');
  // The agent below judges comments without the labelled bugs in reach.
  await rm(GROUND_TRUTH);
  await rm('/tmp/grade', { recursive: true });
  const claims = grading.unmatchedComments.map((comment, index) => ({ ...comment, id: `c${index + 1}` }));
  const instruction = await readFile('/tests/precision.md', 'utf8');
  const pr = await json('/tests/pr.json');
  const judgments = [], sessions = [];
  for (let start = 0; start < claims.length; start += CLAIMS_PER_SESSION) {
    const batch = claims.slice(start, start + CLAIMS_PER_SESSION);
    const session = await openSession(pi, runtime, judge);
    try {
      judgments.push(...await askJudge(session, precisionPrompt(instruction, pr, batch), batch));
      sessions.push(session.getSessionStats().tokens);
    } finally {
      session.dispose();
    }
  }
  await writeFile(`${OUTPUT}/grading.json`, JSON.stringify({
    ...grading,
    precisionJudgments: claims.map((claim, index) => (
      { ...claim, judgment: judgments[index], isTruePositive: isRealBug(judgments[index]) })),
    judge: { ...judge, sdk_version: SDK_VERSION, matching_usage: matching, precision_usage: sessions },
  }, null, 2));
  await writeFile(`${OUTPUT}/reward.json`, JSON.stringify({
    ...reward,
    judged_true_positives: judgments.filter(isRealBug).length, unjudged_comments: 0,
  }));
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  try {
    await main();
  } catch (error) {
    // Anything but this file's own and system errors can carry request details, so only its category is logged.
    console.error('Judging failed:', error instanceof JudgingError || error?.syscall ? error.message : safeFailure(error));
    // A request still waiting out a rate limit would keep the process alive.
    process.exit(1);
  }
}
