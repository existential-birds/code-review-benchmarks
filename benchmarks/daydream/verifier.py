"""Pass the host's record of the review process to Harbor's separate verifier."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from harbor.verifier.verifier import Verifier

from benchmarks.pi.verifier import PiJudgeVerifier

HOST_RECEIPT = '/tmp/daydream-host-receipt.json'


def host_receipt(trial_dir: Path) -> Path:
    """The trial's receipt, copied from the trial it rescores when Harbor regrades one."""
    receipt, config = trial_dir / 'daydream-receipt.json', trial_dir / 'config.json'
    if not receipt.exists() and config.exists():
        source = (json.loads(config.read_text()).get('source_trial') or {}).get('path')
        if source:
            shutil.copyfile(Path(source) / receipt.name, receipt)
    return receipt


class CompletedReviewVerifier(Verifier):
    """Verify only after the host saw Daydream exit successfully."""

    async def verify(self):
        # The reviewer can write the verifier's log mount, so discard any reward
        # there before checking the receipt.
        self.trial_paths.reward_json_path.unlink(missing_ok=True)
        self.trial_paths.reward_text_path.unlink(missing_ok=True)
        if (self.environment.environment_dir.resolve() != self.task.paths.tests_dir.resolve()
                or self.environment.is_path_mounted('/logs/agent', self.trial_paths.agent_dir)
                or self.environment.is_path_mounted('/logs/artifacts',
                    self.trial_paths.artifacts_dir / 'logs/artifacts')):
            raise RuntimeError('Daydream completion requires a separate verifier environment')
        receipt_path = host_receipt(self.trial_paths.trial_dir)
        receipt = json.loads(receipt_path.read_text())
        if (receipt.get('status') != 'succeeded'
                or type(receipt.get('return_code')) is not int or receipt['return_code'] != 0):
            raise RuntimeError('Daydream host invocation did not finish successfully')
        await self.environment.upload_file(receipt_path, HOST_RECEIPT)
        return await super().verify()


class DaydreamVerifier(CompletedReviewVerifier, PiJudgeVerifier):
    """The same check, then the Pi judge's login, for benchmarks this suite's judge scores."""
