"""Exercise the real synthetic Flask API against a native encrypted vault.

Only opaque fixture references and auth headers cross HTTP. The Swift worker
generates and seals its test-only sample itself; this harness never receives it.
"""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
import uuid

from flask import request
from werkzeug.serving import WSGIRequestHandler, make_server
from tests.test_speaker_profiles import SpeakerProfilesTest
from live.speaker_profiles import SourceWithdrawal


def main(executable):
    fixture = SpeakerProfilesTest()
    fixture.setUp()

    def new_fixture_id():
        return str(uuid.uuid4()).upper()

    try:
        app = fixture.qa.app
        pending_withdrawal = set()
        pending_restart = set()

        def change_authority_during_activation():
            if not request.path.endswith("/receipt"):
                return None
            obj = request.get_json(silent=True) or {}
            sample = request.path.split("/")[-2]
            if obj.get("outcome") == "activated" and sample in pending_restart:
                pending_restart.remove(sample)
                fixture.wb.boot_id = "reopened-" + uuid.uuid4().hex
            if obj.get("outcome") == "activated" and sample in pending_withdrawal:
                pending_withdrawal.remove(sample)
                # The consent owner withdraws before the host receipt reaches
                # the server transaction, unlike a synthetic successful receipt.
                fixture.controller.remove_source(
                    fixture.owner, sample, SourceWithdrawal(expected_sample_version=obj["sample_version"])
                )
            return None

        # The unit harness already initialized its private fixture through a
        # test client, so append the test-only callback before admitting HTTP.
        app.before_request_funcs.setdefault(None, []).append(change_authority_during_activation)

        class QuietFixtureRequests(WSGIRequestHandler):
            def log_request(self, *args, **kwargs):
                pass

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietFixtureRequests)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="vera-speaker-vault-wire-") as temporary:
                vault = Path(temporary) / "vault"
                vault.mkdir(mode=0o700)
                fixed = {
                    "port": server.server_port, "root": str(vault),
                    "agent": fixture.qa.agent["Authorization"].removeprefix("Bearer "),
                    "vaultToken": fixture.vault_headers["X-Vera-Speaker-Vault-Token"],
                    "project": new_fixture_id(), "owner": new_fixture_id(),
                    "domain": new_fixture_id(), "model": new_fixture_id(),
                }
                refs, _, _ = fixture.qa._archived_named_fixture()
                first, second = fixture.enroll(
                    fixture.entry(refs[0], selected=True), fixture.entry(refs[2], selected=True)
                )["results"]

                def launch(row, state, *, create=False, remove=False, verify=False, reject=False, wrong=False):
                    command = {
                        **fixed, "profile": row["profile_id"], "sample": row["sample_id"],
                        "sampleVersion": row["sample_version"] if not remove else row["sample_version"] + 1,
                        "physicalVersion": row["sample_version"], "create": create, "verify": verify,
                        "operation": "remove" if remove else "store",
                    }
                    if wrong:
                        command["vaultToken"] = fixture.qa.speech["X-ZSJH-Speech-Token"]
                    result = subprocess.run(
                        [executable], input=json.dumps(command), stdout=subprocess.PIPE,
                        text=True, timeout=15, check=False,
                    )
                    assert result.returncode == (4 if reject else 0), (result.returncode, result.stdout)
                    assert result.stdout.strip() == state, result.stdout

                # A generic existing ASR credential must not open the vault.
                launch(first, "unavailable", create=True, reject=True, wrong=True)
                assert not list(vault.iterdir()), "failed claim touched local storage"
                pending_restart.add(first["sample_id"])
                launch(first, "stale", create=True, reject=True)
                assert fixture.lookup(first)["state"] == "prepared"
                committed = list(vault.rglob("*.vsc"))
                assert len(committed) == 1 and committed[0].stat().st_size == 156
                existing = committed[0].stat().st_ino
                launch(first, "active", verify=True)
                assert fixture.lookup(first)["state"] == "active"
                assert committed[0].stat().st_ino == existing, "reconciliation must not rewrite ciphertext"
                pending_withdrawal.add(second["sample_id"])
                launch(second, "stale", reject=True)
                assert fixture.lookup(second)["state"] == "cleanup_pending"
                assert len(list(vault.rglob("*.vsc"))) == 2, "late receipt shouldn't hide local cleanup"
                launch(second, "removed", remove=True)
                assert fixture.lookup(second)["state"] == "removed"
                assert fixture.lookup(first)["state"] == "active"
                assert list(vault.rglob("*.vsc")) == committed
                fixture.controller.remove_source(fixture.owner, first["sample_id"],
                                                 SourceWithdrawal(expected_sample_version=first["sample_version"]))
                launch(first, "removed", remove=True)
                assert fixture.lookup(first)["state"] == "removed"
                assert not list(vault.rglob("*.vsc")), "ciphertext must be gone before receipt"
                assert len(list(vault.rglob("*.receipt"))) == 2, "native reconciliation tombstones retained"
                print("PASS: synthetic Flask vault claim and durable AES-GCM file; new boot fenced old activation, "
                      "reopen reconciled without rewriting, withdrawal fenced late activation, and targeted cleanup "
                      "completed without key access.")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main(sys.argv[1])
