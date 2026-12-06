"""Tells the Slack channel #rehyn-progress what was pushed to main, grouped by the part of the product it concerns.

Run by .github/workflows/progress.yml on every push to main: python3 ops/progress/progress.py. It reads the push from
GitHub's event file (the commits, their messages and changed files), so it needs no token and no AI: $0.00. The
message goes to SLACK_PROGRESS_WEBHOOK_URL; nothing is sent while that secret is unset, and Slack failing never fails
the run. Written in English for everyone in the workspace. Commit messages are cleaned of anything that looks like an
email address or a key before they are posted.

  python3 ops/progress/progress.py --dry-run <event.json>   prints the message instead of sending it
"""
import json
import os
import re
import sys
import time
import urllib.request

# Checked in this order; a commit goes to the category with the highest score (message words count most).
CATEGORIES = [
    ("Payments / Stripe", r"billing\.py|stripe", r"\bstripe\b|checkout|payment|subscription|refund|invoice|\bplan change|managed payments"),
    ("Credits and billing", r"credit\.py|monthly_runs|spend_credits", r"\bcredits?\b|top.?ups?|scenario limit|allowance"),
    ("AI scenario reports", r"pipeline\.py|prompts\.py|providers\.py|reuse\.py|evidence\.py|tools\.py|fixer_notes",
     r"\bscenario|\bnotes?\b|\bopus\b|\bsonnet\b|\bhaiku\b|\bmodes?\b|evidence|causal|shared answers?|perspectives?"),
    ("Data and sources", r"prices\.py|market\.py|newsfeed\.py|database\.py|library|data-library/|ingest/|sources|trending\.py|product_news",
     r"\bdata\b|prices?\b|\bfeeds?\b|\bnews\b|sources?\b|series|gdelt|eodhd|turso|backtest"),
    ("Servers and stability", r"render\.yaml|requirements\.txt|package(-lock)?\.json|Dockerfile|worker",
     r"\bserver|render\b|dependenc|memory|timeout|wake|deploy|upgrade|stability|crash"),
    ("Sign-in and accounts", r"access\.py|supabase/|auth", r"sign.?in|sign.?up|\baccounts?\b|access list|password|login|profile"),
    ("Pages and design", r"^src/|\.css$|\.jsx$|\.tsx$|^public/", r"\bpages?\b|button|layout|design|colou?rs?|icon|dropdown|menu|\btabs?\b|dark mode"),
    ("Monitoring and alerts", r"watchdog\.py|fixer\.py|staff\.py|alerts\.py|ops/staff/|ops/progress/|watch-live|staff-",
     r"monitor|alerts?\b|slack|watchdog|staff|health check"),
    ("Legal and compliance", r"terms|privacy|moderation\.py|policy|legal", r"\bterms\b|privacy|licen[cs]e|complian|gdpr|moderation|18\+|adviser"),
    ("Costs", r"cost", r"\bcosts? (of|per|a (day|month))|spend (cap|limit)|budget|\$\d+ a (day|month)|cheaper plan"),
]
SECRETS = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|\b(sk|rk|pk)_(live|test)_\w+|whsec_\w+|sk-ant-[\w-]+|sk-proj-[\w-]+|ghp_\w+|github_pat_\w+|"
                     r"re_\w{8}_\w+|sb_secret_\w+|https://hooks\.slack\.com/\S+|xox[abp]-[\w-]+")


def clean(text):
    return SECRETS.sub("[removed]", text)


def category(message, files, default):
    best, score = default, 0
    for name, paths, words in CATEGORIES:
        # Many files in one place must not outweigh what the message says the change is about.
        s = 3 * len(re.findall(words, message, re.I)) + min(2, sum(1 for f in files if re.search(paths, f, re.I)))
        if s > score:
            best, score = name, s
    return best


def summary(message, limit=None):
    """The commit's whole first line, cleaned; cut at a word with " ..." only when a limit is asked for."""
    line = clean(message.strip().splitlines()[0] if message.strip() else "(no message)")
    if limit is None or len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + " ..."


SECTION = 2900   # Slack refuses a section over 3,000 characters
BLOCKS = 50      # and a message over 50 blocks


def _pieces(row):
    """A row as it is, or, for one longer than a whole section, split at words into section-sized pieces."""
    if len(row) <= SECTION - 100:
        return [row]
    out, rest = [], row
    while len(rest) > SECTION - 100:
        cut = rest[:SECTION - 100].rsplit(" ", 1)[0]
        out.append(cut)
        rest = "  " + rest[len(cut):].lstrip()
    return out + [rest]


def _esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build(event, label, default):
    """(fallback text, blocks) for one push, or None when it carries no commits (a deleted branch, a tag)."""
    commits = [c for c in event.get("commits") or [] if c.get("distinct", True)]
    if not commits:
        return None
    groups = {}
    for c in commits:
        files = (c.get("added") or []) + (c.get("modified") or []) + (c.get("removed") or [])
        groups.setdefault(category(c.get("message", ""), files, default), []).append(c)
    order = [name for name, _, _ in CATEGORIES] + [default]
    who = ", ".join(dict.fromkeys((c.get("author") or {}).get("name") or "someone" for c in commits))
    n = len(commits)
    title = f"{label}: {n} change{'s' if n > 1 else ''} pushed"
    when = time.strftime("%d %b %H:%M UTC", time.gmtime())
    compare = event.get("compare") or ""
    where = f"By {_esc(who)}, {when}" + (f", <{compare}|see all changes>" if compare else "")
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
              {"type": "context", "elements": [{"type": "mrkdwn", "text": where}]}]
    # The notification text stays short: the title and how many changes each part had.
    fallback = title + ". " + ", ".join(f"{name}: {len(groups[name])}" for name in dict.fromkeys(order) if name in groups)
    # Every commit's whole first line. A group too long for one section goes on in the next, under the same heading;
    # one block is kept back for the note on what did not fit in Slack's 50.
    sections, shown = [], 0
    full = False
    for name in dict.fromkeys(order):
        if name not in groups or full:
            continue
        text = f"*{name}*"
        for c in groups[name]:
            row = f"- <{c.get('url', '')}|{c.get('id', '')[:7]}> {_esc(summary(c.get('message', '')))}"
            before, done = text, len(sections)
            for piece in _pieces(row):
                if len(text) + 1 + len(piece) > SECTION:
                    if len(blocks) + len(sections) + 2 >= BLOCKS:
                        full = True
                        break
                    sections.append(text)
                    text = f"*{name}*"
                text += "\n" + piece
            if full:
                # A commit is shown whole or not at all: undo the part of it already laid out.
                del sections[done:]
                text = before
                break
            shown += 1
        if text != f"*{name}*":
            sections.append(text)
    blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": t}} for t in sections]
    if shown < n:
        more = f"And {n - shown} more change{'s' if n - shown > 1 else ''}" + (f": <{compare}|see all changes>." if compare else ".")
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": more}]})
    return fallback[:SECTION], blocks


def post(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "rehyn-progress"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001 - no answer is a result
        return 0


def main(argv):
    dry = "--dry-run" in argv
    path = next((a for a in argv[1:] if not a.startswith("--")), os.environ.get("GITHUB_EVENT_PATH", ""))
    with open(path, encoding="utf-8") as f:
        event = json.load(f)
    built = build(event, os.environ.get("PROGRESS_LABEL", "Rehyn Markets"), os.environ.get("PROGRESS_DEFAULT", "Servers and stability"))
    if not built:
        print("No commits in this push; nothing to post.")
        return 0
    text, blocks = built
    if dry:
        print(json.dumps({"text": text, "blocks": blocks}, indent=1, ensure_ascii=False))
        return 0
    url = os.environ.get("SLACK_PROGRESS_WEBHOOK_URL", "").strip()
    if not url:
        print("SLACK_PROGRESS_WEBHOOK_URL is not set; nothing was posted.")
        return 0
    status = post(url, {"text": text, "blocks": blocks})
    if status not in (200, 201, 202, 204):
        status = post(url, {"text": text})   # plain text when Slack refuses the layout
    print("Posted to Slack." if status in (200, 201, 202, 204) else f"::warning::Could not post to Slack: {status or 'no answer'}.")
    return 0   # Slack never fails the run


if __name__ == "__main__":
    sys.exit(main(sys.argv))
