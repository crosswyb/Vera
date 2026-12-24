"""Synthetic Flask WSGI transport over stdin, no network listener, genuine selected local state/routes."""
import json
import os
from pathlib import Path
import sys
import tempfile

source = Path(os.environ.get("VERA_TEST_SOURCE", Path(__file__).resolve().parents[2])).resolve()
sys.path.insert(0, str(source))
with tempfile.TemporaryDirectory(prefix="vera-ui-contract-",dir="/tmp") as isolation:
    os.environ["VERA_WORKBENCH_STATE_DIR"] = isolation + "/state"
    os.environ["VERA_WORKBENCH_OUTPUT_ROOT"] = isolation + "/out"
    os.environ["VERA_MINUTES_V2"] = "1"
    tempfile.tempdir = isolation
    if sys.argv[1:] == ["--core"]:
        from io import BytesIO
        from tests.test_minutes_service import MinutesServiceTests
        case = MinutesServiceTests()
        try:
            case.setUp()
            case.build()  # deterministic transcript extraction with an in-process synthetic provider
            sent = case.client.post(case.base + "/references", headers=case.h,
                data={"file": (BytesIO("只供阅读器查看的合成附件片段".encode()), "合成本机材料.txt")})
            if sent.status_code != 201:
                raise RuntimeError("Could not register the synthetic reference")
            locator = case.get("/minutes?section=materials")["items"][-1]["document_locator"]
            print(json.dumps({"mid":case.mid}), flush=True)
            for line in sys.stdin:
                req=json.loads(line)
                if req.get("fixture")=="close": break
                if req.get("fixture")=="revoke":
                    response=case.client.delete(case.base+"/references/"+locator["doc_id"],headers=case.h,json={})
                else:
                    path=req["path"]; method=req.get("method","GET")
                    if not path.startswith(case.base+"/") or method not in ("GET","PUT"):
                        raise ValueError("Only this disposable meeting and owner control can be used")
                    response=case.client.open(path,method=method,headers=case.h,
                        **({"json":req["body"]} if "body" in req else {}))
                print(json.dumps({"status":response.status_code,"data":response.get_json()},ensure_ascii=False),flush=True)
        finally:
            case.doCleanups()
        sys.exit(0)
    from tests.test_obsidian_crossmeeting import CrossMeetingTests, fact
    t=CrossMeetingTests()
    try:
        t.setUp()
        t.docs["c"]["sections"]["principle"]=[fact("c",area="甲区",text="合成的变更：须先三签")]
        original=b'---\naliases: ["DemoLead"]\norganization: "Alpha"\n---\nHandwritten original.\n'
        path=t.root/'人物'/'demo.md';target=t.root/'归档'/'renamed.md'
        path.write_bytes(original)
        print(json.dumps({"vault":t.s.list(t.p)["vaults"][0]}),flush=True)
        for line in sys.stdin:
            req=json.loads(line)
            if req.get("fixture")=="close": break
            if req.get("fixture")=="move":
                path.rename(target)
                path.write_bytes(original.replace(b'Alpha',b'Beta'))
                result={"status":200,"data":{}}
            elif req.get("fixture")=="assert-retained":
                result={"status":200,"data":{"old_same":target.read_bytes()==original,"duplicate_same":path.read_bytes()==original.replace(b'Alpha',b'Beta')}}
            else:
                route=req["path"];method=req.get("method","GET")
                if not route.startswith("/live/v2/") or method not in ("GET","POST","PUT","DELETE"):
                    raise ValueError("Only this disposable Flask application can be used.")
                resp=t.c.open(route,method=method,**({"json":req['body']} if 'body' in req else {}))
                result={"status":resp.status_code,"data":resp.get_json()}
            print(json.dumps(result,ensure_ascii=False),flush=True)
    finally:
        t.doCleanups()
