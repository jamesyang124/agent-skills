#!/usr/bin/env python3
"""Add Jira tickets to a service's Notes cell in a Confluence release-notes page.

The page is edited as raw storage XML through the Confluence REST API. The only change is
one inserted <li> per new ticket; everything else is kept byte for byte. Dry run by default.

usage:
  confluence_ticket_log.py --list [--limit 5]
  confluence_ticket_log.py --page-id ID --service api-service --ticket PROJ-1234 [--ticket ...] [--apply]
  confluence_ticket_log.py --create-month 2026-11 --service api-service --ticket PROJ-1234 [--apply]
  confluence_ticket_log.py --self-test

--add-row      when the service has no row in the table, append one (service, empty version, the
               tickets) after the table's last row instead of exiting 2.
--known-projects  skip tickets whose Jira project (the part before "-") has no Jira macro on the page
               yet, so a stray "UTF-8" or "SHA-256" in a title or branch is never written.
--group        regression | new | chore: put the tickets under the "regression features:", "new features:"
               or "chore:" item of the cell (created when missing), so testers see which tickets need a
               regression run and which need new test cases. Without it, tickets go to the cell's last list.
               group_for_title() maps a conventional-commit PR title to a group (feat -> new; fix, perf,
               refactor, revert -> regression; anything else -> chore); --group-from-title TITLE uses it.

--note         CATEGORY:TEXT, repeatable: add TEXT (`x` becomes <code>x</code>), after links to the tickets, under the
               --notes-heading section ("Configuration Notes") > the service's item > CATEGORY (ENV, MIGRATION,
               INFRA), creating the service and category items when missing; a text already there is skipped.

--list         the most recently modified release-notes pages (title contains --title-contains),
               and whether this month's "YYYY-MMXX " page exists yet.
--create-month use that month's "YYYY-MMXX " page; if it does not exist, copy the previous month's
               "YYYY-MMXX " page (same parent, content and attachments kept, only "MMXX" in the title
               changed; the sprint number is not touched).
Required: --space, --title-contains and --heading (for example ENG, "Release Notes", "Services"). Credentials come from ~/.env.mcp-atlassian
(CONFLUENCE_URL, CONFLUENCE_USERNAME, CONFLUENCE_API_TOKEN).

exit codes: 0 ok (or nothing to do), 1 error, 2 page/row/table not found.
"""
import argparse, base64, datetime, json, os, re, sys, urllib.parse, urllib.request
from xml.sax.saxutils import escape

TICKET_RE = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
COUNTED = ('ac:name="jira"', 'ac:name="code"', "<ac:image", "ri:attachment", "<a ", "<table", "<tr", "<h2")


# ---------- storage editing (pure, no network) ----------

def find_cell(storage, heading, service):
    """Return (start, end) of the Notes cell of `service`'s row in the table under `heading`."""
    h = re.search(r"<h[1-6]\b[^>]*>\s*" + re.escape(heading) + r"\s*</h[1-6]>", storage)
    if not h:
        raise LookupError(f'heading "{heading}" not found')
    t = re.compile(r"<table\b.*?</table>", re.S).search(storage, h.end())
    if not t:
        raise LookupError(f'no table after heading "{heading}"')
    table = t.group(0)
    # ponytail: flat regex parse; nested tables inside cells are not supported (the page has none).
    if table.count("<table") != 1:
        raise LookupError("nested table in release table; refusing to edit")
    headers = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<th\b.*?</th>", table, re.S)]
    col = next((i for i, x in enumerate(headers) if x.lower().startswith("notes")), len(headers) - 1)
    services = []
    for row in re.finditer(r"<tr\b.*?</tr>", table, re.S):
        cells = list(re.finditer(r"<td\b.*?</td>", row.group(0), re.S))
        if not cells:
            continue
        name = re.sub(r"<[^>]+>", "", cells[0].group(0)).strip()
        services.append(name)
        if name == service:
            c = cells[col]
            base = t.start() + row.start()
            return base + c.start(), base + c.end()
    raise LookupError(f'service "{service}" not in table; rows: {", ".join(services)}')


def jira_macro(server, server_id, key):
    return ('<ac:structured-macro ac:name="jira" ac:schema-version="1">'
            f'<ac:parameter ac:name="server">{escape(server)}</ac:parameter>'
            f'<ac:parameter ac:name="serverId">{escape(server_id)}</ac:parameter>'
            f'<ac:parameter ac:name="key">{key}</ac:parameter></ac:structured-macro>')


def has_ticket(cell, key):
    return (f'<ac:parameter ac:name="key">{key}</ac:parameter>' in cell
            or re.search(r"\b" + re.escape(key) + r"\b", re.sub(r"<[^>]+>", " ", cell)) is not None
            or f"/browse/{key}\"" in cell)


GROUP_LABELS = {"regression": "regression features:", "new": "new features:", "chore": "chore:"}


def group_for_title(title):
    """Map a conventional-commit PR title ("[KEY] feat(scope): ...") to a --group value."""
    m = re.search(r"(?:^|[\]\s])([a-z]+)(?:\([^)]*\))?!?:", title or "")
    t = m.group(1) if m else ""
    if t == "feat":
        return "new"
    if t in ("fix", "perf", "refactor", "revert"):
        return "regression"
    return "chore"


def _close_of(cell, open_at, tag):
    """Index of the </tag> that closes the <tag> opening at open_at (nesting counted)."""
    depth, i = 0, open_at
    pat = re.compile(rf"<{tag}\b[^>]*>|</{tag}>")
    for m in pat.finditer(cell, open_at):
        depth += -1 if m.group(0).startswith("</") else 1
        if depth == 0:
            return m.start()
    raise LookupError(f"unbalanced <{tag}> in cell")


def group_insert_point(cell, group, items):
    """Return (offset in cell, piece) that adds items under the group's label."""
    label = GROUP_LABELS[group]
    m = re.search(r"<li\b[^>]*>\s*<p\b[^>]*>\s*" + re.escape(label) + r"\s*</p>", cell)
    if m:
        li_close = _close_of(cell, m.start(), "li")
        sub = re.compile(r"<ul\b[^>]*>").search(cell, m.end(), li_close)
        if sub:  # label with its own list: append to it
            return _close_of(cell, sub.start(), "ul"), items
        return li_close, f"<ul>{items}</ul>"  # label without a list yet
    new_li = f"<li><p>{label}</p><ul>{items}</ul></li>"
    top = re.compile(r"<ul\b[^>]*>").search(cell)
    if top:  # add the label to the cell's first top-level list
        return _close_of(cell, top.start(), "ul"), new_li
    return len(cell) - len("</td>"), f"<ul>{new_li}</ul>"


def insert_tickets(storage, heading, service, keys, server, server_id, group=None):
    """Return (new_storage, added_keys, skipped_keys, inserted_piece). Only inserts; never rewrites existing markup."""
    start, end = find_cell(storage, heading, service)
    cell = storage[start:end]
    added = [k for k in keys if not has_ticket(cell, k)]
    skipped = [k for k in keys if k not in added]
    if not added:
        return storage, added, skipped, ""
    items = "".join(f"<li><p>{jira_macro(server, server_id, k)}</p></li>" for k in added)
    last_ul = cell.rfind("</ul>")
    if group:
        off, piece = group_insert_point(cell, group, items)
        pos = start + off
    elif last_ul != -1:  # append to the cell's last list
        pos, piece = start + last_ul, items
    else:  # cell has no list yet: add one before </td>
        pos, piece = end - len("</td>"), f"<ul>{items}</ul>"
    new = storage[:pos] + piece + storage[pos:]
    assert new[:pos] + new[pos + len(piece):] == storage  # nothing but the insertion changed
    return new, added, skipped, piece


def add_row(storage, heading, service, keys, server, server_id, group=None):
    """Return (new_storage, piece): a new row for `service` after the table's last row. Only inserts."""
    h = re.search(r"<h[1-6]\b[^>]*>\s*" + re.escape(heading) + r"\s*</h[1-6]>", storage)
    if not h:
        raise LookupError(f'heading "{heading}" not found')
    t = re.compile(r"<table\b.*?</table>", re.S).search(storage, h.end())
    if not t:
        raise LookupError(f'no table after heading "{heading}"')
    ncols = len(re.findall(r"<th\b", t.group(0)))
    items = "".join(f"<li><p>{jira_macro(server, server_id, k)}</p></li>" for k in keys)
    if group:
        items = f"<li><p>{GROUP_LABELS[group]}</p><ul>{items}</ul></li>"
    piece = (f"<tr><td><p>{escape(service)}</p></td>" + "<td><p /></td>" * max(ncols - 2, 0)
             + f"<td><ul>{items}</ul></td></tr>")
    pos = t.start() + t.group(0).rindex("</tr>") + len("</tr>")
    new = storage[:pos] + piece + storage[pos:]
    assert new[:pos] + new[pos + len(piece):] == storage
    return new, piece


def _label(s, li_start):
    """Text of the first <p> of the <li> at li_start: no tags, no trailing colon or ": NONE", lower case."""
    p = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S).search(s, li_start)
    text = re.sub(r"<[^>]+>|&nbsp;", "", p.group(1) if p else "").strip().lower()
    return re.sub(r":\s*(none)?$", "", text).strip()


def _child(s, ul_start, label):
    """(li_start, li_close) of the direct child <li> of the <ul> at ul_start whose label is `label`, else None."""
    end, pos = _close_of(s, ul_start, "ul"), s.index(">", ul_start)
    while True:
        m = re.compile(r"<li\b").search(s, pos, end)
        if not m:
            return None
        close = _close_of(s, m.start(), "li")
        if _label(s, m.start()) == label:
            return m.start(), close
        pos = close + len("</li>")


def _headings(s, start, end):
    """[(level, label, start, content_start)] of the headings in s[start:end]."""
    return [(int(m.group(1)), re.sub(r"<[^>]+>|&nbsp;", "", m.group(2)).strip().rstrip(":").strip().lower(), m.start(), m.end())
            for m in re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.S).finditer(s, start, end)]


def _heading_slot(s, start, end, level, service, category):
    """Where a note goes in a page whose services and categories are headings: (content_start, content_end, new headings).
    A category that is a heading of its own next to the services (INFRA, OPERATIONS) is used when the service has none."""
    subs = _headings(s, start, end)
    top = min((x[0] for x in subs), default=level + 1)

    def scope(h):
        return next((x[2] for x in subs if x[2] > h[2] and x[0] <= h[0]), end)

    svc = next((x for x in subs if x[0] == top and x[1] == service.lower()), None)
    cat = svc and next((x for x in subs if svc[2] < x[2] < scope(svc) and x[1] == category.lower()), None)
    cat = cat or next((x for x in subs if x[0] == top and x[1] == category.lower()), None)
    if cat:
        return cat[3], scope(cat), ""
    new = f"<h{top + 1}>{escape(category)}</h{top + 1}>"
    if svc:
        return scope(svc), scope(svc), new
    return end, end, f"<h{top}>{escape(service.upper())}</h{top}>" + new


def insert_notes(storage, heading, service, category, texts, macros):
    """Add one <li> per text under heading > service > category (each created when missing). Services and categories are
    nested list items, or headings below `heading`.
    Return (new_storage, added_texts, piece). Only inserts; a text already in the category is skipped."""
    h = re.search(r"<h[1-6]\b[^>]*>\s*" + re.escape(heading) + r"\s*</h[1-6]>", storage)
    if not h:
        raise LookupError(f'heading "{heading}" not found')
    nxt = re.compile(r"<h[1-6]\b").search(storage, h.end())
    stop = nxt.start() if nxt else len(storage)
    top = re.compile(r"<ul\b[^>]*>").search(storage, h.end(), stop)
    svc = top and _child(storage, top.start(), service.lower())
    cat = None
    if svc:
        sub = re.compile(r"<ul\b[^>]*>").search(storage, svc[0] + 3, svc[1])
        cat = sub and _child(storage, sub.start(), category.lower())
        catul = cat and re.compile(r"<ul\b[^>]*>").search(storage, cat[0] + 3, cat[1])
        have = re.sub(r"<[^>]+>", "", storage[cat[0]:cat[1]]) if cat else ""
    else:
        have = ""
    level = int(h.group(0)[2])
    after = re.compile(rf"<h[1-{level}]\b").search(storage, h.end())
    end = after.start() if after else len(storage)
    slot = None
    if not svc and _headings(storage, h.end(), end):
        slot = _heading_slot(storage, h.end(), end, level, service, category)
        have = re.sub(r"<[^>]+>", "", storage[slot[0]:slot[1]])
    html = {t: re.sub(r"`([^`]+)`", r"<code>\1</code>", escape(t)) for t in texts}
    added = [t for t in texts if re.sub(r"<[^>]+>", "", html[t]) not in have]
    if not added:
        return storage, [], ""
    items = "".join(f"<li><p>{' '.join(macros)} {html[t]}</p></li>" for t in added)
    cat_li = f"<li><p>{escape(category)}</p><ul>{items}</ul></li>"
    if slot:
        pos, piece = slot[1], f"{slot[2]}<ul>{items}</ul>"
    elif not top:
        pos, piece = h.end(), f"<ul><li><p>{escape(service.upper())}:</p><ul>{cat_li}</ul></li></ul>"
    elif not svc:
        pos, piece = _close_of(storage, top.start(), "ul"), f"<li><p>{escape(service.upper())}:</p><ul>{cat_li}</ul></li>"
    elif not sub:
        pos, piece = svc[1], f"<ul>{cat_li}</ul>"
    elif not cat:
        pos, piece = _close_of(storage, sub.start(), "ul"), cat_li
    elif not catul:
        pos, piece = cat[1], f"<ul>{items}</ul>"
    else:
        pos, piece = _close_of(storage, catul.start(), "ul"), items
    new = storage[:pos] + piece + storage[pos:]
    assert new[:pos] + new[pos + len(piece):] == storage
    return new, added, piece


def known_projects(storage):
    """Jira project keys that already have a Jira macro on the page."""
    return set(re.findall(r'<ac:parameter ac:name="key">([A-Z][A-Z0-9]+)-\d+</ac:parameter>', storage))


def jira_server(storage):
    m = re.search(r'ac:name="jira".*?<ac:parameter ac:name="server">(.*?)</ac:parameter>'
                  r'<ac:parameter ac:name="serverId">(.*?)</ac:parameter>', storage, re.S)
    return (m.group(1), m.group(2)) if m else (None, None)


def counts(s):
    return {k: s.count(k) for k in COUNTED}


# ---------- Confluence REST ----------

class Confluence:
    def __init__(self, env_path="~/.env.mcp-atlassian"):
        env = {}
        for line in open(os.path.expanduser(env_path)):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.rstrip("\n").split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
        self.base = env["CONFLUENCE_URL"].rstrip("/")
        if not self.base.endswith("/wiki"):
            self.base += "/wiki"
        token = f'{env["CONFLUENCE_USERNAME"]}:{env["CONFLUENCE_API_TOKEN"]}'
        self.auth = "Basic " + base64.b64encode(token.encode()).decode()

    def call(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": self.auth, "Accept": "application/json",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            return json.load(r)

    def get(self, page_id):
        return self.call("GET", f"/rest/api/content/{page_id}?expand=body.storage,version,ancestors")

    def find_month_page(self, space, prefix):
        cql = f'space = "{space}" and type = page and title ~ "{prefix}"'
        res = self.call("GET", "/rest/api/content/search?limit=50&cql=" + urllib.parse.quote(cql))
        hits = [p for p in res["results"] if p["title"].startswith(prefix + " ")]
        if len(hits) > 1:
            raise LookupError(f'more than one page starts with "{prefix} ": '
                              + ", ".join(f'{p["id"]} {p["title"]}' for p in hits))
        return hits[0] if hits else None

    def recent(self, space, title_contains, limit):
        cql = (f'space = "{space}" and type = page and title ~ "{title_contains}" '
               'order by lastmodified desc')
        res = self.call("GET", f"/rest/api/content/search?limit={limit}&expand=version&cql="
                        + urllib.parse.quote(cql))
        return res["results"]

    def copy(self, src, title):
        parent = src["ancestors"][-1]["id"]
        return self.call("POST", f'/rest/api/content/{src["id"]}/copy', {
            "copyAttachments": True, "copyPermissions": True, "copyProperties": True,
            "copyLabels": True, "copyCustomContents": True,
            "destination": {"type": "parent_page", "value": parent}, "pageTitle": title})

    def put(self, page, storage, message):
        return self.call("PUT", f'/rest/api/content/{page["id"]}', {
            "id": page["id"], "type": "page", "title": page["title"],
            "version": {"number": page["version"]["number"] + 1, "minorEdit": True, "message": message},
            "body": {"storage": {"value": storage, "representation": "storage"}}})


def month_prefix(d):
    return f"{d.year}-{d.month:02d}XX"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--space", required=True)
    ap.add_argument("--title-contains", required=True)
    ap.add_argument("--heading", required=True)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--page-id")
    ap.add_argument("--create-month", help="YYYY-MM")
    ap.add_argument("--service")
    ap.add_argument("--ticket", action="append", default=[])
    ap.add_argument("--add-row", action="store_true", help="append a row when the service has none")
    ap.add_argument("--known-projects", action="store_true", help="skip tickets of projects not on the page yet")
    ap.add_argument("--group", choices=sorted(GROUP_LABELS), help="regression, new or chore group in the cell")
    ap.add_argument("--group-from-title", metavar="TITLE", help="pick --group from a conventional-commit PR title")
    ap.add_argument("--note", action="append", default=[], metavar="CATEGORY:TEXT",
                    help="add TEXT with the tickets under --notes-heading > service > CATEGORY (ENV, MIGRATION, INFRA)")
    ap.add_argument("--notes-heading", default="Configuration Notes")
    ap.add_argument("--apply", action="store_true", help="write the change (default: dry run)")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.group_from_title and not a.group:
        a.group = group_for_title(a.group_from_title)
    if a.self_test:
        return self_test()

    c = Confluence()
    if a.list:
        for p in c.recent(a.space, a.title_contains, a.limit):
            print(f'{p["id"]}\t{p["version"]["when"][:10]}\t{p["title"]}')
        prefix = month_prefix(datetime.date.today())
        hit = c.find_month_page(a.space, prefix)
        print(f'this month: {hit["id"]} "{hit["title"]}"' if hit else f'this month: no "{prefix} " page yet')
        return 0

    if not a.service or not a.ticket or bool(a.page_id) == bool(a.create_month):
        ap.error("--service, --ticket and exactly one of --page-id / --create-month are required")
    bad = [t for t in a.ticket if not TICKET_RE.match(t)]
    if bad:
        ap.error(f"not a Jira key: {', '.join(bad)}")

    if a.page_id:
        page = c.get(a.page_id)
    else:
        month = datetime.date.fromisoformat(a.create_month + "-01")
        prefix = month_prefix(month)
        hit = c.find_month_page(a.space, prefix)
        if hit:
            print(f'"{prefix} " page already exists; using it')
            page = c.get(hit["id"])
        else:
            prev = month_prefix((month - datetime.timedelta(days=1)).replace(day=1))
            src_hit = c.find_month_page(a.space, prev)
            if not src_hit:
                print(f'no "{prefix} " page and no "{prev} " page to copy in space {a.space}')
                return 2
            src = c.get(src_hit["id"])
            title = src["title"].replace(prev, prefix, 1)
            if not a.apply:
                print(f'would create "{title}" by copying {src["id"]} "{src["title"]}" '
                      f'(sprint number kept as-is; update it by hand)')
                print("dry run: preview below is computed on the source page")
                page = src
            else:
                created = c.copy(src, title)
                print(f'created {created["id"]} "{title}" from {src["id"]} — update the sprint number by hand')
                page = c.get(created["id"])

    orig = page["body"]["storage"]["value"]
    if a.known_projects:
        known = known_projects(orig)
        unknown = [t for t in a.ticket if t.split("-")[0] not in known]
        if unknown:
            print(f"skipped, project not on the page yet: {', '.join(unknown)}")
        a.ticket = [t for t in a.ticket if t not in unknown]
        if not a.ticket:
            return 0
    server, server_id = jira_server(orig)
    if not server_id:
        print("no existing Jira macro on the page to copy server/serverId from")
        return 1
    try:
        new, added, skipped, piece = insert_tickets(orig, a.heading, a.service, a.ticket, server, server_id, a.group)
    except LookupError as e:
        if not (a.add_row and str(e).startswith(f'service "{a.service}" not in table')):
            print(e)
            return 2
        new, piece = add_row(orig, a.heading, a.service, a.ticket, server, server_id, a.group)
        added, skipped = list(a.ticket), []
        print(f"service {a.service}: no row; adding one")
    print(f'page {page["id"]} v{page["version"]["number"]} "{page["title"]}"')
    print(f"service {a.service}: add {added or '-'}; already present {skipped or '-'}")
    pieces = [piece] if added else []
    notes = {}
    for n in a.note:
        cat, _, text = n.partition(":")
        notes.setdefault(cat.strip().upper(), []).append(text.strip())
    site = c.base.removesuffix("/wiki")
    macros = [f'<a href="{site}/browse/{k}">{k}</a>' for k in a.ticket]  # a Jira macro expands to the whole title
    for cat, texts in notes.items():
        try:
            new, done, p = insert_notes(new, a.notes_heading, a.service, cat, texts, macros)
        except LookupError as e:
            print(e)
            return 2
        print(f"{a.notes_heading} > {a.service} > {cat}: add {len(done)}; already present {len(texts) - len(done)}")
        if done:
            pieces.append(p)
            added.append(f"{len(done)} {cat} note(s)")
    if not pieces:
        return 0
    print("inserted storage:\n  " + "\n  ".join(pieces))
    before, expect = counts(orig), counts(new)
    print("element counts before -> after: " + ", ".join(
        f"{k} {before[k]}->{expect[k]}" for k in COUNTED if before[k] != expect[k] or k == 'ac:name="jira"'))
    if not a.apply:
        print("dry run, nothing written")
        return 0
    c.put(page, new, f"Add {', '.join(added)} to {a.service}")
    after = c.get(page["id"])
    got = counts(after["body"]["storage"]["value"])
    if got != expect:
        print(f'WARNING: saved page differs from expected counts {expect} vs {got}; '
              f'restore v{page["version"]["number"]} from page history if it looks wrong')
        return 1
    print(f'written v{after["version"]["number"]}; counts verified')
    return 0


def self_test():
    empty = "<h2>Notes</h2><ul><li><p>MY-WEB: NONE</p></li></ul>"
    filled = insert_notes(empty, "Notes", "my-web", "ENV", ["A=1"], [])[0]
    assert filled.count("MY-WEB") == 1 and "A=1" in filled, filled
    titled = ("<h2>Notes</h2><h3>MY-API</h3><h4>MIGRATION</h4><table></table><h4>ENV</h4><p>x</p><h3>INFRA</h3><p>y</p>"
              "<h3>MY-WEB</h3><h4>ENV</h4><p>z</p><h2>Other</h2>")
    put = lambda service, cat, page=titled: insert_notes(page, "Notes", service, cat, ["A=1"], [])[0]
    assert "<p>x</p><ul><li><p> A=1</p></li></ul><h3>INFRA" in put("my-api", "ENV")
    assert "<table></table><ul><li><p> A=1</p></li></ul><h4>ENV" in put("my-api", "MIGRATION")
    assert "<p>y</p><ul><li><p> A=1</p></li></ul><h3>MY-WEB" in put("my-api", "INFRA")
    assert "<p>z</p><ul><li><p> A=1</p></li></ul><h2>Other" in put("my-web", "ENV")
    assert "<p>z</p><h4>MIGRATION</h4><ul><li><p> A=1</p></li></ul><h2>Other" in put("my-web", "MIGRATION")
    assert "<h3>NEW-APP</h3><h4>ENV</h4><ul><li><p> A=1</p></li></ul><h2>Other" in put("new-app", "ENV")
    assert put("my-api", "ENV", put("my-api", "ENV")) == put("my-api", "ENV")
    head = '<h2 local-id="a">Services</h2>'
    row = lambda name, notes: f'<tr><td><p>{name}</p></td><td><p></p></td><td>{notes}</td></tr>'
    page = (head + '<table><tbody><tr><th><p>service</p></th><th><p>version</p></th>'
            '<th><p>Notes (Optional)</p></th></tr>'
            + row("api-service", '<ul><li><p>x</p></li></ul><ul><li><p>' + jira_macro("S", "ID", "PROJ-1") + '</p></li></ul>')
            + row("web-app", '<p local-id="e"></p>')
            + '</tbody></table><h2>Configuration Notes</h2><p>PROJ-9</p>')
    new, added, skipped, _ = insert_tickets(page, "Services", "api-service", ["PROJ-1", "PROJ-2"], "S", "ID")
    assert added == ["PROJ-2"] and skipped == ["PROJ-1"], (added, skipped)
    assert new.count('ac:name="jira"') == 2 and new.index("PROJ-2") < new.index("web-app")
    assert new.rindex("PROJ-2") < new.index("</td></tr>", new.index("api-service"))
    new2, added2, _, _ = insert_tickets(page, "Services", "web-app", ["PROJ-9"], "S", "ID")
    assert added2 == ["PROJ-9"]  # a key elsewhere on the page does not count as present in this cell
    assert '<p local-id="e"></p><ul><li><p>' in new2 and new2.endswith("<p>PROJ-9</p>")
    assert insert_tickets(new, "Services", "api-service", ["PROJ-2"], "S", "ID")[0] == new
    try:
        insert_tickets(page, "Services", "nope", ["PROJ-3"], "S", "ID")
        raise AssertionError("missing row not reported")
    except LookupError as e:
        assert "api-service" in str(e)
    assert known_projects(page) == {"PROJ"}
    new3, _ = add_row(page, "Services", "svc-x", ["PROJ-4"], "S", "ID")
    assert new3.count("<tr") == page.count("<tr") + 1 and new3.index("svc-x") > new3.index("web-app")
    assert new3.index("svc-x") < new3.index("</table>") and new3.count("<td><p /></td>") == 1
    assert insert_tickets(new3, "Services", "svc-x", ["PROJ-4"], "S", "ID")[1] == []
    # groups: existing label with a list, label without a list, missing label, empty cell, new row
    grouped = ('<ul><li><p>regression features:</p><ul><li><p>' + jira_macro("S", "ID", "PROJ-1")
               + '</p></li></ul></li><li><p>chore:</p></li></ul>')
    gpage = page.replace(row("api-service", '<ul><li><p>x</p></li></ul><ul><li><p>' + jira_macro("S", "ID", "PROJ-1") + '</p></li></ul>'),
                         row("api-service", grouped))
    assert gpage != page
    g1, a1, _, _ = insert_tickets(gpage, "Services", "api-service", ["PROJ-5"], "S", "ID", "regression")
    assert a1 == ["PROJ-5"] and g1.index("PROJ-5") < g1.index("chore:")
    assert g1.count("regression features:") == 1 and g1.count("<ul>") == gpage.count("<ul>")
    g2, _, _, _ = insert_tickets(gpage, "Services", "api-service", ["PROJ-6"], "S", "ID", "chore")
    assert "<p>chore:</p><ul><li><p>" in g2 and g2.index("PROJ-6") > g2.index("chore:")
    g3, _, _, _ = insert_tickets(gpage, "Services", "api-service", ["PROJ-7"], "S", "ID", "new")
    assert g3.count("new features:") == 1 and g3.index("new features:") > g3.index("chore:")
    assert g3.index("PROJ-7") < g3.index("</td></tr>", g3.index("api-service"))
    g4, _, _, _ = insert_tickets(gpage, "Services", "web-app", ["PROJ-8"], "S", "ID", "new")
    assert '<ul><li><p>new features:</p><ul><li><p>' in g4
    g5, _ = add_row(gpage, "Services", "svc-y", ["PROJ-9"], "S", "ID", "regression")
    assert "<td><ul><li><p>regression features:</p><ul><li><p>" in g5
    for t, want in [("[PROJ-1] feat(x): ✨ a", "new"), ("[PROJ-1] fix(x): 🐛 a", "regression"),
                    ("[PROJ-1][PROJ-2] perf: a", "regression"), ("[PROJ-1] docs(x): a", "chore"),
                    ("[PROJ-1] Fix drain", "chore"), ("refactor(api)!: a", "regression")]:
        assert group_for_title(t) == want, (t, group_for_title(t))
    # notes: new service item, then existing service and category, then idempotent
    up = "api-service".upper()
    n1, d1, _ = insert_notes(page, "Configuration Notes", "api-service", "ENV", ["`A`: per env"], ["M1"])
    assert d1 == ["`A`: per env"] and "<ul><li><p>" + up + ":</p><ul><li><p>ENV</p><ul><li><p>M1 <code>A</code>: per env" in n1
    assert insert_notes(n1, "Configuration Notes", "api-service", "ENV", ["`A`: per env"], ["M1"])[1] == []
    real = ('<h2>Configuration Notes</h2><ul><li><p>svc-x:</p><ul><li><p>ENV</p></li></ul></li>'
            '<li><p>' + up + '</p><ul><li><p>MIGRATION</p><ul><li><p>old</p></li></ul></li></ul></li></ul><h2>Next</h2>')
    n2, _, _ = insert_notes(real, "Configuration Notes", "api-service", "MIGRATION", ["m &amp; n"], ["M"])
    assert n2.index("m &amp;amp; n") > n2.index("old") and n2.count("MIGRATION") == 1
    n3, _, _ = insert_notes(n2, "Configuration Notes", "api-service", "ENV", ["e"], ["M"])
    assert n3.count("<p>ENV</p>") == 2 and n3.index("<p>M e</p>") > n3.index(up) and n3.index("e</p>") < n3.index("Next")
    n4, _, _ = insert_notes(real, "Configuration Notes", "svc-x", "ENV", ["g"], ["M"])
    assert "<p>ENV</p><ul><li><p>M g</p></li></ul></li>" in n4
    assert insert_notes(n3, "Configuration Notes", "api-service", "ENV", ["e"], ["M"])[1] == []
    print("self-test ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
