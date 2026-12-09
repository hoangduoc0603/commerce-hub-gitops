#!/usr/bin/env python3
"""Test realm commerce-hub qua đúng đường người dùng đi: trang đăng ký, form đăng nhập, token endpoint. Ticket G1-08.

Chạy được trên compose (platform/compose) và trên lab (https://auth.lab.internal). Chỉ dùng thư viện chuẩn của Python.
Admin API chỉ để dọn user thử và cấp role platform-admin cho một user thử; mọi kết luận đọc từ trang hoặc token.

Biến môi trường:
  KC_URL                      URL công khai của Keycloak (compose: http://localhost:18080; lab: https://auth.lab.internal)
  KC_ADMIN_URL                URL gọi admin API (compose: như KC_URL; lab: http://localhost:8180 qua kubectl port-forward)
  KC_ADMIN_USER, KC_ADMIN_PASSWORD             admin realm master (compose), hoặc
  KC_ADMIN_CLIENT_ID, KC_ADMIN_CLIENT_SECRET   client keycloak-config-cli của realm master (lab)
  SELLER_WEB_URL              gốc của seller-web, như trong realm (redirect URI là <gốc>/auth/callback)
  SELLER_WEB_CLIENT_SECRET, CATALOG_CLIENT_SECRET
  SSL_CERT_FILE               (lab) file PEM của root CA lab, vì Python không đọc Keychain của Mac
  SLOW=1                      chạy thêm phép chờ thật: 1 phút (quick login) và 15 phút (khóa sau 5 lần sai)
  BACKCHANNEL_LISTEN=1        (compose) nghe ở cổng của SELLER_WEB_BACKCHANNEL_LOGOUT_URL để bắt logout_token Keycloak gửi

Chạy: python3 scripts/test_realm_commerce_hub.py -v
"""
import base64
import hashlib
import html
import http.cookiejar
import json
import os
import re
import secrets
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer

REALM = "commerce-hub"
KC_URL = os.environ.get("KC_URL", "http://localhost:18080").rstrip("/")
KC_ADMIN_URL = os.environ.get("KC_ADMIN_URL", KC_URL).rstrip("/")
SELLER_WEB_URL = os.environ.get("SELLER_WEB_URL", "http://localhost:3001").rstrip("/")
REDIRECT_URI = SELLER_WEB_URL + "/auth/callback"
SLOW = os.environ.get("SLOW") == "1"
BACKCHANNEL_URL = os.environ.get("SELLER_WEB_BACKCHANNEL_LOGOUT_URL", "")
BACKCHANNEL_LISTEN = os.environ.get("BACKCHANNEL_LISTEN") == "1"
OIDC = f"{KC_URL}/realms/{REALM}/protocol/openid-connect"


def env(name):
    value = os.environ.get(name)
    if not value:
        raise unittest.SkipTest(f"thiếu biến môi trường {name}")
    return value


def jwt_claims(token):
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def page_text(body):
    """Chữ hiển thị của trang (bỏ thẻ), để tìm thông báo lỗi mà không phụ thuộc cấu trúc theme."""
    body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body, flags=re.S)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body)))


class _Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = {}

    def handle_starttag(self, tag, attrs):
        if tag == "form":
            a = dict(attrs)
            self.forms[a.get("id")] = html.unescape(a.get("action", ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Response:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    @property
    def location(self):
        return self.headers.get("Location", "")

    def form(self, form_id):
        parser = _Forms()
        parser.feed(self.body)
        if form_id not in parser.forms:
            raise AssertionError(f"không thấy form {form_id}; trang: {page_text(self.body)[:400]}")
        return parser.forms[form_id]

    @property
    def text(self):
        return page_text(self.body)


class _LocalhostIsSecure(http.cookiejar.DefaultCookiePolicy):
    """Keycloak đặt cookie Secure. Trình duyệt coi http://localhost là ngữ cảnh an toàn và vẫn gửi; cookiejar thì không."""

    def return_ok_secure(self, cookie, request):
        return urllib.parse.urlparse(request.get_full_url()).hostname == "localhost" or \
            super().return_ok_secure(cookie, request)


class Browser:
    """Một trình duyệt: giữ cookie, không tự đi theo redirect để đọc được Location."""

    def __init__(self):
        jar = http.cookiejar.CookieJar(policy=_LocalhostIsSecure())
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), _NoRedirect())

    def request(self, url, data=None, headers=None):
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers=headers or {})
        try:
            with self.opener.open(req) as r:
                return Response(r.status, r.headers, r.read().decode())
        except urllib.error.HTTPError as e:
            with e:
                return Response(e.code, e.headers, e.read().decode())

    def start(self, prompt=None):
        """Mở trang của Keycloak như seller-web làm: Authorization Code + PKCE S256."""
        self.verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
        q = {"client_id": "seller-web", "response_type": "code", "scope": "openid", "redirect_uri": REDIRECT_URI,
             "state": secrets.token_urlsafe(16), "code_challenge": challenge, "code_challenge_method": "S256"}
        if prompt:
            q["prompt"] = prompt
        return self.request(f"{OIDC}/auth?{urllib.parse.urlencode(q)}")

    def register(self, email, password):
        page = self.start(prompt="create")
        assert page.status == 200, f"trang đăng ký trả {page.status}: {page.text[:300]}"
        return self.request(page.form("kc-register-form"),
                            {"email": email, "password": password, "password-confirm": password})

    def login(self, email, password):
        page = self.start()
        if page.status == 302:  # còn phiên SSO
            return page
        return self.request(page.form("kc-form-login"), {"username": email, "password": password, "credentialId": ""})

    def exchange(self, response):
        """Đổi code ở redirect về seller-web lấy token (phần server của BFF làm bước này)."""
        assert response.status == 302 and response.location.startswith(REDIRECT_URI), \
            f"không redirect về seller-web: {response.status} {response.location} {response.text[:300]}"
        code = urllib.parse.parse_qs(urllib.parse.urlparse(response.location).query)["code"][0]
        token = self.request(f"{OIDC}/token", {
            "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
            "client_id": "seller-web", "client_secret": env("SELLER_WEB_CLIENT_SECRET"),
            "code_verifier": self.verifier})
        assert token.status == 200, f"đổi code lỗi {token.status}: {token.body}"
        return json.loads(token.body)


def refresh(tokens):
    return Browser().request(f"{OIDC}/token", {
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
        "client_id": "seller-web", "client_secret": env("SELLER_WEB_CLIENT_SECRET")})


class BackchannelListener:
    """Đứng ở chỗ seller-web: nhận POST logout_token mà Keycloak gửi tới backchannel logout URL."""

    def __init__(self):
        received = self.received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                received.append(urllib.parse.parse_qs(body)["logout_token"][0])
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", urllib.parse.urlparse(BACKCHANNEL_URL).port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait_for(self, count, seconds=10):
        deadline = time.time() + seconds
        while len(self.received) < count and time.time() < deadline:
            time.sleep(0.2)
        return [jwt_claims(t) for t in self.received]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Admin:
    def __init__(self):
        if os.environ.get("KC_ADMIN_CLIENT_ID"):
            data = {"grant_type": "client_credentials", "client_id": env("KC_ADMIN_CLIENT_ID"),
                    "client_secret": env("KC_ADMIN_CLIENT_SECRET")}
        else:
            data = {"grant_type": "password", "client_id": "admin-cli", "username": env("KC_ADMIN_USER"),
                    "password": env("KC_ADMIN_PASSWORD")}
        self.data = data
        self.token()  # hỏng cấu hình admin thì dừng ngay từ đầu

    def token(self):
        """Token mới cho mỗi lần gọi: token của realm master sống vài phút, phép chờ SLOW=1 kéo dài 16 phút."""
        r = Browser().request(f"{KC_ADMIN_URL}/realms/master/protocol/openid-connect/token", self.data)
        assert r.status == 200, f"không lấy được token admin: {r.status} {r.body}"
        return json.loads(r.body)["access_token"]

    def call(self, method, path, payload=None):
        req = urllib.request.Request(f"{KC_ADMIN_URL}/admin/realms/{REALM}{path}", method=method,
                                     data=json.dumps(payload).encode() if payload is not None else None,
                                     headers={"Authorization": f"Bearer {self.token()}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            body = r.read().decode()
            return json.loads(body) if body else None

    def user_id(self, email):
        users = self.call("GET", f"/users?email={urllib.parse.quote(email)}&exact=true")
        return users[0]["id"] if users else None


def new_email(tag):
    # Domain .test (RFC 2606): không bao giờ là hộp thư thật. Tiền tố để dọn tay nếu test dừng giữa chừng.
    return f"realm-test-{tag}-{secrets.token_hex(4)}@shop.test"


PASSWORD = "Mat-khau-du-10"  # 14 ký tự


class RealmTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = Admin()
        cls.created = []

    @classmethod
    def tearDownClass(cls):
        for email in cls.created:
            uid = cls.admin.user_id(email)
            if uid:
                cls.admin.call("DELETE", f"/users/{uid}")

    def registered(self, tag):
        email = new_email(tag)
        self.created.append(email)
        r = Browser().register(email, PASSWORD)
        self.assertEqual(r.status, 302, f"đăng ký không thành công: {r.text[:400]}")
        return email

    def assertLoginOk(self, email, password=PASSWORD, msg=None):
        r = Browser().login(email, password)
        self.assertEqual(r.status, 302, msg or f"đăng nhập bị từ chối: {r.text[:300]}")
        self.assertTrue(r.location.startswith(REDIRECT_URI), r.location)

    def assertLoginRejected(self, email, password=PASSWORD, msg=None):
        r = Browser().login(email, password)
        self.assertEqual(r.status, 200, msg or f"đăng nhập lẽ ra bị từ chối: {r.status} {r.location}")
        self.assertIn("Invalid username or password", r.text)

    # --- F1.1a: đăng ký -------------------------------------------------------------------------------------------------

    def test_F1_1a_register_with_email_and_password_then_use_immediately(self):
        """Đăng ký bằng prompt=create chỉ với email và mật khẩu; redirect thẳng về seller-web, không xác minh email."""
        email = new_email("reg")
        self.created.append(email)
        browser = Browser()
        tokens = browser.exchange(browser.register(email, PASSWORD))
        access, id_token = jwt_claims(tokens["access_token"]), jwt_claims(tokens["id_token"])
        self.assertEqual(access["email"], email)
        # workspace (G1-02) lấy Account từ sub và email trong access token, kiểm aud = commerce-hub-api.
        self.assertIn("commerce-hub-api", access["aud"] if isinstance(access["aud"], list) else [access["aud"]])
        self.assertEqual(access["azp"], "seller-web")
        # Backchannel logout gửi sid; BFF cần sid trong ID token để khớp phiên (keycloak.md mục "Client OIDC").
        self.assertIn("sid", id_token)
        # Token của nhà bán không mang role nào (fullScopeAllowed=false, không scope roles).
        self.assertNotIn("realm_access", access)
        self.assertNotIn("offline_access", tokens.get("scope", ""))
        # Đăng nhập lại ở trình duyệt khác được ngay.
        self.assertLoginOk(email)

    def test_BR01_duplicate_email_differs_in_case_is_rejected_as_already_used(self):
        """AC F1.1a: đã có an@shop.vn, đăng ký AN@SHOP.VN bị từ chối với thông báo email đã được dùng."""
        email = self.registered("dup")
        r = Browser().register(email.upper(), PASSWORD)
        self.assertEqual(r.status, 200, f"đăng ký trùng lẽ ra bị từ chối: {r.location}")
        self.assertIn("already associated with an existing account", r.text)

    def test_BR01_email_field_is_type_email_so_browser_trims_spaces(self):
        """Keycloak không cắt khoảng trắng; trình duyệt cắt khoảng trắng hai đầu của <input type="email"> trước khi gửi.
        Nên "AN@shop.vn " gõ trên trang thành "AN@shop.vn" và rơi vào case trùng ở test trên."""
        page = Browser().start(prompt="create")
        field = re.search(r'<input[^>]*\bname="email"[^>]*>', page.body).group(0)
        self.assertRegex(field, r'\btype="email"')

    def test_BR01_email_with_spaces_sent_directly_never_creates_second_account(self):
        """Không qua trình duyệt (gửi thẳng form): bị từ chối, nên không có Account thứ hai cho cùng email."""
        email = self.registered("space")
        r = Browser().register(f"  {email.upper()} ", PASSWORD)
        self.assertEqual(r.status, 200, f"đăng ký có khoảng trắng lẽ ra bị từ chối: {r.location}")
        self.assertRegex(r.text, "already associated with an existing account|Invalid email address")

    def test_F1_1a_password_of_9_characters_is_rejected(self):
        email = new_email("short")
        self.created.append(email)
        r = Browser().register(email, "123456789")
        self.assertEqual(r.status, 200, f"mật khẩu 9 ký tự lẽ ra bị từ chối: {r.location}")
        self.assertIn("minimum length 10", r.text)

    def test_F1_1a_password_of_10_characters_is_accepted(self):
        email = new_email("ten")
        self.created.append(email)
        r = Browser().register(email, "1234567890")
        self.assertEqual(r.status, 302, r.text[:300])

    # --- BR-02: brute force --------------------------------------------------------------------------------------------

    def fail_spaced(self, email, times):
        """Sai mật khẩu `times` lần, mỗi lần cách > 1 s để không chạm quick login check."""
        for _ in range(times):
            self.assertLoginRejected(email, "sai-mat-khau-0")
            time.sleep(1.2)

    def test_BR02_five_consecutive_failures_lock_for_15_minutes(self):
        email = self.registered("lock5")
        self.fail_spaced(email, 4)
        self.assertLoginOk(email, msg="4 lần sai chưa được khóa")
        # Đăng nhập đúng đưa bộ đếm về 0: thêm 4 lần sai nữa vẫn chưa khóa.
        self.fail_spaced(email, 4)
        self.assertLoginOk(email, msg="bộ đếm không về 0 sau khi đăng nhập đúng")
        self.fail_spaced(email, 5)
        self.assertLoginRejected(email, msg="sau 5 lần sai, mật khẩu đúng vẫn vào được")
        if SLOW:
            time.sleep(14 * 60 - 10)
            self.assertLoginRejected(email, msg="hết khóa trước 14 phút")
            time.sleep(70)
            self.assertLoginOk(email, msg="còn khóa sau 15 phút")

    def test_BR02_two_failures_under_one_second_wait_one_minute(self):
        email = self.registered("quick")
        self.assertLoginRejected(email, "sai-mat-khau-1")
        self.assertLoginRejected(email, "sai-mat-khau-2")  # ngay sau lần trước, < 1 s
        self.assertLoginRejected(email, msg="hai lần sai < 1 s mà mật khẩu đúng vẫn vào được")
        if SLOW:
            time.sleep(50)
            self.assertLoginRejected(email, msg="hết chờ trước 1 phút")
            time.sleep(15)
            self.assertLoginOk(email, msg="vẫn phải chờ sau 1 phút")

    # --- Client service account catalog (story 110) --------------------------------------------------------------------

    def test_story110_catalog_gets_client_credentials_token_for_commerce_hub_api(self):
        r = Browser().request(f"{OIDC}/token", {"grant_type": "client_credentials", "client_id": "catalog",
                                                "client_secret": env("CATALOG_CLIENT_SECRET")})
        self.assertEqual(r.status, 200, r.body)
        body = json.loads(r.body)
        claims = jwt_claims(body["access_token"])
        self.assertEqual(claims["aud"], "commerce-hub-api")
        self.assertEqual(claims["azp"], "catalog")
        self.assertNotIn("refresh_token", body)

    def test_story110_catalog_cannot_use_password_grant(self):
        r = Browser().request(f"{OIDC}/token", {"grant_type": "password", "client_id": "catalog",
                                                "client_secret": env("CATALOG_CLIENT_SECRET"),
                                                "username": "x@shop.test", "password": PASSWORD})
        self.assertNotEqual(r.status, 200)

    # --- seller-web: chỉ Authorization Code có PKCE, redirect URI chính xác --------------------------------------------

    def test_seller_web_rejects_other_redirect_uri(self):
        q = {"client_id": "seller-web", "response_type": "code", "scope": "openid",
             "redirect_uri": SELLER_WEB_URL + "/auth/callback/../evil", "code_challenge": "x" * 43,
             "code_challenge_method": "S256"}
        r = Browser().request(f"{OIDC}/auth?{urllib.parse.urlencode(q)}")
        self.assertEqual(r.status, 400)
        self.assertIn("Invalid parameter: redirect_uri", r.text)

    def test_seller_web_requires_pkce(self):
        q = {"client_id": "seller-web", "response_type": "code", "scope": "openid", "redirect_uri": REDIRECT_URI}
        r = Browser().request(f"{OIDC}/auth?{urllib.parse.urlencode(q)}")
        # Thiếu code_challenge: Keycloak redirect về client kèm error, không hiện form đăng nhập.
        self.assertEqual(r.status, 302)
        self.assertIn("error=invalid_request", r.location)

    def test_seller_web_cannot_use_password_grant(self):
        r = Browser().request(f"{OIDC}/token", {"grant_type": "password", "client_id": "seller-web",
                                                "client_secret": env("SELLER_WEB_CLIENT_SECRET"),
                                                "username": "x@shop.test", "password": PASSWORD})
        self.assertNotEqual(r.status, 200)

    # --- F1.1b, story 14–16: đổi mật khẩu, mật khẩu tạm, đăng xuất ----------------------------------------------------

    def test_F1_1b_password_change_with_logout_sessions_logs_out_other_browser(self):
        """AC F1.1b ở phía Keycloak: đổi mật khẩu bằng kc_action=UPDATE_PASSWORD có tick logout-sessions thì phiên ở trình
        duyệt khác chết: refresh token của nó nhận invalid_grant, và (compose) seller-web nhận logout_token có sid."""
        email = new_email("chpw")
        self.created.append(email)
        first, second = Browser(), Browser()
        first.exchange(first.register(email, PASSWORD))
        other = second.exchange(second.login(email, PASSWORD))
        listener = BackchannelListener() if BACKCHANNEL_LISTEN else None
        try:
            q = {"client_id": "seller-web", "response_type": "code", "scope": "openid", "redirect_uri": REDIRECT_URI,
                 "kc_action": "UPDATE_PASSWORD", "code_challenge": "x" * 43, "code_challenge_method": "S256"}
            r = first.request(f"{OIDC}/auth?{urllib.parse.urlencode(q)}")
            self.assertIn("execution=UPDATE_PASSWORD", r.location)
            form = first.request(r.location)
            # Keycloak 26.8.2, theme gốc: ô KHÔNG tick sẵn (spec G1 ghi "chưa xác minh"). seller-web phải xử lý (G1-11).
            self.assertRegex(form.body, r'<input[^>]*id="logout-sessions"(?![^>]*checked)[^>]*>')
            done = first.request(form.form("kc-passwd-update-form"), {
                "password-new": PASSWORD + "-moi", "password-confirm": PASSWORD + "-moi", "logout-sessions": "on"})
            self.assertTrue(done.location.startswith(REDIRECT_URI), done.text[:300])
            dead = refresh(other)
            self.assertEqual(dead.status, 400, dead.body)
            self.assertEqual(json.loads(dead.body)["error"], "invalid_grant")
            if listener:
                tokens = listener.wait_for(1)
                self.assertEqual(len(tokens), 1, "seller-web không nhận được backchannel logout")
                self.assertEqual(tokens[0]["sid"], jwt_claims(other["id_token"])["sid"])
                self.assertIn("http://schemas.openid.net/event/backchannel-logout", tokens[0]["events"])
                self.assertEqual(tokens[0]["aud"], "seller-web")
        finally:
            if listener:
                listener.close()

    def test_story15_temporary_password_set_by_admin_forces_new_password(self):
        email = self.registered("temp")
        uid = self.admin.user_id(email)
        self.admin.call("PUT", f"/users/{uid}/reset-password",
                        {"type": "password", "value": "Tam-thoi-123", "temporary": True})
        browser = Browser()
        r = browser.login(email, "Tam-thoi-123")
        self.assertIn("execution=UPDATE_PASSWORD", r.location, "mật khẩu tạm không bắt đổi mật khẩu")
        self.assertLoginRejected(email, msg="mật khẩu cũ vẫn dùng được sau khi admin đặt mật khẩu tạm")

    def test_story16_logout_ends_keycloak_session_and_returns_to_seller_web(self):
        email = new_email("logout")
        self.created.append(email)
        browser = Browser()
        tokens = browser.exchange(browser.register(email, PASSWORD))
        q = {"id_token_hint": tokens["id_token"], "post_logout_redirect_uri": SELLER_WEB_URL + "/", "client_id": "seller-web"}
        r = browser.request(f"{OIDC}/logout?{urllib.parse.urlencode(q)}")
        self.assertEqual(r.status, 302, r.text[:300])
        self.assertEqual(r.location, SELLER_WEB_URL + "/")
        # Cùng trình duyệt: không còn phiên SSO, lại hiện form đăng nhập.
        self.assertEqual(browser.start().status, 200)
        self.assertEqual(refresh(tokens).status, 400)

    # --- Không có đường lấy token vòng qua browser flow ------------------------------------------------------------------

    def test_account_console_is_disabled(self):
        """Trang tài khoản của Keycloak cho đổi email (lệch workspace) và tự cài OTP mà flow không dùng."""
        q = {"client_id": "account-console", "response_type": "code", "scope": "openid",
             "redirect_uri": f"{KC_URL}/realms/{REALM}/account/", "code_challenge": "x" * 43,
             "code_challenge_method": "S256"}
        r = Browser().request(f"{OIDC}/auth?{urllib.parse.urlencode(q)}")
        self.assertNotEqual(r.status, 200, "account-console còn mở form đăng nhập")

    def test_admin_cli_password_grant_is_rejected(self):
        email = self.registered("cli")
        r = Browser().request(f"{OIDC}/token", {"grant_type": "password", "client_id": "admin-cli",
                                                "username": email, "password": PASSWORD})
        self.assertNotEqual(r.status, 200, "admin-cli cấp token bằng mật khẩu, vòng qua browser flow")

    # --- Platform Admin bắt buộc OTP ------------------------------------------------------------------------------------

    def test_platform_admin_must_set_up_otp_even_when_logging_in_through_seller_web(self):
        """Role platform-admin bắt buộc OTP ở mọi client của realm: phiên SSO tạo qua seller-web không được bỏ qua OTP."""
        email = self.registered("padmin")
        uid = self.admin.user_id(email)
        role = self.admin.call("GET", "/roles/platform-admin")
        self.admin.call("POST", f"/users/{uid}/role-mappings/realm", [role])
        browser = Browser()
        r = browser.login(email, PASSWORD)
        # Đúng mật khẩu nhưng không về seller-web: Keycloak chuyển sang bước bắt buộc cài OTP (CONFIGURE_TOTP).
        self.assertEqual(r.status, 302)
        self.assertFalse(r.location.startswith(REDIRECT_URI), f"platform-admin vào thẳng không qua OTP: {r.location}")
        setup = browser.request(r.location)
        self.assertIn("Mobile Authenticator Setup", setup.text)
        # Trình duyệt khác, cùng mật khẩu: vẫn bị chặn ở bước OTP, không có đường vòng.
        again = Browser().login(email, PASSWORD)
        self.assertIn("execution=CONFIGURE_TOTP", again.location)


if __name__ == "__main__":
    unittest.main()
