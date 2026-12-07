#!/usr/bin/env python3
"""Export one Confluence Cloud page to Markdown together with its attachments
and all of its comments: page comments and inline comments, with every reply."""

import argparse
import base64
import email.utils
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

GATEWAY = "https://api.atlassian.com/ex/confluence"
INLINE_STATUSES = ("open", "reopened", "resolved", "dangling")
MAX_RETRIES = 5
DEFAULT_RETRY_SECONDS = 5
HTTP_TIMEOUT_SECONDS = 60
AUTHOR_LABEL_LEN = 8
MARKER_TOKEN = "CXMARK"


class SameHostAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and new.host != req.host:
            new.remove_header("Authorization")
        return new


def retry_delay(retry_after):
    if retry_after is None:
        return DEFAULT_RETRY_SECONDS
    if retry_after.strip().isdigit():
        return int(retry_after)
    try:
        when = email.utils.parsedate_to_datetime(retry_after)
    except (TypeError, ValueError):
        return DEFAULT_RETRY_SECONDS
    return max(0, when.timestamp() - time.time())


class Client:
    def __init__(self, root, email, token):
        self.root = root
        credentials = base64.b64encode(f"{email}:{token}".encode()).decode()
        self.auth = "Basic " + credentials
        self.opener = urllib.request.build_opener(SameHostAuthRedirectHandler)

    def _attempt(self, request, path):
        try:
            with self.opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
                return response.read(), None
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise SystemExit(f"GET {path}: HTTP {e.code} {e.read()[:200]!r}")
            return None, retry_delay(e.headers.get("Retry-After"))

    def _open(self, path):
        request = urllib.request.Request(
            self.root + path, headers={"Authorization": self.auth}
        )
        for _ in range(MAX_RETRIES):
            body, delay = self._attempt(request, path)
            if body is not None:
                return body
            time.sleep(delay)
        raise SystemExit(f"GET {path}: still rate limited after {MAX_RETRIES} attempts")

    def get_json(self, path):
        return json.loads(self._open(path))

    def get_bytes(self, path):
        return self._open(path)

    def get_all(self, path):
        items = []
        while path:
            page = self.get_json(path)
            items += page["results"]
            path = page.get("_links", {}).get("next")
        return items


def resolve_root(site):
    url = f"{site}/_edge/tenant_info"
    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_SECONDS) as response:
        cloud_id = json.load(response)["cloudId"]
    return f"{GATEWAY}/{cloud_id}"


def parse_page_url(url):
    parts = urllib.parse.urlsplit(url)
    match = re.search(r"/pages/(\d+)", parts.path)
    if not match:
        raise SystemExit(f"no page id in {url}")
    return f"{parts.scheme}://{parts.netloc}", match.group(1)


def fetch_comment_tree(client, kind, comment):
    path = f"/wiki/api/v2/{kind}/{comment['id']}/children?body-format=markdown"
    comment["replies"] = [
        fetch_comment_tree(client, kind, c) for c in client.get_all(path)
    ]
    return comment


def fetch_inline_comments(client, page_id):
    seen = {}
    for status in INLINE_STATUSES:
        path = f"/wiki/api/v2/pages/{page_id}/inline-comments?body-format=markdown&resolution-status={status}"
        for comment in client.get_all(path):
            seen.setdefault(comment["id"], comment)
    comments = sorted(seen.values(), key=lambda c: c["version"]["createdAt"])
    return [fetch_comment_tree(client, "inline-comments", c) for c in comments]


def fetch_footer_comments(client, page_id):
    path = f"/wiki/api/v2/pages/{page_id}/footer-comments?body-format=markdown"
    return [
        fetch_comment_tree(client, "footer-comments", c) for c in client.get_all(path)
    ]


def safe_filename(title):
    # Not sanitised into something else: two titles could then collide and
    # one attachment would silently overwrite another
    if title in ("", ".", "..") or "/" in title or "\0" in title:
        raise SystemExit(f"refusing unsafe attachment name {title!r}")
    return title


def download_attachments(client, page_id, directory):
    attachments = client.get_all(f"/wiki/api/v2/pages/{page_id}/attachments")
    names = set()
    for attachment in attachments:
        name = safe_filename(attachment["title"])
        data = client.get_bytes("/wiki" + attachment["downloadLink"])
        with open(os.path.join(directory, name), "wb") as f:
            f.write(data)
        names.add(name)
    return names


def marker_token(ref):
    return MARKER_TOKEN + re.sub(r"[^0-9A-Za-z]", "", ref)


class ExportViewRewriter(HTMLParser):
    def __init__(self, page_id, attachment_names):
        super().__init__(convert_charrefs=True)
        self.page_id = page_id
        self.attachment_names = attachment_names
        self.out = []
        self.skip = None
        self.skip_depth = 0
        self.spans = []
        self.in_code = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.skip:
            self.skip_depth += tag == self.skip
            return
        classes = (a.get("class") or "").split()
        if tag in ("style", "script") or (tag == "div" and "toc-macro" in classes):
            self.skip, self.skip_depth = tag, 1
        elif tag == "pre" and "syntaxhighlighter-pre" in classes:
            lang = re.search(
                r"brush:\s*([\w+-]+)", a.get("data-syntaxhighlighter-params", "")
            )
            cls = f' class="language-{lang.group(1)}"' if lang else ""
            self.out.append(f"<pre><code{cls}>")
            self.in_code = True
        elif tag == "span":
            ref = a.get("data-ref") if "inline-comment-marker" in classes else None
            self.spans.append(ref)
        elif tag == "img":
            self.out.append(self._img(a))
        else:
            self.out.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if self.skip:
            self.skip_depth -= tag == self.skip
            if self.skip_depth == 0:
                self.skip = None
            return
        if tag == "pre" and self.in_code:
            self.out.append("</code></pre>")
            self.in_code = False
        elif tag == "span":
            ref = self.spans.pop() if self.spans else None
            if ref:
                self.out.append(marker_token(ref))
        else:
            self.out.append(f"</{tag}>")

    def handle_startendtag(self, tag, attrs):
        if tag == "img":
            self.handle_starttag(tag, attrs)
        elif not self.skip:
            self.out.append(self.get_starttag_text())

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))

    def _img(self, a):
        src = a.get("src", "")
        match = re.search(
            rf"/download/(?:attachments|thumbnails)/{self.page_id}/([^/?]+)", src
        )
        name = urllib.parse.unquote(match.group(1)) if match else None
        if name in self.attachment_names:
            src = "attachments/" + name
        alt = html.escape(a.get("alt", ""))
        return f'<img src="{html.escape(src)}" alt="{alt}">'


def rewrite_export_view(body, page_id, attachment_names):
    rewriter = ExportViewRewriter(page_id, attachment_names)
    rewriter.feed(body)
    rewriter.close()
    return "".join(rewriter.out)


def pandoc_to_markdown(source):
    try:
        result = subprocess.run(
            ["pandoc", "-f", "html", "-t", "gfm-raw_html", "--wrap=none"],
            input=source,
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        raise SystemExit("pandoc not found in PATH")
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"pandoc failed: {e.stderr}")
    return result.stdout


def anchor_inline_comments(inline, body_markdown):
    anchors = {}
    for n, comment in enumerate(inline, 1):
        comment["anchor"] = f"c{n}"
        ref = comment.get("properties", {}).get("inlineMarkerRef")
        comment["anchored"] = bool(ref) and marker_token(ref) in body_markdown
        if comment["anchored"]:
            anchors[marker_token(ref)] = comment["anchor"]
    return anchors


def link_markers(markdown, anchors):
    linked = set()

    def replace(match):
        token = match.group(0)
        anchor = anchors.get(token)
        if anchor is None or token in linked:
            return ""
        linked.add(token)
        return f"[[{anchor}]](#{anchor})"

    return re.sub(MARKER_TOKEN + r"[0-9A-Za-z]+", replace, markdown)


def author_label(account_id, page_author):
    label = "user-" + account_id[-AUTHOR_LABEL_LEN:]
    return label + " (page author)" if account_id == page_author else label


def comment_lines(comment, page_author):
    version = comment["version"]
    header = (
        f"**{author_label(version['authorId'], page_author)}** {version['createdAt']}"
    )
    body = comment["body"]["markdown"]["value"].strip()
    return [header, ""] + body.splitlines()


def reply_lines(replies, page_author, depth=0):
    lines = []
    for reply in replies:
        block = comment_lines(reply, page_author)
        indent = "  " * depth
        lines.append(f"{indent}- {block[0]}")
        lines += [f"{indent}  {line}" if line else "" for line in block[1:]]
        lines.append("")
        lines += reply_lines(reply["replies"], page_author, depth + 1)
    return lines


def render(page, page_url, body_markdown, inline, footer):
    author = page["authorId"]
    lines = [
        f"# {page['title']}",
        "",
        f"- Source: {page_url}",
        f"- Version: {page['version']['number']} ({page['version']['createdAt']})",
        "",
        body_markdown.strip(),
        "",
    ]
    if inline:
        lines += ["## Inline comments", ""]
    for comment in inline:
        props = comment.get("properties", {})
        status = comment.get("resolutionStatus", "open")
        note = "" if comment["anchored"] else ", no anchor in body"
        anchor = comment["anchor"]
        lines += [f'### <a id="{anchor}"></a>{anchor} ({status}{note})', ""]
        selection = props.get("inlineOriginalSelection") or ""
        lines += [f"> {line}" for line in selection.splitlines()] + [""]
        lines += comment_lines(comment, author) + [""]
        lines += reply_lines(comment["replies"], author)
    if footer:
        lines += ["## Page comments", ""]
    for comment in footer:
        lines += ["---", ""] + comment_lines(comment, author) + [""]
        lines += reply_lines(comment["replies"], author)
    return "\n".join(lines).rstrip() + "\n"


def write_export(out, staging, names, markdown):
    attachments_dir = os.path.join(out, "attachments")
    if names:
        os.makedirs(attachments_dir, exist_ok=True)
    for name in names:
        os.replace(os.path.join(staging, name), os.path.join(attachments_dir, name))
    with open(os.path.join(staging, "page.md"), "w") as f:
        f.write(markdown)
    os.replace(os.path.join(staging, "page.md"), os.path.join(out, "page.md"))


def export(page_url, out, email, token):
    site, page_id = parse_page_url(page_url)
    client = Client(resolve_root(site), email, token)

    page = client.get_json(f"/wiki/api/v2/pages/{page_id}?body-format=export_view")
    inline = fetch_inline_comments(client, page_id)
    footer = fetch_footer_comments(client, page_id)

    os.makedirs(out, exist_ok=True)
    # Not written straight into out: a failed run would leave a partial
    # export that looks complete
    with tempfile.TemporaryDirectory(dir=out) as staging:
        names = download_attachments(client, page_id, staging)
        body_html = rewrite_export_view(
            page["body"]["export_view"]["value"], page_id, names
        )
        body_markdown = pandoc_to_markdown(body_html)
        anchors = anchor_inline_comments(inline, body_markdown)
        body_markdown = link_markers(body_markdown, anchors)
        markdown = render(page, page_url, body_markdown, inline, footer)
        write_export(out, staging, names, markdown)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page-url", required=True, help="URL of the Confluence page")
    parser.add_argument("--out-dir", required=True, help="output directory")
    args = parser.parse_args()
    email = os.environ.get("CONFLUENCE_EMAIL")
    token = os.environ.get("CONFLUENCE_API_TOKEN")
    if not email or not token:
        raise SystemExit("CONFLUENCE_EMAIL and CONFLUENCE_API_TOKEN must be set")
    export(args.page_url, args.out_dir, email, token)


if __name__ == "__main__":
    sys.exit(main())
