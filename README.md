# confluence-export

Export one Confluence Cloud page to Markdown together with its attachments and
all of its comments: page comments and inline comments, with every reply.

Each inline comment is linked from the commented text in the body and quotes
the text it was made on.

## Usage

```sh
export CONFLUENCE_EMAIL=user@example.com
export CONFLUENCE_API_TOKEN=...

python3 confluence_export.py \
  --page-url https://example.atlassian.net/wiki/spaces/ABC/pages/12345/Title \
  --out-dir ./12345
```

The output directory is created if it does not exist; files already in it
are overwritten but never removed:

```
12345/
├── page.md
└── attachments/
    └── diagram.png
```

`page.md` holds the page body followed by the comments:

```markdown
# Title

- Source: https://example.atlassian.net/wiki/spaces/ABC/pages/12345/Title
- Version: 29 (2026-01-01T00:00:00.000Z)

The commented sentence.[[c1]](#c1)

![](attachments/diagram.png)

## Inline comments

### <a id="c1"></a>c1 (open)

> commented sentence

**user-1a2b3c4d** 2026-01-01T00:00:00.000Z

Comment body.

- **user-5e6f7a8b (page author)** 2026-01-02T00:00:00.000Z

  Reply body.

## Page comments

---

**user-1a2b3c4d** 2026-01-03T00:00:00.000Z

Comment body.
```

## Requires

- Python 3
- [Pandoc](https://pandoc.org/)
- A Confluence API token

## License

This project is licensed under the [MIT License](./LICENSE).
