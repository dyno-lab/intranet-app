import unittest
from html.parser import HTMLParser
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader, select_autoescape


class _PostForms(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms = {}
        self.fields = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and attrs.get("method", "").lower() == "post":
            self.fields = []
            self.forms.setdefault(attrs.get("action", ""), []).append(self.fields)
        if tag == "input" and self.fields is not None and attrs.get("name") == "csrf_token":
            self.fields.append((attrs.get("type"), attrs.get("value")))

    def handle_endtag(self, tag):
        if tag == "form":
            self.fields = None


class AuthFormTests(unittest.TestCase):
    templates = Environment(loader=FileSystemLoader("app/templates"), autoescape=select_autoescape(["html"]))

    def render_forms(self, template, current_user):
        request = SimpleNamespace(
            url=SimpleNamespace(path="/ui/"),
            url_for=lambda name, path: "/static/" + path,
            session={"logout_csrf_token": "logout-test"},
        )
        html = self.templates.get_template(template).render(
            request=request, current_user=current_user, csrf_token="form-test",
            cp=SimpleNamespace(role="user", label="Programa", programs=[]),
        )
        return _PostForms(html).forms

    def test_local_login_includes_hidden_token(self):
        forms = self.render_forms("auth/login.html", None)
        self.assertEqual(forms[""], [[("hidden", "form-test")]])

    def test_every_logout_form_uses_the_dedicated_session_token(self):
        user = SimpleNamespace(username="prueba", role="user")
        # Faro home includes both navigation menus and its own sign-out card.
        for template, count in (
            ("ui/home.html", 3),
            ("portal/home.html", 1),
            ("portal/access_denied.html", 1),
            ("automation/index.html", 1),
            ("community/_base.html", 1),
            ("community/entry.html", 1),
        ):
            with self.subTest(template=template):
                forms = self.render_forms(template, None if template == "portal/access_denied.html" else user)
                self.assertEqual(forms["/logout"], [[("hidden", "logout-test")]] * count)
