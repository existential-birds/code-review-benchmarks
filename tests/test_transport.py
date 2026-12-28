"""Transport-only doubles; scoring behavior is tested through AACR separately."""
import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from benchmarks.aacr.transport import PI_SDK_PINS, JudgeTransportError, PiJudgeClient


class PiSdkPinTests(unittest.TestCase):
    def test_pi_sdk_pins_agree(self):
        pi = Path(__file__).resolve().parents[1] / "benchmarks/pi"
        lock = json.loads((pi / "package-lock.json").read_text())["packages"]
        judge_version = subprocess.check_output(
            ["node", "--input-type=module", "-e",
             "import { SDK_VERSION } from './pi_judge.mjs'; console.log(SDK_VERSION)"], cwd=pi, text=True).strip()
        for name in ("@earendil-works/pi-coding-agent", "@earendil-works/pi-ai"):
            with self.subTest(package=name):
                self.assertEqual(PI_SDK_PINS[name], judge_version)
                self.assertEqual(lock[f"node_modules/{name}"]["version"], judge_version)


class PiJudgeClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.client = PiJudgeClient(self.path)

    def helper(self, payload, returncode=0, stderr=b""):
        """Pi's helper process, answering ``payload``."""
        self.process = SimpleNamespace(
            returncode=returncode, communicate=AsyncMock(return_value=(json.dumps(payload).encode(), stderr)))
        return patch("asyncio.create_subprocess_exec", AsyncMock(return_value=self.process))

    def success(self, text="Full rationale\n[1]", **metadata):
        return {
            "ok": True,
            "text": text,
            "metadata": {
                "provider": "openai", "model": "gpt-6.1-sol",
                "subscription": True, "sdk_version": PI_SDK_PINS["@earendil-works/pi-coding-agent"],
                "pi_ai_version": PI_SDK_PINS["@earendil-works/pi-ai"], "stop_reason": "stop",
                "usage": {"input": 20, "output": 5}, **metadata,
            },
        }

    async def call(self):
        return await self.client.chat.completions.create(
            model="gpt-6.1-sol", messages=[{"role": "user", "content": "AACR prompt"}],
            temperature=0, max_tokens=3000, top_p=0.95,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )

    def saved_call(self):
        return json.loads((self.path / "judge-call-0001.json").read_text())

    async def test_full_text_and_requested_options_are_retained(self):
        answer = self.success("A" * 800 + "\n[1]")
        with self.helper(answer):
            response = await self.call()
        self.assertEqual(response.choices[0].message.content, answer["text"])
        self.assertEqual(self.client.failures, [])
        sent = json.loads(self.process.communicate.call_args.args[0])
        self.assertEqual((sent["messages"], sent["top_p"]), ([{"role": "user", "content": "AACR prompt"}], 0.95))
        saved = self.saved_call()
        self.assertEqual((saved["request"], saved["response"]), (sent, answer))

    async def test_the_judge_slot_reaches_pi_and_its_response_must_match(self):
        slot = {"harness": "pi", "provider": "openai", "model": "gpt-7", "effort": "high"}
        client = PiJudgeClient(self.path / "slot", slot)
        answer = self.success(model="gpt-7")
        with self.helper(answer) as spawn:
            await client.chat.completions.create(model="gpt-7", messages=[{"role": "user", "content": "AACR prompt"}])
        self.assertEqual(json.loads(spawn.call_args.args[2]), slot)
        # The default slot's client refuses a response from another model.
        with self.helper(answer), self.assertRaisesRegex(JudgeTransportError, "protocol"):
            await self.call()

    async def test_authentication_failure_is_sticky_and_safe(self):
        failure = {"ok": False, "error": {"category": "authentication", "message": "secret credential",
                                          "http_status": 401, "stop_reason": "error"}}
        with self.helper(failure, 1, b"secret credential"), self.assertRaisesRegex(JudgeTransportError, "authentication"):
            await self.call()
        with self.helper(self.success("[]")):
            await self.call()
        [recorded] = self.client.failures
        self.assertEqual((recorded["category"], recorded["http_status"], recorded["stop_reason"]),
                         ("authentication", 401, "error"))
        self.assertEqual(self.saved_call()["failure"], recorded)
        self.assertNotIn("secret credential", "".join(p.read_text() for p in self.path.iterdir()))

    async def test_a_crashed_helper_or_an_invalid_completion_is_a_recorded_failure(self):
        for payload, code, category in [
            (self.success(), 2, "subprocess"),
            ({}, 0, "protocol"),
            (self.success(None), 0, "protocol"),
            (self.success(" "), 0, "protocol"),
            (self.success(subscription=False), 0, "protocol"),
            (self.success(sdk_version="0.0.0"), 0, "protocol"),
            (self.success(pi_ai_version="0.0.0"), 0, "protocol"),
        ]:
            with self.subTest(payload=payload, code=code):
                with self.helper(payload, code), self.assertRaisesRegex(JudgeTransportError, category):
                    await self.call()
                self.assertEqual(self.client.failures[-1]["category"], category)

    async def test_failed_spawn_still_records_diagnostic(self):
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=OSError("private token"))):
            with self.assertRaisesRegex(JudgeTransportError, "subprocess"):
                await self.call()
        saved = self.saved_call()
        self.assertEqual(saved["failure"]["category"], "subprocess")
        self.assertNotIn("private token", json.dumps(saved))

    async def test_an_answer_slower_than_ten_minutes_is_kept(self):
        # Only Harbor's verifier timeout, which may be longer, limits a call. The event loop's
        # clock jumps ahead, so a deadline of the client's own would fire.
        loop = asyncio.get_running_loop()
        now, ahead = loop.time, 0

        async def slow(_request):
            nonlocal ahead
            ahead = 1800
            await asyncio.sleep(0.01)
            return json.dumps(self.success()).encode(), b""

        with self.helper(self.success()), patch.object(loop, "time", lambda: now() + ahead):
            self.process.communicate = slow
            self.process.kill, self.process.wait = Mock(), AsyncMock()
            response = await self.call()
        self.assertEqual(response.choices[0].message.content, "Full rationale\n[1]")

    async def test_a_verifier_timeout_stops_the_helper_and_records_the_failure(self):
        # Harbor cancels the call when the verifier's time runs out.
        spawned = asyncio.get_running_loop().create_future()
        spawn = asyncio.create_subprocess_exec

        async def hang(*_command, **pipes):
            process = await spawn(sys.executable, "-c", "import time; time.sleep(30)", **pipes)
            spawned.set_result(process)
            return process

        with patch("asyncio.create_subprocess_exec", hang):
            call = asyncio.create_task(self.call())
            process = await spawned
            call.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await call
        self.assertEqual(process.returncode, -9)
        self.assertEqual(self.saved_call()["failure"]["category"], "transport")
