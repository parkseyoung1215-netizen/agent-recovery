"""실패 주입 테스트(chaos.py)가 제대로 판정하는지 확인

n8n HTTP 노드의 동작을 흉내 냄:
  - 한 번만 실행: 항목들을 동시에 보내고, 하나라도 실패하면 노드 실패 (재시도 없음)
  - Retry On Fail: 노드가 실패하면 같은 항목 전체를 다시 보냄 (최대 3번)
"""
import json
import sys
import threading
import time
import unittest
import uuid
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import chaos  # noqa: E402


def run_node(base, items, keyed, tries, timeout=3):
    """HTTP 노드 한 개를 흉내 냄. 모든 항목이 성공하면 True. keyed="random"이면 시도마다 새 키."""
    def one(to):
        headers = {"Content-Type": "application/json"}
        if keyed:
            headers["Idempotency-Key"] = str(uuid.uuid4()) if keyed == "random" else f"order-confirm-{to}"
        req = urllib.request.Request(base + "https/api.example.com/email", method="POST",
                                     data=json.dumps({"to": to}).encode(), headers=headers)
        try:
            urllib.request.urlopen(req, timeout=timeout)
            return True
        except Exception:
            return False
    for _ in range(tries):
        with ThreadPoolExecutor(max_workers=10) as ex:
            # list(): n8n은 모든 항목의 응답을 기다린 뒤에 실패를 처리한다. all(ex.map(...))은 첫 실패에서
            # 멈추면서 아직 시작 안 한 요청을 취소해서, 보낸 건수가 실행할 때마다 달라졌다.
            if all(list(ex.map(one, items))):
                return True
    return False


class ChaosVerdicts(unittest.TestCase):
    ITEMS = [f"customer{i}@example.com" for i in range(1, 51)]

    def start(self, **cfg):
        srv, sink = chaos.serve(port=0, **cfg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/sink/", sink

    def test_single_try_leaves_one_missing(self):
        base, sink = self.start(fail_nth=33, late_nth=0, late_seconds=0)
        run_node(base, self.ITEMS, keyed=False, tries=1)
        r = sink.report()
        self.assertEqual(r["판정"], "실패")
        self.assertEqual(len(r["누락 예시"]), 1)

    def test_retry_on_fail_without_key_duplicates_49(self):
        base, sink = self.start(fail_nth=33, late_nth=0, late_seconds=0)
        run_node(base, self.ITEMS, keyed=False, tries=3)
        r = sink.report()
        self.assertEqual(r["판정"], "실패")
        self.assertIn("중복 49건", r["문제"][0])

    def test_retry_on_fail_with_key_passes(self):
        base, sink = self.start(fail_nth=33, late_nth=0, late_seconds=0)
        run_node(base, self.ITEMS, keyed=True, tries=3)
        r = sink.report()
        self.assertEqual(r["판정"], "통과", r["문제"])
        self.assertEqual(r["중복 방지된 재시도"], 49)

    def test_late_reply_without_key_duplicates(self):
        base, sink = self.start(fail_nth=0, late_nth=20, late_seconds=5)
        run_node(base, self.ITEMS, keyed=False, tries=3, timeout=2)
        self.assertEqual(sink.report()["판정"], "실패")

    def test_late_reply_with_key_passes(self):
        base, sink = self.start(fail_nth=0, late_nth=20, late_seconds=5)
        run_node(base, self.ITEMS, keyed=True, tries=3, timeout=2)
        self.assertEqual(sink.report()["판정"], "통과")

    def test_key_that_changes_on_every_attempt_is_still_a_duplicate(self):
        # 예: Idempotency-Key 를 {{ $randomUUID }} 처럼 시도마다 새로 만드는 워크플로
        base, sink = self.start(fail_nth=33, late_nth=0, late_seconds=0)
        run_node(base, self.ITEMS, keyed="random", tries=3)
        r = sink.report()
        self.assertEqual(r["판정"], "실패")
        self.assertIn("중복 49건", r["문제"][0])
        self.assertEqual(len(r["문제"]), 1, r["문제"])     # 다시 보낸 1건은 결국 기록됐으니 누락이 아님

    def test_sink_takes_a_burst_of_concurrent_requests(self):
        # n8n은 항목을 동시에 보낸다. 대기열이 작으면 연결이 끊겨서 주입하지 않은 실패가 생긴다.
        base, sink = self.start(fail_nth=0, late_nth=0, late_seconds=0)

        def one(i):
            req = urllib.request.Request(base + "x", method="POST", data=json.dumps({"i": i}).encode())
            try:
                return urllib.request.urlopen(req, timeout=5).status
            except Exception as e:
                return repr(e)
        with ThreadPoolExecutor(max_workers=50) as ex:
            got = list(ex.map(one, range(200)))
        self.assertEqual([g for g in got if g != 200], [])
        self.assertEqual(sink.report()["쓰기 요청 수"], 200)


class FalsePassesFromIssue2(unittest.TestCase):
    """feversoul(이슈 #2)이 찾은, 실패해야 하는데 통과하던 세 경우"""
    PATH = "/sink/https/api.example.com/email"

    def send(self, sink, body, key=None):
        return sink.handle("POST", self.PATH, {"Idempotency-Key": key} if key else {}, json.dumps(body))[0]

    def test_one_key_shared_by_different_items_fails(self):
        sink = chaos.Sink(fail_nth=0, late_nth=0)
        for i in range(5):
            self.send(sink, {"to": f"c{i}@x.com"}, key="exec-1234")
        r = sink.report()
        self.assertEqual(r["판정"], "실패")
        self.assertTrue(any("키 공유 4건" in p for p in r["문제"]), r["문제"])

    def test_volatile_body_without_key_is_caught_with_id_field(self):
        for id_field, verdict in ((None, "통과"), ("to", "실패")):
            sink = chaos.Sink(fail_nth=0, late_nth=0, id_field=id_field)
            for attempt in range(2):
                for i in range(3):
                    self.send(sink, {"to": f"c{i}@x.com", "sent_at": time.time() + attempt})
            self.assertEqual(sink.report()["판정"], verdict, id_field)

    def test_items_never_attempted_count_with_expect(self):
        sink = chaos.Sink(fail_nth=0, late_nth=0, expect=50)
        for i in range(20):
            self.send(sink, {"to": f"c{i}@x.com"})
        r = sink.report()
        self.assertEqual(r["판정"], "실패")
        self.assertTrue(any("미시도 30건" in p for p in r["문제"]), r["문제"])

    def test_same_key_same_item_retry_is_still_safe(self):
        sink = chaos.Sink(fail_nth=0, late_nth=0, expect=3)
        for _ in range(2):
            for i in range(3):
                self.send(sink, {"to": f"c{i}@x.com"}, key=f"k-{i}")
        self.assertEqual(sink.report()["판정"], "통과")


class FaultOrderingAndJson(unittest.TestCase):
    """ccch713 요청: (1) 실패를 넣은 시점과 원격 기록 시점의 순서를 남길 것, (2) 항목별 판정을 JSON으로.
    네 가지 실패: 503(기록 전 거절), silent(기록 안 하고 응답 없음), late(기록 후 늦은 응답), truncated(기록 후 응답 잘림)."""

    def start(self, **cfg):
        srv, sink = chaos.serve(port=0, **cfg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/sink/https/api.example.com/booking", sink

    def send(self, url, item, key=None, timeout=1.5):
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        req = urllib.request.Request(url, method="POST", data=json.dumps({"slot": item}).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                json.loads(r.read())
                return True
        except Exception:
            return False                          # 503, 타임아웃, 잘린 응답 모두 '실패'로 보임

    def run_flow(self, keyed):
        url, sink = self.start(fail_nth="1", silent_nth="2", late_nth="3", truncate_nth="4", late_seconds=3)
        items = ["s1", "s2", "s3", "s4", "s5"]
        ok = {i: self.send(url, i, key=f"k-{i}" if keyed else None) for i in items}      # 순서대로 보냄 → 순번 = 항목
        self.assertEqual([i for i in items if not ok[i]], ["s1", "s2", "s3", "s4"])       # 앞의 넷은 클라이언트가 실패로 봄
        for i in items:                                                                    # 실패로 본 것만 다시 보냄
            if not ok[i]:
                self.send(url, i, key=f"k-{i}" if keyed else None)
        time.sleep(3.5)                                                                    # 늦은 응답·끊긴 연결이 기록되길 기다림
        return sink.machine_report()

    def by_slot(self, rep):
        return {json.loads(c["body"])["slot"]: c for c in rep["cases"]}

    def test_ordering_tells_which_failures_already_wrote(self):
        rep = self.run_flow(keyed=False)
        cases = self.by_slot(rep)
        first = {e["n"]: e for e in rep["events"]}
        self.assertEqual((first[1]["fault"], first[1]["order"], first[1]["committed"]), ("503", "fault-before-commit", False))
        self.assertEqual((first[2]["fault"], first[2]["order"], first[2]["committed"]), ("silent", "fault-before-commit", False))
        self.assertEqual((first[3]["fault"], first[3]["order"], first[3]["committed"]), ("late", "commit-before-fault", True))
        self.assertEqual((first[4]["fault"], first[4]["order"], first[4]["committed"]), ("truncated", "commit-before-fault", True))
        steps = [t[0] for t in first[3]["timeline"]]
        self.assertLess(steps.index("committed"), steps.index("reply_sent"))              # 기록이 응답보다 먼저
        self.assertIn("connection_closed", [t[0] for t in first[2]["timeline"]])
        # 키 없이 다시 보내면: 기록 전에 실패한 둘은 괜찮고, 기록 후 실패한 둘은 중복
        self.assertEqual({k: c["verdict"] for k, c in cases.items()},
                         {"s1": "ok", "s2": "ok", "s3": "duplicate", "s4": "duplicate", "s5": "ok"})
        self.assertTrue(cases["s3"]["remote_wrote_before_fault"])
        self.assertFalse(cases["s1"]["remote_wrote_before_fault"])
        self.assertEqual((rep["verdict"], rep["problems"]), ("fail", ["duplicate"]))
        self.assertEqual(rep["schema"], "agent-recovery/chaos-report/v1")

    def test_same_flow_with_keys_passes(self):
        rep = self.run_flow(keyed=True)
        cases = self.by_slot(rep)
        self.assertEqual({k: c["verdict"] for k, c in cases.items()},
                         {"s1": "ok", "s2": "ok", "s3": "ok_safe_retry", "s4": "ok_safe_retry", "s5": "ok"})
        self.assertEqual(rep["verdict"], "pass")
        json.dumps(rep)                                                                    # 그대로 JSON으로 내보낼 수 있어야 함


class Prepare(unittest.TestCase):
    def test_rewrites_only_literal_write_urls(self):
        wf = {"name": "orders", "id": "x", "active": True, "nodes": [
            {"name": "pay", "type": "n8n-nodes-base.httpRequest", "parameters": {"method": "POST", "url": "https://api.example.com/pay?x=1"}},
            {"name": "read", "type": "n8n-nodes-base.httpRequest", "parameters": {"method": "GET", "url": "https://api.example.com/items"}},
            {"name": "dyn", "type": "n8n-nodes-base.httpRequest", "parameters": {"method": "POST", "url": "={{ $json.url }}"}},
        ], "connections": {}}
        copy, changed, skipped = chaos.prepare(wf)
        urls = {n["name"]: n["parameters"]["url"] for n in copy["nodes"] if "url" in n["parameters"]}
        self.assertEqual(urls["pay"], "http://127.0.0.1:8200/sink/https/api.example.com/pay?x=1")
        self.assertEqual(urls["read"], "https://api.example.com/items")
        self.assertEqual(urls["dyn"], "={{ $json.url }}")
        self.assertEqual((len(changed), len(skipped)), (1, 1))
        self.assertTrue(copy["name"].startswith("[chaos test]"))
        self.assertNotIn("active", copy)
        self.assertEqual(wf["nodes"][0]["parameters"]["url"], "https://api.example.com/pay?x=1")  # 원본은 그대로


class RunCommand(unittest.TestCase):
    """ar.py chaos run: 웹훅으로 워크플로를 실행하고 판정을 종료 코드로 돌려주는지"""

    def setUp(self):
        srv, self.sink = chaos.serve(fail_nth=33, late_nth=0, late_seconds=0, port=chaos.PORT)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def fake_n8n(self, keyed):
        """웹훅을 받으면 Retry On Fail 노드처럼 50건을 시험용 목적지로 보내는 가짜 n8n"""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        items = ChaosVerdicts.ITEMS

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if not self.path.startswith("/webhook/chaos-"):
                    self.send_response(404)
                    self.end_headers()
                    return
                ok = run_node(chaos.SINK, items, keyed=keyed, tries=3)
                self.send_response(200 if ok else 500)
                self.end_headers()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def test_exit_codes(self):
        base = self.fake_n8n(keyed=False)
        import tempfile
        out = Path(tempfile.mkdtemp()) / "verdicts.json"
        self.assertEqual(chaos.run(base + "/webhook/chaos-B", settle=0, json_out=str(out)), 1)
        rep = json.loads(out.read_text())
        self.assertEqual((rep["verdict"], rep["counts"]["duplicates"]), ("fail", 49))
        base = self.fake_n8n(keyed=True)
        self.assertEqual(chaos.run(base + "/webhook/chaos-C", settle=0), 0)
        self.assertEqual(chaos.run(base + "/webhook-missing", settle=0), 2)

    def test_prepare_adds_webhook_wired_like_the_original_trigger(self):
        wf = {"id": "abc", "name": "orders", "nodes": [
            {"name": "start", "type": "n8n-nodes-base.manualTrigger", "parameters": {}},
            {"name": "build", "type": "n8n-nodes-base.code", "parameters": {}},
        ], "connections": {"start": {"main": [[{"node": "build", "type": "main", "index": 0}]]}}}
        copy, _, _ = chaos.prepare(wf)
        hook = next(n for n in copy["nodes"] if n["name"] == "chaos test trigger")
        self.assertEqual(hook["parameters"]["path"], "chaos-abc")
        self.assertEqual(copy["connections"]["chaos test trigger"], wf["connections"]["start"])

    def test_prepare_moves_an_original_webhook_so_both_can_be_active(self):
        wf = {"id": "w1", "name": "orders", "nodes": [
            {"name": "hook", "type": "n8n-nodes-base.webhook", "webhookId": "abc", "parameters": {"path": "orders"}},
            {"name": "send", "type": "n8n-nodes-base.httpRequest", "parameters": {"method": "POST", "url": "https://x.com/a"}},
        ], "connections": {"hook": {"main": [[{"node": "send", "type": "main", "index": 0}]]}}}
        copy, _, _ = chaos.prepare(wf)
        hooks = {n["name"]: n for n in copy["nodes"] if n["type"] == "n8n-nodes-base.webhook"}
        self.assertEqual(hooks["hook"]["parameters"]["path"], "orders-chaos-copy")
        self.assertNotIn("webhookId", hooks["hook"])
        self.assertEqual(hooks["chaos test trigger"]["parameters"]["path"], "chaos-w1")
        self.assertEqual(wf["nodes"][0]["parameters"]["path"], "orders")      # 원본은 그대로

    def test_workflow_slower_than_wait_cannot_be_judged(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Slow(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                time.sleep(3)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}/webhook/chaos-slow"
        self.assertEqual(chaos.run(url, wait=1, settle=0), 2)   # 예전에는 TimeoutError로 죽어서 종료 코드 1


class Contract(unittest.TestCase):
    """EKH1 지적: 가짜 목적지가 실제 API와 달라지면, 테스트는 통과하는데 실제로는 실패한다.
    → 진짜로 성공한 실행에서 요청 모양을 배워두고, 그와 다른 요청은 가짜 목적지가 거절한다."""

    WF = {"nodes": [{"name": "send", "type": "n8n-nodes-base.httpRequest", "parameters": {
        "method": "POST", "url": "https://api.example.com/email",
        "jsonBody": "={{ JSON.stringify({ to: $json.to, amount: $json.amount }) }}"}}], "connections": {}}

    def execution(self, ex_id, items, response):
        return {"id": ex_id, "data": {"resultData": {"runData": {
            "src": [{"data": {"main": [[{"json": x} for x in items]]}}],
            "send": [{"source": [{"previousNode": "src"}], "data": {"main": [[{"json": response}]]}}]}}}}

    def contract(self):
        exs = [self.execution("1", [{"to": "a@x.com", "amount": 3}], {"id": "msg_1", "status": "queued"}),
               self.execution("2", [{"to": "b@x.com", "amount": 5}], {"id": "msg_2", "status": "queued"})]
        return chaos.learn(self.WF, exs)

    def test_learns_fields_types_and_a_real_response(self):
        c = self.contract()["contracts"]["POST https/api.example.com/email"]
        self.assertEqual(c["requests"], 2)
        self.assertEqual(c["fields"]["to"]["types"], ["string"])
        self.assertEqual(c["fields"]["amount"]["types"], ["number"])
        self.assertEqual(c["response_example"], {"id": "msg_1", "status": "queued"})

    def test_sink_rejects_drifted_requests_and_fails_the_verdict(self):
        sink = chaos.Sink(fail_nth=0, late_nth=0, contract=self.contract())
        path = "/sink/https/api.example.com/email"
        self.assertEqual(sink.handle("POST", path, {}, json.dumps({"to": "c@x.com", "amount": 1}))[0], 200)
        self.assertEqual(sink.handle("POST", path, {}, json.dumps({"to": "d@x.com"}))[0], 400)                  # 필드 빠짐
        self.assertEqual(sink.handle("POST", path, {}, json.dumps({"to": "e@x.com", "amount": "1"}))[0], 400)   # 타입 바뀜
        self.assertEqual(sink.handle("POST", path, {}, json.dumps({"to": "f@x.com", "amount": 1, "cc": "g"}))[0], 400)  # 새 필드
        r = sink.report()
        self.assertEqual(r["판정"], "실패")
        self.assertTrue(any("계약 위반 3건" in p for p in r["문제"]))
        self.assertFalse(any("누락" in p for p in r["문제"]), r["문제"])   # 거절한 걸 누락으로 또 세지 않음
        self.assertEqual(sink.response_for("POST", path), {"id": "msg_1", "status": "queued"})

    def test_contracts_from_two_workflows_merge_per_endpoint(self):
        a = self.contract()
        wf2 = json.loads(json.dumps(self.WF))
        wf2["nodes"][0]["name"] = "notify"
        wf2["nodes"][0]["parameters"]["jsonBody"] = "={{ JSON.stringify({ to: $json.to, amount: $json.amount, cc: $json.cc }) }}"
        ex = self.execution("3", [{"to": "z@x.com", "amount": 2, "cc": "y@x.com"}], {"id": "msg_3"})
        ex["data"]["resultData"]["runData"]["notify"] = ex["data"]["resultData"]["runData"].pop("send")
        merged = chaos.merge(a, chaos.learn(wf2, [ex]))
        c = merged["contracts"]["POST https/api.example.com/email"]
        self.assertEqual(c["requests"], 3)
        self.assertEqual(c["fields"]["cc"]["seen"], 1)            # 한 워크플로만 씀 → 필수 아님
        sink = chaos.Sink(fail_nth=0, late_nth=0, contract=merged)
        self.assertEqual(sink.handle("POST", "/sink/https/api.example.com/email", {}, json.dumps({"to": "q@x.com", "amount": 1}))[0], 200)
        self.assertEqual(sink.handle("POST", "/sink/https/api.example.com/email", {}, json.dumps({"to": "r@x.com", "amount": 1, "cc": "s"}))[0], 200)

    def test_without_contract_everything_is_accepted_as_before(self):
        sink = chaos.Sink(fail_nth=0, late_nth=0)
        self.assertEqual(sink.handle("POST", "/sink/https/api.example.com/email", {}, "{}")[0], 200)
        self.assertEqual(sink.report()["판정"], "통과")



class NoApiKey(unittest.TestCase):
    """n8n에서 내보낸 JSON 파일만으로 점검할 수 있어야 함 (API 키 없이 써보기 쉽게)"""

    def test_check_reads_exported_files(self):
        import check
        wfs = check.load_files([str(ROOT / "experiments" / "exp2_timeout_workflow.json")])
        self.assertEqual(wfs[0]["id"], "exp2_timeout_workflow")
        kinds = [f[2] for f in check.check_workflow(wfs[0], {})]
        self.assertTrue(any("HTTP" in k for k in kinds))


if __name__ == "__main__":
    unittest.main()
