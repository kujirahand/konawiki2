#!/usr/bin/env python3
"""2026-12 定期セキュリティチェック (#31) の HTTP 回帰テスト。

python3 tests/security202612_http.py で実行。

検証内容:
  1. edit&removetag / edit&inserttag に CSRF トークン (edit_token) が必須
     (GET・トークンなし POST ではタグを変更できず、正規フォーム経由では可能)
  2. edit&update / edit&api_write のセッション fallback に edit_token が必須
     (login_auth_hash 経由と、user/pw を直接送る認証経由は従来どおり可能)
  3. renamepage_ex プレビューが管理キーをフォームに埋め込まない
     (POST フォーム + セッション保持、確認実行まで通る)
  4. #ref の外部 URL が属性から脱出できない (保存型 XSS)
  5. #mailqform の送信に edit_token が必須
  6. freeze / タグ検索の placeholder 化後も従来動作が壊れていない

PHP (mbstring / SQLite) が必要。設定・DB・キャッシュは全て
一時ディレクトリ内で作成する。
"""
import http.cookiejar
import pathlib
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

ADMIN_KEY = "adm'in-202612"  # 引用符入り: プレビューのエスケープ漏れ検出も兼ねる
CSRF_ERROR_HINT = "ページを戻って"


class Security202612HTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        repo = pathlib.Path(__file__).resolve().parents[1]
        cls.tmp = tempfile.TemporaryDirectory(prefix="konawiki2-sec202612-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = pathlib.Path(cls.tmp.name)
        shutil.copy(repo / "index.php", cls.root)
        shutil.copy(repo / "go.php", cls.root)
        shutil.copytree(repo / "kona-engine", cls.root / "kona-engine",
                        ignore=shutil.ignore_patterns("*.zip", "__pycache__"))
        shutil.copytree(repo / "skin", cls.root / "skin")
        for name in ("data", "cache", "attach"):
            (cls.root / name).mkdir()
        config = (repo / "data/template-konawiki.ini.php").read_text() + """
$private['debug'] = TRUE;
$private['admin.key'] = "adm'in-202612";
$private['authusers'] = ['review' => 'review-pass'];
$private['users_perm'] = ['review' => ['read' => TRUE, 'write' => TRUE]];
$public['tag.link.visible'] = TRUE;
"""
        (cls.root / "data/konawiki.ini.php").write_text(config)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.base = "http://127.0.0.1:%d/index.php" % port
        log = tempfile.TemporaryFile()
        cls.addClassCleanup(log.close)
        cls.server = subprocess.Popen(
            ["php", "-S", "127.0.0.1:%d" % port, "-t", str(cls.root)],
            stdout=log, stderr=log)
        cls.addClassCleanup(cls.stop_server)
        for _ in range(100):
            try:
                cls.get(cls.client(), "FrontPage")
                break
            except (OSError, urllib.error.URLError):
                time.sleep(0.05)
        else:
            raise RuntimeError("PHP server did not start")

    @classmethod
    def stop_server(cls):
        cls.server.terminate()
        cls.server.wait(timeout=5)

    @staticmethod
    def client():
        return urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    @classmethod
    def get(cls, client, query):
        try:
            return client.open(cls.base + "?" + query, timeout=5).read().decode()
        except urllib.error.HTTPError as e:
            return e.read().decode()

    @classmethod
    def post(cls, client, fields):
        try:
            return client.open(cls.base, urllib.parse.urlencode(fields).encode(),
                               timeout=5).read().decode()
        except urllib.error.HTTPError as e:
            return e.read().decode()

    @staticmethod
    def hidden(html, name):
        m = re.search(
            r"name=['\"]%s['\"][^>]*value=['\"]([^'\"]*)['\"]" % re.escape(name), html)
        if m is None:
            m = re.search(
                r"value=['\"]([^'\"]*)['\"][^>]*name=['\"]%s['\"]" % re.escape(name), html)
        return m.group(1) if m else None

    def token(self, html):
        t = self.hidden(html, "edit_token")
        self.assertIsNotNone(t, "edit_token がフォームにない")
        self.assertRegex(t, r"^[0-9a-f]{64}$")
        return t

    def db(self, kind=""):
        return sqlite3.connect(self.root / ("data/konawiki%s.db" % kind))

    def page(self, name, body, tags=()):
        with self.db() as db:
            pid = db.execute(
                "INSERT INTO logs(name,body,private,ctime,mtime) VALUES(?,?,0,1,1)",
                (name, body)).lastrowid
            for t in tags:
                db.execute("INSERT INTO tags(log_id,tag) VALUES(?,?)", (pid, t))
        return pid

    def page_body(self, name):
        with self.db() as db:
            row = db.execute("SELECT body FROM logs WHERE name=?", (name,)).fetchone()
        return row[0] if row else None

    def page_tags(self, pid):
        with self.db() as db:
            return [r[0] for r in db.execute(
                "SELECT tag FROM tags WHERE log_id=? ORDER BY tag", (pid,))]

    def login(self):
        c = self.client()
        t = self.token(self.get(c, "FrontPage&login"))
        self.post(c, dict(page="FrontPage", action="login", user="review",
                          pw="review-pass", edit_token=t))
        self.assertIn("review", self.get(c, "FrontPage"))
        return c

    def setUp(self):
        self.admin = self.login()
        self.anon = self.client()

    # ---- 1. removetag / inserttag CSRF ----
    def test_tag_csrf(self):
        pid = self.page("TagSec", "body", tags=["victimtag"])
        # GET では削除できない (トップレベル遷移でも SameSite=Lax は防がない)
        self.get(self.admin, "TagSec&edit&removetag&log_id=%d&tag=victimtag" % pid)
        self.assertEqual(["victimtag"], self.page_tags(pid))
        # トークンなし POST でも削除できない
        self.post(self.admin, dict(page="TagSec", action="edit", stat="removetag",
                                   log_id=pid, tag="victimtag"))
        self.assertEqual(["victimtag"], self.page_tags(pid))
        # 誤トークンでも削除できない
        self.post(self.admin, dict(page="TagSec", action="edit", stat="removetag",
                                   log_id=pid, tag="victimtag",
                                   edit_token="0" * 64))
        self.assertEqual(["victimtag"], self.page_tags(pid))
        # 正規のタグ一覧フォーム (削除フォーム) 経由では削除できる
        html = self.get(self.admin, "TagSec")
        token = self.token(html)
        self.post(self.admin, dict(page="TagSec", action="edit", stat="removetag",
                                   log_id=pid, tag="victimtag", edit_token=token))
        self.assertEqual([], self.page_tags(pid))
        # inserttag: GET・トークンなし POST では追加できない
        self.get(self.admin, "TagSec&edit&inserttag&log_id=%d&tag=evil" % pid)
        self.assertEqual([], self.page_tags(pid))
        self.post(self.admin, dict(page="TagSec", action="edit", stat="inserttag",
                                   log_id=pid, tag="evil"))
        self.assertEqual([], self.page_tags(pid))
        # 追加フォーム経由 (トークン付き POST) では追加できる
        html = self.get(self.admin, "TagSec")
        token = self.token(html)
        self.post(self.admin, dict(page="TagSec", action="edit", stat="inserttag",
                                   log_id=pid, tag="goodtag", edit_token=token))
        self.assertEqual(["goodtag"], self.page_tags(pid))

    # ---- 2. edit update / api_write のセッション fallback ----
    def test_edit_fallback_requires_token(self):
        self.page("EditSec", "original")
        # セッションのみ (login_auth_hash なし・トークンなし) では書けない
        self.post(self.admin, dict(page="EditSec", action="edit", stat="update",
                                   body="PWNED-UPDATE", tag="", hash=""))
        self.assertEqual("original", self.page_body("EditSec"))
        res = self.post(self.admin, dict(page="EditSec", action="edit",
                                         stat="api__write", body="PWNED-API",
                                         tag="", hash=""))
        self.assertFalse(res.startswith("ok"), res[:100])
        self.assertEqual("original", self.page_body("EditSec"))
        # 編集画面を開く (トークンゲート経由)
        gate = self.get(self.admin, "EditSec&edit")
        m = re.search(r"edit_token=([0-9a-f]{64})", gate)
        self.assertIsNotNone(m, "編集ゲートに edit_token リンクがない")
        editor = self.get(self.admin, "EditSec&edit&edit_token=" + m.group(1))
        auth_hash = self.hidden(editor, "login_auth_hash")
        self.assertIsNotNone(auth_hash)
        form_hash = self.hidden(editor, "hash")
        token = self.token(editor)
        # login_auth_hash 経由 (従来のフォーム保存) は従来どおり可能
        self.post(self.admin, dict(page="EditSec", action="edit", stat="update",
                                   body="via-hash", tag="", hash=form_hash,
                                   login_auth_hash=auth_hash))
        self.assertEqual("via-hash", self.page_body("EditSec"))
        # セッション + edit_token 経由でも保存できる
        self.post(self.admin, dict(page="EditSec", action="edit", stat="update",
                                   body="via-token", tag="", hash="",
                                   edit_token=token))
        self.assertEqual("via-token", self.page_body("EditSec"))
        # user/pw を直接送る認証経由 (パスワードを知っている場合) も可能
        fresh = self.client()
        self.post(fresh, dict(page="EditSec", action="edit", stat="update",
                              body="via-credentials", tag="", hash="",
                              user="review", pw="review-pass"))
        self.assertEqual("via-credentials", self.page_body("EditSec"))

    # ---- 3. renamepage_ex プレビュー ----
    def test_renamepage_ex_preview(self):
        self.page("OldSec1", "x")
        gate = self.get(self.admin, "FrontPage&edit&command")
        m = re.search(r"edit_token=([0-9a-f]{64})", gate)
        self.assertIsNotNone(m)
        gtok = m.group(1)
        res = self.post(self.admin, dict(
            page="FrontPage", action="edit", stat="command",
            command_mode="renamepage_ex_preview", oldname="OldSec*",
            newname="NewSec", admin=ADMIN_KEY, edit_token=gtok))
        # 管理キーがプレビュー HTML のどこにも現れない
        self.assertNotIn(ADMIN_KEY, res)
        self.assertNotIn("adm", res.split("変更対象")[1].split("</table>")[0]
                         if "変更対象" in res else "")
        # 確認フォームは POST で、管理キーの hidden フィールドを持たない
        form = re.search(r"<form[^>]*>", res)
        self.assertIsNotNone(form, "確認フォームがない")
        self.assertRegex(form.group(0), r"method=['\"]?post", )
        self.assertIsNone(self.hidden(res, "admin"))
        token = self.token(res)
        # 確認実行 (管理キーなし) で実際にリネームされる
        self.post(self.admin, dict(
            page="FrontPage", action="edit", stat="command",
            command_mode="renamepage_ex", oldname="OldSec*",
            newname="NewSec", edit_token=token))
        self.assertIsNone(self.page_body("OldSec1"))
        self.assertEqual("x", self.page_body("NewSec1"))

    # ---- 4. #ref XSS ----
    def test_ref_url_escape(self):
        self.page("RefSec1", "#ref(http://example.com/x' onclick='alert`1`)")
        html = self.get(self.anon, "RefSec1")
        self.assertNotIn("onclick='alert", html)
        self.assertNotIn('onclick="alert', html)
        self.page("RefSec2", "#ref(http://example.com/x.jpg' onerror='alert`2`' a='.jpg)")
        html = self.get(self.anon, "RefSec2")
        self.assertNotIn("onerror='alert", html)
        self.assertNotIn('onerror="alert', html)
        # 通常の外部画像は従来どおり表示される
        self.page("RefSec3", "#ref(http://example.com/pic.jpg)")
        html = self.get(self.anon, "RefSec3")
        self.assertIn("src='http://example.com/pic.jpg'", html)

    # ---- 5. #mailqform CSRF ----
    def test_mailqform_requires_token(self):
        self.page("MailSec", "#mailqform(to@example.com,Subj,Name)")
        html = self.get(self.anon, "MailSec")
        pid = self.hidden(html, "pid")
        self.assertIsNotNone(pid)
        base = dict(page="MailSec", pid=pid, mailqform_mode="go", mfi1="attacker")
        res = self.post(self.anon, base)
        self.assertNotIn("Success to send!", res)
        res = self.post(self.anon, dict(base, edit_token="0" * 64))
        self.assertNotIn("Success to send!", res)
        token = self.token(html)
        res = self.post(self.anon, dict(base, edit_token=token))
        self.assertIn("Success to send!", res)

    # ---- 6. freeze / タグ検索 (placeholder 化の回帰確認) ----
    def test_freeze_and_tag_search(self):
        pid = self.page("FreezeSec", "body", tags=["findme"])
        self.post(self.admin, dict(page="FreezeSec", action="freeze",
                                   **{"pass": ADMIN_KEY}))
        with self.db() as db:
            frozen = db.execute("SELECT freeze FROM logs WHERE id=?",
                                (pid,)).fetchone()[0]
        self.assertEqual(1, frozen)
        self.post(self.admin, dict(page="FreezeSec", action="freeze",
                                   **{"pass": ADMIN_KEY}))
        with self.db() as db:
            frozen = db.execute("SELECT freeze FROM logs WHERE id=?",
                                (pid,)).fetchone()[0]
        self.assertEqual(0, frozen)
        # タグ検索 (search&tag / search&exec) でタグ付きページが見つかる
        html = self.get(self.anon, "findme&search&tag")
        self.assertIn("FreezeSec", html)
        gate = self.get(self.anon, "FrontPage&search")
        res = self.post(self.anon, dict(page="FrontPage", action="search",
                                        stat="exec", keyword="findme",
                                        dm1="", dm2="", name="草花", title="草花"))
        self.assertIn("FreezeSec", res)


if __name__ == "__main__":
    unittest.main(verbosity=2)
