import unittest
import urllib.request

import confluence_export as ce

REF = "00000000-0000-4000-8000-000000000001"


class FakeClient(ce.Client):
    def __init__(self, pages):
        self.pages = pages

    def get_json(self, path):
        return self.pages[path]


class TestGetAll(unittest.TestCase):
    def test_follows_next_until_absent(self):
        client = FakeClient(
            {
                "/a": {"results": [1], "_links": {"next": "/b"}},
                "/b": {"results": [2], "_links": {}},
            }
        )
        self.assertEqual(client.get_all("/a"), [1, 2])

    def test_fetches_replies_of_replies(self):
        children = "/wiki/api/v2/inline-comments/{}/children?body-format=markdown"
        client = FakeClient(
            {
                children.format(1): {"results": [{"id": 2}]},
                children.format(2): {"results": [{"id": 3}]},
                children.format(3): {"results": []},
            }
        )
        tree = ce.fetch_comment_tree(client, "inline-comments", {"id": 1})
        self.assertEqual(tree["replies"][0]["replies"][0]["id"], 3)


class TestRewrite(unittest.TestCase):
    def rewrite(self, body, names=("a b.png",)):
        return ce.rewrite_export_view(body, "42", set(names))

    def test_marker_token_follows_commented_text(self):
        out = self.rewrite(
            f'x <span class="inline-comment-marker" data-ref="{REF}">t<span>u</span></span> y'
        )
        self.assertIn("tu" + ce.marker_token(REF) + " y", out)

    def test_page_attachment_image_points_to_local_file(self):
        out = self.rewrite(
            '<img src="https://h/wiki/download/attachments/42/a%20b.png?api=v2">'
        )
        self.assertIn('src="attachments/a b.png"', out)

    def test_keeps_text_that_looks_like_markup_escaped(self):
        out = self.rewrite("<pre>a &lt;b&gt;</pre>")
        self.assertIn("a &lt;b&gt;", out)


class TestRedirect(unittest.TestCase):
    def redirect(self, newurl):
        req = urllib.request.Request(
            "https://api.example.com/file", headers={"Authorization": "Basic x"}
        )
        handler = ce.SameHostAuthRedirectHandler()
        new = handler.redirect_request(req, None, 302, "Found", {}, newurl)
        return new.get_header("Authorization")

    def test_drops_authorization_on_another_host(self):
        self.assertIsNone(self.redirect("https://media.example.com/binary"))


class TestSafeFilename(unittest.TestCase):
    def test_rejects_names_escaping_the_directory(self):
        for name in ("../x", "a/b", "..", ""):
            with self.assertRaises(SystemExit):
                ce.safe_filename(name)


if __name__ == "__main__":
    unittest.main()
