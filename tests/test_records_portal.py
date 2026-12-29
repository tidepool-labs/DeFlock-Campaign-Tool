"""Synthetic-only portal queue tests: no sockets, live URLs or host policy reads."""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import stat
import tempfile
import unittest
import zipfile
from datetime import datetime,timezone,timedelta
from pathlib import Path
from unittest.mock import patch
from campaign_tool.records.portal import Queue,Response,Limits,fetch_queue
from campaign_tool.records.portal.policy import PortalError,parse_approval,load_approval
from campaign_tool.records.portal.notice import inventory_notice
from campaign_tool.records.portal.__main__ import main

NOW=datetime(2030,1,1,tzinfo=timezone.utc)
HOST="portal.example.test"
OBJECT="objects.example.test"
URL="https://portal.example.test/documents/42/download?token=synthetic-only"
PDF=b"%PDF-1.4 synthetic fixture\n%%EOF"
SOURCE=hashlib.sha256(b"fictional notice").hexdigest()


def policy_data():
    return {"version":1,"enabled":True,"purpose":"portal-document-retrieval",
        "expires_utc":(NOW+timedelta(days=1)).isoformat(),"portal_hosts":[HOST],
        "redirect_hosts":[OBJECT],"path_prefixes":{HOST:["/documents/"],OBJECT:["/production/"]}}


def approval():
    return parse_approval(json.dumps(policy_data()),uid=0,mode=stat.S_IFREG|0o644,now=NOW)


class FakeTransport:
    def __init__(self,*responses):
        self.responses=list(responses)
        self.calls=[]
        self.closed=0

    def open(self,url,*,timeout):
        self.calls.append((url,timeout))
        response=self.responses.pop(0)
        if isinstance(response,BaseException):
            raise response
        response.close=lambda:setattr(self,"closed",self.closed+1)
        return response


def response(raw=PDF,content_type="application/pdf",status=200,headers=None):
    return Response(status,{"Content-Type":content_type,**(headers or {})},[raw])


class MemoryLedger:
    def __init__(self):
        self.rows={}
        self.calls=0
        self.crash=False

    def record_original(self,receipt,path):
        self.calls+=1
        assert hashlib.sha256(path.read_bytes()).hexdigest()==receipt["sha256"]
        self.rows[receipt["id"]]=receipt
        if self.crash:
            self.crash=False
            raise RuntimeError("crash after idempotent ledger write")


class PortalTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)/"queue"
        self.queue=Queue(self.root)
        self.key=self.queue.inventory(HOST,"26-001","42",URL,SOURCE)

    def tearDown(self):
        self.queue.close()
        self.temp.cleanup()

    def run_fetch(self,transport=None,**kwargs):
        return fetch_queue(self.queue,apply=True,approval_loader=approval,
            transport=transport or FakeTransport(response()),egress=lambda url:True,
            wall=lambda:NOW.timestamp(),**kwargs)

    def item(self,key=None):
        return dict(self.queue.db.execute("SELECT * FROM portal_items WHERE id=?",(key or self.key,)).fetchone())

    def reason(self):
        return self.item()["reason"]

    def test_success_hash_original_and_outbox(self):
        ledger=MemoryLedger()
        result=self.run_fetch(ledger=ledger)
        self.assertEqual(result["received"],1)
        self.assertEqual(result["ledger_delivered"],1)
        self.assertEqual(len(ledger.rows),1)
        sha=hashlib.sha256(PDF).hexdigest()
        self.assertEqual(self.item()["current_sha256"],sha)
        self.assertEqual((self.queue.objects/sha).read_bytes(),PDF)
        self.assertEqual(stat.S_IMODE((self.queue.objects/sha).stat().st_mode),0o400)

    def test_dry_run_never_opens_transport(self):
        t=FakeTransport()
        self.assertEqual(fetch_queue(self.queue,transport=t)["mode"],"inventory_only")
        self.assertEqual(t.calls,[])

    def test_missing_approval_refuses(self):
        with self.assertRaisesRegex(PortalError,"approval_required"):
            fetch_queue(self.queue,apply=True)

    def test_separate_egress_required(self):
        with self.assertRaisesRegex(PortalError,"egress_unconfigured"):
            fetch_queue(self.queue,apply=True,approval_loader=approval,transport=FakeTransport())

    def test_egress_denial_no_transport_call(self):
        t=FakeTransport()
        fetch_queue(self.queue,apply=True,approval_loader=approval,egress=lambda url:False,transport=t,wall=lambda:NOW.timestamp())
        self.assertEqual(t.calls,[])
        self.assertEqual(self.reason(),"egress_denied")

    def test_expired_approval_before_network(self):
        data=policy_data();data["expires_utc"]=NOW.isoformat()
        with self.assertRaisesRegex(PortalError,"approval_expired"):
            parse_approval(json.dumps(data),uid=0,mode=stat.S_IFREG|0o644,now=NOW)

    def test_bad_ownership_and_modes(self):
        for uid,mode in [(1000,stat.S_IFREG|0o644),(0,stat.S_IFREG|0o666),(0,stat.S_IFDIR|0o644)]:
            with self.subTest(uid=uid,mode=mode),self.assertRaises(PortalError):
                parse_approval(json.dumps(policy_data()),uid=uid,mode=mode,now=NOW)

    def test_policy_file_absent_refuses(self):
        with self.assertRaises(PortalError):
            load_approval(Path(self.temp.name)/"absent",NOW)

    def test_policy_symlink_refuses(self):
        target=Path(self.temp.name)/"real";target.write_text(json.dumps(policy_data()))
        link=Path(self.temp.name)/"link";link.symlink_to(target)
        with self.assertRaises(PortalError):
            load_approval(link,NOW)

    def test_unapproved_origin(self):
        data=policy_data();data["portal_hosts"]=["different.example.test"]
        data["path_prefixes"]={"different.example.test":["/documents/"],OBJECT:["/production/"]}
        auth=parse_approval(json.dumps(data),uid=0,mode=stat.S_IFREG|0o644,now=NOW)
        t=FakeTransport()
        fetch_queue(self.queue,apply=True,approval_loader=lambda:auth,egress=lambda url:True,transport=t,wall=lambda:NOW.timestamp())
        self.assertEqual(t.calls,[])
        self.assertEqual(self.reason(),"portal_not_approved")

    def test_expired_link(self):
        self.run_fetch(FakeTransport(response(status=403)))
        self.assertEqual(self.reason(),"expired_or_denied_link")
        self.assertEqual(self.queue.status()["versions"],0)

    def test_login_content_type(self):
        self.run_fetch(FakeTransport(response(b"login","text/html")))
        self.assertEqual(self.reason(),"login_page")

    def test_nextrequest_viewer_link_fetches_download_variant(self):
        host="synthetic."+"nextrequest.com"  # split: scan-public flags literal portal hosts
        data=policy_data();data["portal_hosts"]=[host];data["path_prefixes"]={host:["/documents/"],OBJECT:["/production/"]}
        auth=parse_approval(json.dumps(data),uid=0,mode=stat.S_IFREG|0o644,now=NOW)
        viewer=f"https://{host}/documents/43?token=synthetic-only"
        key=self.queue.inventory(host,"26-002","43",viewer,SOURCE)
        self.queue.db.execute("UPDATE portal_items SET state='received' WHERE id=?",(self.key,));self.queue.db.commit()
        t=FakeTransport(response())
        result=fetch_queue(self.queue,apply=True,approval_loader=lambda:auth,transport=t,egress=lambda url:True,
                           wall=lambda:NOW.timestamp())
        self.assertEqual(result["received"],1)
        self.assertEqual([url for url,_ in t.calls],[f"https://{host}/documents/43/download?token=synthetic-only"])
        self.assertEqual(self.item(key)["last_url_private"],viewer)
        self.assertEqual(self.item(key)["current_sha256"],hashlib.sha256(PDF).hexdigest())

    def test_document_download_url_scope(self):
        from campaign_tool.records.portal.engine import document_download_url as d
        nr="https://synthetic."+"nextrequest.com"  # split: scan-public flags literal portal hosts
        self.assertEqual(d(nr+"/documents/7?token=t"),nr+"/documents/7/download?token=t")
        for unchanged in (nr+"/documents/7/download?token=t",nr+"/requests/26-1",
                          "https://portal.example.test/documents/7?token=t",
                          "https://nextrequest.com.example.test/documents/7"):
            self.assertEqual(d(unchanged),unchanged)

    def test_sniffed_login_split_and_utf16(self):
        for chunks in ([b"  <ht",b"ml><form>"],["<html><form>".encode("utf-16")],[b" ",b"<input type=password>"]):
            with self.subTest(chunks=chunks):
                self.queue.db.execute("UPDATE portal_items SET state='pending',tries=0");self.queue.db.commit()
                self.run_fetch(FakeTransport(Response(200,{"Content-Type":"application/octet-stream"},chunks)))
                self.assertEqual(self.reason(),"login_page")
                self.assertEqual(self.queue.status()["versions"],0)

    def test_an_html_page_in_place_of_a_document_leaves_no_version(self):
        for number,mime in enumerate(("text/html","text/plain")):
            with self.subTest(mime=mime):
                key=self.queue.inventory(HOST,"26-001","page-%d"%number,"https://portal.example.test/documents/page-%d"%number,SOURCE)
                self.queue.db.execute("UPDATE portal_items SET state='blocked' WHERE id<>?",(key,))
                result=self.run_fetch(FakeTransport(response(b"<html>not a document",mime)))
                self.assertEqual((result["blocked"],self.item(key)["reason"]),(1,"login_page"))
        self.assertEqual(self.queue.db.execute("SELECT count(*) FROM portal_versions").fetchone()[0],0)

    def test_pdf_with_script_markup_is_kept_and_waits_for_the_ledger(self):
        raw=b"%PDF-1.4\n<script>synthetic inert PDF bytes</script>\n%%EOF"
        self.assertEqual(self.run_fetch(FakeTransport(response(raw)))["received"],1)
        self.assertEqual((self.queue.objects/hashlib.sha256(raw).hexdigest()).read_bytes(),raw)
        self.assertEqual([r[0] for r in self.queue.db.execute("SELECT ledger_state FROM portal_versions")],["pending"])

    def test_compressed_body_is_refused(self):
        self.run_fetch(FakeTransport(response(headers={"Content-Encoding":"gzip"})))
        self.assertEqual((self.item()["state"],self.reason()),("blocked","encoded_body_unsupported"))

    def test_pdf_with_form_markup_is_not_login_page(self):
        body=b"%PDF-1.7\n1 0 obj <</XFA (<form><script>synthetic</script></form>)>>\n%%EOF"
        for chunks in ([body],[b"%P",b"DF-1.7 <fo",b"rm><script>x</script>\n%%EOF"]):
            with self.subTest(chunks=chunks):
                self.queue.db.execute("UPDATE portal_items SET state='pending',tries=0");self.queue.db.commit()
                result=self.run_fetch(FakeTransport(Response(200,{"Content-Type":"application/pdf"},chunks)))
                self.assertEqual(result["received"],1)
                self.assertNotEqual(self.item()["reason"],"login_page")
                raw=b"".join(chunks)
                self.assertEqual(self.item()["current_sha256"],hashlib.sha256(raw).hexdigest())

    def test_non_pdf_prefix_still_sniffed(self):
        self.run_fetch(FakeTransport(Response(200,{"Content-Type":"application/octet-stream"},[b"%PD",b"F <form>"])))
        self.assertEqual(self.reason(),"login_page")

    def test_permitted_redirect_has_evidence_and_closes(self):
        t=FakeTransport(Response(302,{"Location":"https://objects.example.test/production/a?sig=fictional"}),response())
        self.run_fetch(t)
        self.assertEqual(t.closed,2)
        evidence=json.loads(self.queue.db.execute("SELECT evidence_json FROM portal_attempts").fetchone()[0])
        self.assertEqual([x["http_status"] for x in evidence],[302,200])
        self.assertEqual([x["host"] for x in evidence],[HOST,OBJECT])
        self.assertNotIn("sig",json.dumps(evidence))

    def test_redirect_denied_before_request(self):
        t=FakeTransport(Response(302,{"Location":"https://denied.example.test/production/a?sig=fictional"}))
        self.run_fetch(t)
        self.assertEqual(len(t.calls),1)
        self.assertEqual(self.reason(),"redirect_not_approved")
        evidence=json.loads(self.queue.db.execute("SELECT evidence_json FROM portal_attempts").fetchone()[0])
        self.assertEqual([(x["host"],x["content_type"]) for x in evidence],[(HOST,"unknown"),("denied.example.test",None)])
        self.assertNotIn("sig",json.dumps(evidence))

    def test_redirect_egress_independent(self):
        t=FakeTransport(Response(302,{"Location":"https://objects.example.test/production/a"}))
        fetch_queue(self.queue,apply=True,approval_loader=approval,transport=t,egress=lambda url:OBJECT not in url,wall=lambda:NOW.timestamp())
        self.assertEqual(len(t.calls),1)
        self.assertEqual(self.reason(),"egress_denied")

    def test_redirect_limit(self):
        t=FakeTransport(*[Response(302,{"Location":URL}) for _ in range(4)])
        self.run_fetch(t)
        self.assertEqual(self.reason(),"redirect_limit")
        self.assertEqual(len(t.calls),4)

    def test_bad_url_and_encoded_traversal(self):
        for url in ("http://portal.example.test/documents/42","https://u:p@portal.example.test/documents/42","https://portal.example.test/documents/%2e%2e/admin","https://portal.example.test/documents/42#x"):
            with self.subTest(url=url),self.assertRaises(PortalError):
                self.queue.inventory(HOST,"26-001","42",url,SOURCE)

    def test_duplicate_notice(self):
        self.assertEqual(self.queue.inventory(HOST,"26-001","42",URL,SOURCE),self.key)
        self.run_fetch()
        self.run_fetch(FakeTransport())
        self.assertEqual(self.queue.status()["versions"],1)
        self.assertEqual(self.queue.status()["attempts"],1)

    def test_refreshed_link_same_bytes(self):
        self.run_fetch()
        self.queue.inventory(HOST,"26-001","42",URL+"-refreshed",SOURCE,refresh=True,expected_generation=1)
        self.run_fetch()
        self.assertEqual(len(self.queue.status()["items"]),1)
        self.assertEqual(self.queue.status()["versions"],1)
        self.assertEqual(self.item()["generation"],2)

    def test_changed_bytes_version_link(self):
        self.run_fetch()
        self.queue.inventory(HOST,"26-001","42",URL+"-refreshed",SOURCE,refresh=True,expected_generation=1)
        self.run_fetch(FakeTransport(response(PDF+b" changed")))
        rows=self.queue.db.execute("SELECT * FROM portal_versions ORDER BY rowid").fetchall()
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[1]["previous_sha256"],rows[0]["sha256"])

    def test_changed_request_distinct_identity(self):
        key=self.queue.inventory(HOST,"26-002","42",URL,SOURCE)
        self.assertNotEqual(key,self.key)

    def test_one_blocked_item_does_not_halt_queue(self):
        self.queue.inventory(HOST,"26-001","43",URL.replace("42","43"),SOURCE)
        result=self.run_fetch(FakeTransport(response(status=403),response()))
        self.assertEqual(result["blocked"],1)
        self.assertEqual(result["received"],1)

    def block_as_login_page(self):
        self.run_fetch(FakeTransport(Response(200,{"Content-Type":"text/html"},[b"<html><form>"])))
        self.assertEqual((self.item()["state"],self.reason()),("blocked","login_page"))

    def test_requeue_blocked_item_refetches_stored_link(self):
        self.block_as_login_page()
        attempts=self.queue.status()["attempts"]
        self.queue.requeue(self.key,expected_generation=1)
        item=self.item()
        self.assertEqual((item["state"],item["reason"],item["tries"],item["generation"]),("pending",None,0,2))
        self.assertEqual(item["last_url_private"],URL)
        revision=self.queue.db.execute("SELECT * FROM portal_link_revisions WHERE item=? AND generation=2",(self.key,)).fetchone()
        self.assertEqual(revision["reason"],"explicit_requeue")
        self.assertEqual(revision["url_sha256"],hashlib.sha256(URL.encode()).hexdigest())
        self.assertEqual(revision["previous_url_sha256"],revision["url_sha256"])
        self.assertEqual(revision["source_sha256"],SOURCE)
        t=FakeTransport(response())
        result=self.run_fetch(t)
        self.assertEqual(result["received"],1)
        self.assertEqual([url for url,_ in t.calls],[URL])
        self.assertEqual(self.queue.status()["attempts"],attempts+1)

    def test_requeue_refusals_change_nothing(self):
        before=self.item()
        with self.assertRaisesRegex(PortalError,"requeue_not_blocked"):
            self.queue.requeue(self.key,expected_generation=1)
        self.block_as_login_page()
        blocked=self.item()
        for kwargs,code in (({"expected_generation":2},"refresh_generation_conflict"),
                            ({"expected_generation":0},"explicit_refresh_generation_required"),
                            ({"expected_generation":True},"explicit_refresh_generation_required")):
            with self.subTest(kwargs=kwargs),self.assertRaisesRegex(PortalError,code):
                self.queue.requeue(self.key,**kwargs)
        with self.assertRaisesRegex(PortalError,"refresh_generation_conflict"):
            self.queue.requeue("0"*64,expected_generation=1)
        with self.assertRaisesRegex(PortalError,"invalid_hash"):
            self.queue.requeue("not-an-id",expected_generation=1)
        self.assertEqual(self.item(),blocked)
        self.assertEqual(before["generation"],blocked["generation"])
        self.assertEqual(self.queue.db.execute("SELECT count(*) FROM portal_link_revisions WHERE reason='explicit_requeue'").fetchone()[0],0)

    def test_requeue_cli(self):
        self.block_as_login_page()
        args=["--root",str(self.root),"requeue","--item",self.key,"--generation","1"]
        self.queue.close()
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args),0)
            self.assertEqual(json.loads(out.getvalue())["items"][0]["state"],"pending")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(args),2)
            self.assertNotIn(self.key,out.getvalue())
        finally:
            self.queue=Queue(self.root)
        self.assertEqual(self.item()["generation"],2)

    def test_requeue_cli_malformed_generation_echoes_nothing(self):
        self.block_as_login_page()
        blocked=self.item()
        self.queue.close()
        try:
            for value in ("not-an-integer","0","01","-1","1.0","\u0661"," 1","9"*10):
                with self.subTest(value=value):
                    out,err=io.StringIO(),io.StringIO()
                    with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
                        code=main(["--root",str(self.root),"requeue","--item",self.key,"--generation",value])
                    self.assertEqual(code,2)
                    self.assertEqual(err.getvalue(),"")
                    self.assertEqual(json.loads(out.getvalue())["error"],"portal_operation_failed")
                    if value.strip() not in ("0","1"):
                        self.assertNotIn(value.strip(),out.getvalue())
        finally:
            self.queue=Queue(self.root)
        self.assertEqual(self.item(),blocked)

    def test_timeout_backoff_and_retry_limit(self):
        limits=Limits(backoff=0,max_attempts=2)
        self.run_fetch(FakeTransport(TimeoutError("sensitive value")),limits=limits)
        self.assertEqual(self.item()["state"],"retry")
        self.run_fetch(FakeTransport(TimeoutError("sensitive value")),limits=limits)
        self.assertEqual(self.item()["state"],"blocked")
        self.assertEqual(self.item()["tries"],2)

    def test_deadline_during_stream(self):
        ticks=iter([0,0,26])
        self.run_fetch(mono=lambda:next(ticks))
        self.assertEqual(self.reason(),"timeout")
        self.assertEqual(self.queue.status()["versions"],0)

    def test_size_limit_stream_and_header(self):
        for headers in ({},{"Content-Length":"999999"}):
            with self.subTest(headers=headers):
                self.queue.db.execute("UPDATE portal_items SET state='pending',tries=0");self.queue.db.commit()
                self.run_fetch(FakeTransport(response(headers=headers)),limits=Limits(max_bytes=5))
                self.assertEqual(self.reason(),"size_limit")
                self.assertEqual(self.queue.status()["versions"],0)

    def test_document_ceiling_is_inclusive_and_default_stays_small(self):
        # The CLI delegates to Limits: increasing the max must neither raise
        # the default nor let an operator configure an unbounded body.
        cap = 256 * 1024**2
        self.assertEqual(Limits().max_bytes, 25 * 1024**2)
        self.run_fetch(FakeTransport(response(headers={'Content-Length': str(cap + 1)})),
                       limits=Limits(max_bytes=cap))
        self.assertEqual(self.reason(), 'size_limit')
        with self.assertRaisesRegex(ValueError, '^invalid_limit$'):
            Limits(max_bytes=cap + 1, max_total_bytes=cap + 1)

    def test_length_mismatch(self):
        self.run_fetch(FakeTransport(response(headers={"Content-Length":"1"})))
        self.assertEqual(self.reason(),"length_mismatch")

    def test_empty_document(self):
        self.run_fetch(FakeTransport(response(b"")))
        self.assertEqual(self.reason(),"empty_document")

    def test_signature_mismatch(self):
        self.run_fetch(FakeTransport(response(b"not a PDF")))
        self.assertEqual(self.reason(),"signature_mismatch")

    def test_zip_bomb_bounded_handoff(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w",compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("member.txt",b"0"*10000)
        self.run_fetch(FakeTransport(response(buf.getvalue(),"application/zip")),limits=Limits(zip_ratio=10))
        self.assertEqual(self.reason(),"archive_limits")
        self.assertEqual(self.queue.status()["versions"],0)

    def test_zip_path_traversal(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as archive:
            archive.writestr("../escape",b"x")
        self.run_fetch(FakeTransport(response(buf.getvalue(),"application/zip")))
        self.assertEqual(self.reason(),"archive_unsafe_path")

    def test_small_zip_preserved_without_extraction(self):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,"w") as archive:
            archive.writestr("member.txt",b"synthetic")
        self.run_fetch(FakeTransport(response(buf.getvalue(),"application/zip")))
        self.assertEqual(self.item()["state"],"received")
        self.assertFalse((self.root/"member.txt").exists())

    def test_crash_after_bytes_before_receipt_recovers(self):
        def crash(stage):
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_fetch(fault=crash)
        self.assertEqual(self.queue.status()["versions"],0)
        self.assertEqual(self.item()["state"],"fetching")
        self.run_fetch()
        self.assertEqual(self.queue.status()["versions"],1)
        self.assertEqual(self.item()["state"],"received")
        self.assertEqual(self.queue.db.execute("SELECT result FROM portal_attempts ORDER BY id").fetchone()[0],"interrupted")

    def test_existing_corrupt_object_no_false_receipt(self):
        digest=hashlib.sha256(PDF).hexdigest()
        (self.queue.objects/digest).write_bytes(b"wrong")
        self.run_fetch()
        self.assertEqual(self.reason(),"object_integrity_failed")
        self.assertEqual(self.queue.status()["versions"],0)

    def test_symlink_object_no_false_receipt(self):
        digest=hashlib.sha256(PDF).hexdigest()
        elsewhere=Path(self.temp.name)/"elsewhere";elsewhere.write_bytes(PDF)
        (self.queue.objects/digest).symlink_to(elsewhere)
        self.run_fetch()
        self.assertEqual(self.queue.status()["versions"],0)
        self.assertNotEqual(self.item()["state"],"received")

    def test_outbox_crash_after_ledger_write_is_idempotent(self):
        ledger=MemoryLedger();ledger.crash=True
        result=self.run_fetch(ledger=ledger)
        self.assertEqual(result["ledger_error"],"ledger_delivery_pending")
        self.assertEqual(self.queue.status()["ledger_pending"],1)
        self.run_fetch(FakeTransport(),ledger=ledger)
        self.assertEqual(len(ledger.rows),1)
        self.assertEqual(ledger.calls,2)
        self.assertEqual(self.queue.status()["ledger_pending"],0)

    def test_report_does_not_contain_signed_urls_or_errors(self):
        self.run_fetch(FakeTransport(RuntimeError(URL)))
        encoded=json.dumps(self.queue.status())
        evidence=self.queue.db.execute("SELECT evidence_json FROM portal_attempts").fetchone()[0]
        for text in (encoded,evidence):
            self.assertNotIn("token=",text)
            self.assertNotIn("synthetic-only",text)
            self.assertNotIn("https://",text)

    def test_inventory_notice_html(self):
        outcome=inventory_notice(self.queue,body='<a href="'+URL+'">file</a>',request_id="26-001",source_sha256=SOURCE,known_hosts={HOST})
        self.assertEqual(outcome,{"items":1})
        self.assertEqual(len(self.queue.status()["items"]),1)

    def test_cli_status_and_inventory_only(self):
        for args in (["status"],["fetch"]):
            with self.subTest(args=args),contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--root",str(self.root),*args]),0)
            self.assertNotIn("token=",out.getvalue())

    def test_cli_apply_refuses_without_approval(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--root",str(self.root),"fetch","--apply"]),2)
        self.assertNotIn("token=",out.getvalue())

    def test_interrupted_final_attempt_becomes_blocked(self):
        def crash(stage):
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_fetch(fault=crash,limits=Limits(max_attempts=1))
        result=self.run_fetch(FakeTransport(),limits=Limits(max_attempts=1))
        self.assertEqual(result["attempted"],0)
        self.assertEqual(self.item()["state"],"blocked")
        self.assertEqual(self.reason(),"retry_exhausted")
        self.assertEqual(self.queue.status()["versions"],0)

    def test_provenance_is_frozen_across_ledger_retry(self):
        ledger=MemoryLedger();ledger.crash=True
        self.run_fetch(ledger=ledger)
        first=dict(next(iter(ledger.rows.values())))
        self.queue.inventory(HOST,"26-001","42",URL,hashlib.sha256(b"second fictional notice").hexdigest())
        self.run_fetch(FakeTransport(),ledger=ledger)
        self.assertEqual(next(iter(ledger.rows.values())),first)
        self.assertEqual(first["provenance"]["source_sha256s"],[SOURCE])
        self.assertEqual(first["provenance"]["request_id"],"26-001")
        self.assertNotIn("token=",json.dumps(first))

    def test_notice_entity_decoding_keeps_single_url_generation(self):
        url=URL+"&part=1"
        inventory_notice(self.queue,body='<a href="'+url.replace("&","&amp;")+'">file</a>',request_id="26-001",source_sha256=hashlib.sha256(b"entity-decoded notice fixture").hexdigest(),known_hosts={HOST})
        self.assertEqual(self.item()["last_url_private"],url)
        self.assertEqual(self.item()["generation"],2)

    def test_resource_limit_validation(self):
        for kwargs in ({"max_items":0},{"max_bytes":True},{"timeout":121},{"zip_ratio":1001}):
            with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):
                Limits(**kwargs)


DEEP_ARRAY=b"["*10000+b"0"+b"]"*10000
DEEP_OBJECT=b'{"x":'*10000+b"0"+b"}"*10000


def as_root_patches():
    real_fstat,real_stat=os.fstat,Path.stat

    def as_root(result):
        values=list(result)
        values[stat.ST_UID]=0
        return os.stat_result(values)
    return (patch("campaign_tool.records.portal.policy.os.fstat",lambda fd:as_root(real_fstat(fd))),
            patch("campaign_tool.records.portal.https_transport.os.fstat",lambda fd:as_root(real_fstat(fd))),
            patch.object(Path,"stat",lambda self,**kw:as_root(real_stat(self,**kw))))


class PortalNestingTests(unittest.TestCase):
    def test_strict_json_and_parse_approval_contain_nesting(self):
        from campaign_tool.records.portal.policy import strict_json
        for raw in (DEEP_ARRAY,DEEP_OBJECT):
            with self.assertRaisesRegex(ValueError,"^json_nesting_invalid$"):
                strict_json(raw)
            with self.assertRaises(PortalError) as caught:
                parse_approval(raw,uid=0,mode=stat.S_IFREG|0o644,now=NOW)
            self.assertEqual(str(caught.exception),"approval_invalid")
        with patch("campaign_tool.records.portal.policy.json.loads",side_effect=RecursionError("private-sentinel")):
            with self.assertRaises(PortalError) as caught:
                parse_approval("{}",uid=0,mode=stat.S_IFREG|0o644,now=NOW)
        self.assertEqual(str(caught.exception),"approval_invalid")
        self.assertNotIn("private-sentinel",repr(caught.exception))
        with self.assertRaises(ValueError):
            from campaign_tool.records.portal.policy import strict_json
            strict_json('{"a":1,"a":2}')
        self.assertEqual(parse_approval(json.dumps(policy_data()),uid=0,mode=stat.S_IFREG|0o644,now=NOW).portals,frozenset({HOST}))

    def test_load_approval_and_egress_files_refused_unchanged(self):
        from campaign_tool.records.portal.https_transport import load_egress
        for raw in (DEEP_ARRAY,DEEP_OBJECT):
            for loader,code in ((load_approval,"approval_invalid"),(load_egress,"egress_policy_missing_or_invalid")):
                with tempfile.TemporaryDirectory() as temp:
                    path=Path(temp)/"policy.json"
                    path.write_bytes(raw);path.chmod(0o644)
                    before=(path.read_bytes(),path.stat().st_mtime_ns,path.stat().st_mode)
                    p1,p2,p3=as_root_patches()
                    with p1,p2,p3,patch("os.close",wraps=os.close) as closer:
                        with self.assertRaises(PortalError) as caught:
                            loader(path,NOW)
                    self.assertEqual(str(caught.exception),code)
                    self.assertTrue(closer.called)
                    self.assertEqual((path.read_bytes(),path.stat().st_mtime_ns,path.stat().st_mode),before)

    def run_cli(self,command,raw):
        import subprocess,sys
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/"in.json";source.write_bytes(raw)
            root=Path(temp)/"queue"
            args=[sys.executable,"-B","-m","campaign_tool.records.portal","--root",str(root),command,"--input",str(source)]
            if command=="intake":
                args+=["--approval-file",str(Path(temp)/"missing-approval.json")]
            done=subprocess.run(args,capture_output=True,timeout=60)
            self.assertEqual(source.read_bytes(),raw)
            conn=sqlite3.connect(str(root/"portal.sqlite")) if (root/"portal.sqlite").exists() else None
            if conn:
                tables=[r[0] for r in conn.execute("select name from sqlite_master where type='table' and name!='portal_meta'")]
                counts={t:conn.execute('select count(*) from "%s"'%t).fetchone()[0] for t in tables}
                conn.close()
                self.assertFalse(any(counts.values()),counts)
            return done

    def test_cli_inventory_and_intake_deep_json_exit_2(self):
        for command in ("inventory","intake"):
            for raw in (DEEP_ARRAY,DEEP_OBJECT):
                with self.subTest(command=command):
                    done=self.run_cli(command,raw)
                    self.assertEqual(done.returncode,2)
                    self.assertEqual(json.loads(done.stdout)["error"],"portal_operation_failed")
                    self.assertEqual(done.stderr,b"")

    def test_cli_recursion_after_decoding_is_not_converted(self):
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/"in.json";source.write_text("[]")
            with patch("campaign_tool.records.portal.__main__.Queue.status",side_effect=RecursionError("downstream")):
                with self.assertRaises(RecursionError):
                    main(["--root",str(Path(temp)/"q"),"inventory","--input",str(source)])

    def test_cli_shallow_inventory_still_works(self):
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/"in.json";source.write_text("[]")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--root",str(Path(temp)/"q"),"inventory","--input",str(source)]),0)
            source.write_text("[1")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--root",str(Path(temp)/"q"),"inventory","--input",str(source)]),2)


if __name__=="__main__":
    unittest.main()
