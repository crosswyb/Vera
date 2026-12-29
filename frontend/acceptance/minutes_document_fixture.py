"""Isolated owner UI, local Markdown and Obsidian contract over the Flask test client."""

from contextlib import ExitStack
from pathlib import Path
import secrets

from live.workbench_contracts import NewMeeting, Utterance
from live_api import create_app


def serve_document(root: Path, requests, reply):
    database = root / "state" / "workbench.sqlite3"
    meetings = root / "out"
    vault = root / "vaults" / "PrivateDemo"
    (vault / ".obsidian").mkdir(parents=True)
    native = secrets.token_hex(24)

    def boot(stack):
        app = create_app(database, {
            "TESTING": True,
            "WORKBENCH_ROOT": meetings,
            "WORKBENCH_SPEECH_TOKEN": native,
            "WORKBENCH_CAPABILITIES": {
                "minutes_v2": True, "model_enabled": True, "search_enabled": False,
            },
        })
        wb = app.extensions["workbench"]
        stack.callback(wb.store.close)
        stack.callback(wb.obsidian.close)
        return app.test_client(), wb

    def markdown(directory, pattern):
        # The caller cannot provide a filesystem path, including via an HTTP receipt.
        return {
            file.relative_to(directory).as_posix(): file.read_bytes().decode("utf-8")
            for file in directory.rglob(pattern)
            if file.resolve().is_relative_to(directory) and file.is_file()
        }

    with ExitStack() as stack:
        client, wb = boot(stack)
        members = wb.store.seed(fixture=True)["members"]
        owner = wb.store.authenticate(members[0]["token"])
        agent = wb.store.authenticate(members[-1]["token"])
        headers = {"Authorization": "Bearer " + members[0]["token"]}
        mid = wb.create(owner, NewMeeting(title="合成归档演练", data_scope="synthetic"))["id"]
        wb.utterance(owner, mid, Utterance(segment_id="s1", text="周五提交报告。"))
        wb.control(owner, mid, "end")
        # Seed the model's answer only. Persist and project it through the production writer.
        work = wb.summary_work(agent)
        wb.finish_summary(agent, work, {"draft": "## 结论\n- 周五提交报告。"})
        base = f"/live/v2/meetings/{mid}"
        allowed = {
            ("GET", f"{base}/minutes?section=focus"),
            ("GET", f"{base}/files/summary"),
            ("PUT", f"{base}/minutes/draft"),
            ("GET", f"{base}/exports"),
            ("POST", f"{base}/exports"),
            ("GET", "/live/v2/vaults"),
            ("GET", f"/live/v2/vaults?meeting_id={mid}"),
        }
        reply({"mid": mid, "boot": wb.boot_id})
        for request in requests:
            action = request.get("fixture")
            if action == "select-private-vault":
                # Only substitute the native chooser. The selected vault starts disabled.
                response = client.post(
                    "/live/v2/vaults/native-select",
                    headers={**headers, "X-ZSJH-Speech-Token": native},
                    json={"path": str(vault)},
                )
                if response.status_code == 200:
                    vid = response.json["vault"]["id"]
                    allowed.add(("PUT", f"/live/v2/vaults/{vid}"))
                    allowed.add(("PUT", f"{base}/vaults/{vid}/exclude"))
            elif action == "markdown":
                files = {"vault": markdown(vault, "*.md"),
                         "meeting": markdown(meetings, "03-会议纪要-正文*.md")}
                reply({"status": 200, "data": files})
                continue
            elif action == "reopen":
                # Recreate both Flask and the store. Never reseed database state on reopen.
                stack.close()
                client, wb = boot(stack)
                reply({"status": 200, "data": {"boot": wb.boot_id}})
                continue
            else:
                path, method = request["path"], request.get("method", "GET")
                if (method, path) not in allowed:
                    raise ValueError("Unexpected route for the disposable document fixture")
                response = client.open(path, method=method, headers=headers,
                                       **({"json": request["body"]} if "body" in request else {}))
            reply({"status": response.status_code, "data": response.get_json()})
