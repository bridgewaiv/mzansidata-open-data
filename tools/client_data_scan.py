#!/usr/bin/env python3
"""BridgeWaiv client data scan (standard library only).

Implements Head: IT Security's client data rule (security/client-data-rule.md).

  scan             Layer 1 pattern scan (CI) plus optional Layer 2 denylist (local).
  denylist-build   Build a salted-hash denylist from a names file (local only).
  shape            Layer 2 shape check, invented series against real series (local only).

Hard rule: matched values are never printed in full. Output is file, line, rule and a
masked value. The shape check prints pass or fail and counts only.
"""
import argparse
import csv
import fnmatch
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import subprocess
import sys
import zipfile
from collections import Counter
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "config.json")

RULE_TEXT = {
    "sa_id": "SA ID number (13 digits, Luhn, valid date)",
    "phone": "SA phone number outside allowlist",
    "email": "email outside allowlist",
    "bank_account": "10 to 11 digit number next to account or bank word",
    "card": "16 digit card number passing Luhn",
    "data_file": "data file above row limit (reviewer check)",
    "denylist": "token matches client denylist (Layer 2)",
}

# ----------------------------------------------------------------- helpers


def mask(value):
    """Mask the middle of a value. Never returns more than 4 original characters."""
    v = value.strip()
    n = len(v)
    if n <= 4:
        return "*" * n
    keep = 2 if n >= 8 else 1
    return v[:keep] + "*" * (n - 2 * keep) + v[-keep:]


def mask_phrase(phrase):
    return " ".join(w[:1] + "*" * (len(w) - 1) for w in phrase.split())


def luhn_ok(digits):
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def valid_yymmdd(s):
    yy, mm, dd = int(s[0:2]), int(s[2:4]), int(s[4:6])
    for century in (1900, 2000):
        try:
            date(century + yy, mm, dd)
            return True
        except ValueError:
            pass
    return False


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_config(path=None):
    with open(path or DEFAULT_CONFIG, "r", encoding="utf-8") as fh:
        return json.load(fh)


def inside_git_worktree(path):
    d = os.path.abspath(path if os.path.isdir(path) else os.path.dirname(path))
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return True
        parent = os.path.dirname(d)
        if parent == d:
            return False
        d = parent


# ----------------------------------------------------------------- denylist (Layer 2)

TOKEN_RE = re.compile(r"[a-z0-9]+")


def _norm_phrase(text):
    return " ".join(TOKEN_RE.findall(text.lower()))


def _h(salt, phrase):
    return hmac.new(salt, phrase.encode("utf-8"), hashlib.sha256).hexdigest()


def build_denylist(names_path, out_path):
    """Build a salted-hash denylist. Returns counts only."""
    if inside_git_worktree(out_path):
        raise SystemExit("refused: denylist output must be outside any git repo")
    salt = secrets.token_bytes(32)
    hashes, sizes, dropped, total = set(), set(), 0, 0
    with open(names_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            total += 1
            phrase = _norm_phrase(line)
            words = phrase.split()
            if not words or (len(words) == 1 and len(words[0]) < 4) or len(words) > 4:
                dropped += 1
                continue
            hashes.add(_h(salt, phrase))
            sizes.add(len(words))
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "salt": salt.hex(), "ngrams": sorted(sizes),
                   "hashes": sorted(hashes)}, fh)
    return {"entries_read": total, "entries_stored": len(hashes), "entries_dropped": dropped}


class Denylist:
    def __init__(self, path):
        if inside_git_worktree(path):
            raise SystemExit("refused: the denylist must be kept outside any git repo")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.salt = bytes.fromhex(data["salt"])
        self.sizes = [int(n) for n in data["ngrams"]]
        self.hashes = set(data["hashes"])
        self._base = hmac.new(self.salt, b"", hashlib.sha256)

    def scan(self, text):
        toks = TOKEN_RE.findall(text.lower())
        hits = []
        for n in self.sizes:
            for i in range(len(toks) - n + 1):
                phrase = " ".join(toks[i:i + n])
                h = self._base.copy()
                h.update(phrase.encode("utf-8"))
                if h.hexdigest() in self.hashes:
                    hits.append(mask_phrase(phrase))
        return hits


# ----------------------------------------------------------------- Layer 1 rules

# A digit run touching a decimal point is a measurement, not an identifier, so every
# numeric rule refuses runs that sit inside a decimal number.
# Digit runs touching hex letters (a to f) are parts of hashes and ids, not identifiers.
_PRE = r"(?<!\d)(?<!\d\.)(?<![a-fA-F])"
_POST = r"(?!\d)(?!\.\d)(?![a-fA-F])"
HEX_RUN_RE = re.compile(r"[0-9a-fA-F]{32,}")
ID_RE = re.compile(_PRE + r"(\d{6})[ -]?(\d{4})[ -]?(\d{3})" + _POST)
CARD_RE = re.compile(_PRE + r"\d{4}(?:[ -]?\d{4}){3}" + _POST)
PHONE_RE = re.compile(r"(?<![\w+])(?<!\d\.)(?:\+27[ -]?|0027[ -]?|0)([6-8]\d)[ -]?(\d{3})[ -]?(\d{4})" + _POST)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
ACCT_RE = re.compile(_PRE + r"\d{10,11}" + _POST)


class Scanner:
    def __init__(self, cfg, denylist=None, repo_name=None):
        self.cfg = cfg
        allow = {k.lower(): v for k, v in cfg.get("data_file_allow_paths", {}).items()}
        self.data_allow = [p.replace("\\", "/") for p in allow.get((repo_name or "").lower(), [])]
        self.deny = denylist
        self.on = {r for r, v in cfg["rules"].items() if v}
        self.allow_hash = {r: set(v) for r, v in cfg.get("allow_value_sha256", {}).items()}
        self.email_domains = [d.lower() for d in cfg["email_allow_domains"]]
        self.email_tlds = {t.lower() for t in cfg["email_allow_tlds"]}
        self.email_addrs = {a.lower() for a in cfg["email_allow_addresses"]}
        self.email_ignore_tlds = {t.lower() for t in cfg["email_ignore_tlds"]}
        self.phone_allow = {re.sub(r"\D", "", p) for p in cfg["phone_allow_numbers"]}
        self.placeholders = cfg["phone_placeholder_substrings"]
        self.cards_allow = set(cfg["card_allow_numbers"])
        kws = "|".join(re.escape(k) for k in cfg["bank_keywords"])
        self.bank_kw = re.compile(r"(?<![a-z])(?:" + kws + r")s?(?![a-z])", re.I)
        self.window = int(cfg["bank_proximity_chars"])
        self.exts = {e.lower() for e in cfg["data_file_extensions"]}
        self.max_rows = int(cfg["data_file_max_rows"])
        self.ignore_dirs = set(cfg["ignore_dirs"])
        self.ignore_files = set(cfg["ignore_files"])
        self.ignore_paths = cfg["ignore_paths"]

    def _allowed(self, rule, normalised):
        return sha(normalised) in self.allow_hash.get(rule, ())

    def ignored(self, rel):
        rel = rel.replace("\\", "/")
        if os.path.basename(rel) in self.ignore_files:
            return True
        if any(p in self.ignore_dirs for p in rel.split("/")[:-1]):
            return True
        return any(fnmatch.fnmatch(rel, g) for g in self.ignore_paths)

    def scan_line(self, line):
        """Return a list of (rule, raw_value). Raw values never leave this module unmasked."""
        out = []
        hex_spans = [m.span() for m in HEX_RUN_RE.finditer(line)]

        def in_hex(m):
            return any(a <= m.start() and m.end() <= b for a, b in hex_spans)

        if "sa_id" in self.on:
            for m in ID_RE.finditer(line):
                if in_hex(m):
                    continue
                d = m.group(1) + m.group(2) + m.group(3)
                if luhn_ok(d) and valid_yymmdd(d) and not self._allowed("sa_id", d):
                    out.append(("sa_id", m.group(0)))
        if "card" in self.on:
            for m in CARD_RE.finditer(line):
                if in_hex(m):
                    continue
                d = re.sub(r"\D", "", m.group(0))
                if luhn_ok(d) and d not in self.cards_allow and not self._allowed("card", d):
                    out.append(("card", m.group(0)))
        if "phone" in self.on:
            for m in PHONE_RE.finditer(line):
                if in_hex(m):
                    continue
                g1, g2, g3 = m.group(1), m.group(2), m.group(3)
                national = "0" + g1 + g2 + g3
                tail = g2 + g3
                if any(p in tail for p in self.placeholders):
                    continue
                if national in self.phone_allow or self._allowed("phone", national):
                    continue
                out.append(("phone", m.group(0)))
        if "email" in self.on:
            for m in EMAIL_RE.finditer(line):
                addr, domain = m.group(0).lower(), m.group(1).lower()
                tld = domain.rsplit(".", 1)[-1]
                if tld in self.email_ignore_tlds or tld in self.email_tlds:
                    continue
                if addr in self.email_addrs or self._allowed("email", addr):
                    continue
                if any(domain == d or domain.endswith("." + d) for d in self.email_domains):
                    continue
                out.append(("email", m.group(0)))
        if "bank_account" in self.on:
            for m in ACCT_RE.finditer(line):
                if in_hex(m):
                    continue
                lo, hi = max(0, m.start() - self.window), min(len(line), m.end() + self.window)
                near = line[lo:m.start()] + " " + line[m.end():hi]
                if self.bank_kw.search(near) and not self._allowed("bank_account", m.group(0)):
                    out.append(("bank_account", m.group(0)))
        if self.deny is not None:
            for masked in self.deny.scan(line):
                out.append(("denylist", masked))
        return out


# ----------------------------------------------------------------- data file row counting


def count_rows(path, ext, cfg, size):
    """Return (rows or None, note). None means rows are not countable."""
    try:
        if ext == ".parquet":
            return None, "parquet"
        if ext == ".xlsx":
            with zipfile.ZipFile(path) as zf:
                best = 0
                for info in zf.infolist():
                    if re.match(r"xl/worksheets/[^/]+\.xml$", info.filename):
                        if info.file_size > 200_000_000:
                            return None, "xlsx too large to count"
                        best = max(best, zf.read(info).count(b"<row "))
                return best, ""
        if size > cfg["max_file_bytes"] * 5:
            return None, "too large to count"
        if ext == ".json":
            with open(path, "rb") as fh:
                raw = fh.read()
            try:
                data = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(data, list):
                    return len(data), ""
                if isinstance(data, dict):
                    lens = [len(v) for v in data.values() if isinstance(v, list)]
                    return (max(lens) if lens else 1), ""
            except ValueError:
                pass
            return sum(1 for ln in raw.split(b"\n") if ln.strip()), ""
        with open(path, "rb") as fh:
            lines = sum(1 for ln in fh if ln.strip())
        if ext in (".csv", ".tsv"):
            lines = max(0, lines - 1)
        return lines, ""
    except (OSError, zipfile.BadZipFile):
        return None, "unreadable"


# ----------------------------------------------------------------- scan engine


class Result:
    def __init__(self):
        self.findings = []
        self.counts = Counter()
        self.files = 0
        self.skipped_binary = 0
        self.skipped_big = 0
        self.seen = set()

    def add(self, rule, path, line, masked, commit=None, dedupe=None):
        if dedupe is not None:
            key = (path, rule, dedupe)
            if key in self.seen:
                return
            self.seen.add(key)
        self.counts[rule] += 1
        self.findings.append((path, line, rule, masked, commit))


def _scan_text_lines(sc, res, path, lines, commit=None, dedupe_values=False):
    for lineno, text in lines:
        for rule, raw in sc.scan_line(text):
            res.add(rule, path, lineno, mask(raw) if rule != "denylist" else raw, commit,
                    dedupe=sha(raw) if dedupe_values else None)


def _data_file_check(sc, res, path, abs_path, rows_hint=None, binary_added=False, commit=None):
    ext = os.path.splitext(path)[1].lower()
    if "data_file" not in sc.on or ext not in sc.exts:
        return
    norm = path.replace("\\", "/")
    if any(p == "*" or norm.startswith(p) for p in sc.data_allow):
        return  # allowed data file: still scanned for personal data by the line rules
    rows, note = None, ""
    if abs_path and os.path.isfile(abs_path):
        rows, note = count_rows(abs_path, ext, sc.cfg, os.path.getsize(abs_path))
        if ext == ".parquet":
            if os.path.getsize(abs_path) >= sc.cfg["parquet_min_bytes"]:
                res.add("data_file", path, None, "parquet, rows not countable", commit)
            return
    elif rows_hint is not None:
        rows = rows_hint
    elif binary_added:
        res.add("data_file", path, None, "binary data file added, rows not countable", commit)
        return
    if rows is None:
        if note:
            res.add("data_file", path, None, "rows not countable (%s)" % note, commit)
        return
    if rows > sc.max_rows:
        res.add("data_file", path, None, "rows=%d limit=%d" % (rows, sc.max_rows), commit)


def _xlsx_text_lines(path):
    """Yield (ordinal, text) for shared strings and worksheet rows, tags stripped."""
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.file_size > 200_000_000:
                    continue
                name = info.filename
                if name == "xl/sharedStrings.xml":
                    xml = zf.read(info).decode("utf-8", errors="replace")
                    for i, s in enumerate(re.findall(r"<t[^>]*>(.*?)</t>", xml, re.S), 1):
                        yield i, s
                elif re.match(r"xl/worksheets/[^/]+\.xml$", name):
                    xml = zf.read(info).decode("utf-8", errors="replace")
                    for i, row in enumerate(xml.split("<row ")[1:], 1):
                        yield i, re.sub(r"<[^>]+>", "|", row)
    except (OSError, zipfile.BadZipFile):
        return


def scan_file(sc, res, abs_path, rel):
    res.files += 1
    ext = os.path.splitext(rel)[1].lower()
    size = os.path.getsize(abs_path)
    if sc.deny is not None:
        for masked in sc.deny.scan(rel.replace("/", " ")):
            res.add("denylist", rel, None, masked)
    _data_file_check(sc, res, rel, abs_path)
    if ext == ".xlsx":
        _scan_text_lines(sc, res, rel, _xlsx_text_lines(abs_path))
        return
    if size > sc.cfg["max_file_bytes"]:
        res.skipped_big += 1
        return
    with open(abs_path, "rb") as fh:
        head = fh.read(8192)
        if b"\x00" in head:
            res.skipped_binary += 1
            return
        fh.seek(0)
        _scan_text_lines(sc, res, rel,
                         ((i, ln.decode("utf-8", errors="replace"))
                          for i, ln in enumerate(fh, 1)))


def scan_paths(sc, paths):
    res = Result()
    for root in paths:
        if os.path.isfile(root):
            scan_file(sc, res, root, os.path.basename(root))
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in sc.ignore_dirs)
            for fn in sorted(filenames):
                abs_path = os.path.join(dirpath, fn)
                rel = os.path.relpath(abs_path, root).replace("\\", "/")
                if sc.ignored(rel) or os.path.islink(abs_path):
                    continue
                scan_file(sc, res, abs_path, rel)
    return res


# ----------------------------------------------------------------- git modes (diff and history)


def _git_stream(repo, args):
    cmd = ["git", "-c", "core.quotepath=false", "-C", repo] + args
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for raw in proc.stdout:
        yield raw.decode("utf-8", errors="replace").rstrip("\n").rstrip("\r")
    err = proc.stderr.read().decode("utf-8", errors="replace")
    proc.stdout.close()
    proc.stderr.close()
    if proc.wait() != 0:
        last = err.strip().splitlines()[-1] if err.strip() else "no detail"
        raise SystemExit("git failed: " + last)


def parse_git_diff(lines):
    """Yield dicts: path, commit, is_new, binary, added [(lineno, text)]."""
    commit, cur, in_hunk, lineno = None, None, False, 0

    def flush():
        return cur if cur and cur["path"] else None

    for ln in lines:
        if ln.startswith("commit:"):
            f = flush()
            if f:
                yield f
            cur, commit = None, ln[7:19]
            continue
        if ln.startswith("diff --git "):
            f = flush()
            if f:
                yield f
            cur = {"path": None, "commit": commit, "is_new": False, "binary": False, "added": []}
            in_hunk = False
            continue
        if cur is None:
            continue
        if not in_hunk:
            if ln.startswith("new file mode"):
                cur["is_new"] = True
            elif ln.startswith("+++ "):
                p = ln[4:].split("\t")[0]
                cur["path"] = p[2:] if p.startswith("b/") else None
            elif ln.startswith("Binary files "):
                m = re.search(r" and b/(.*) differ$", ln)
                if m:
                    cur["path"], cur["binary"] = m.group(1), True
            elif ln.startswith("@@"):
                in_hunk = True
        if ln.startswith("@@"):
            in_hunk = True
            m = re.match(r"@@ -\S+ \+(\d+)", ln)
            lineno = int(m.group(1)) if m else 0
            continue
        if in_hunk and ln.startswith("+"):
            cur["added"].append((lineno, ln[1:]))
            lineno += 1
    f = flush()
    if f:
        yield f


def scan_git(sc, repo, args, history):
    res = Result()
    for item in parse_git_diff(_git_stream(repo, args)):
        path = item["path"]
        if sc.ignored(path):
            continue
        res.files += 1
        abs_path = os.path.join(repo, path)
        if sc.deny is not None:
            for masked in sc.deny.scan(path.replace("/", " ")):
                res.add("denylist", path, None, masked, item["commit"] if history else None,
                        dedupe=masked if history else None)
        commit = item["commit"] if history else None
        _scan_text_lines(sc, res, path, item["added"], commit, dedupe_values=history)
        if item["is_new"]:
            ext = os.path.splitext(path)[1].lower()
            if history:
                text_ext = ext in (".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".sql")
                _data_file_check(sc, res, path, None,
                                 rows_hint=len(item["added"]) if text_ext and not item["binary"] else None,
                                 binary_added=item["binary"], commit=commit)
            else:
                _data_file_check(sc, res, path, abs_path, binary_added=item["binary"])
        # xlsx added or changed: scan cell text from the working tree (diff mode only)
        if not history and path.lower().endswith(".xlsx") and os.path.isfile(abs_path):
            _scan_text_lines(sc, res, path, _xlsx_text_lines(abs_path))
    return res


GIT_FLAGS = ["--no-color", "--no-ext-diff", "--no-textconv", "-U0", "--diff-filter=AMR"]


def scan_diff(sc, repo, rng):
    return scan_git(sc, repo, ["diff"] + GIT_FLAGS + [rng, "--"], history=False)


def scan_history(sc, repo):
    return scan_git(sc, repo, ["log", "-p", "--all", "--format=commit:%H"] + GIT_FLAGS, history=True)


# ----------------------------------------------------------------- shape check (Layer 2)


def to_num(s):
    s = s.strip().replace(" ", "").replace(" ", "")
    s = s.lstrip("Rr$€£")
    if s.count(",") == 1 and "." not in s:
        s = s.replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        f = float(s)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def pearson(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(sxx * syy)


def _read_csv(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    if not rows:
        return [], []
    return [h.strip().lower() for h in rows[0]], rows[1:]


def shape_check(invented_path, real_path, key=None, skip=(), corr_max=0.9,
                near_share_max=0.05, near_tol=0.02, min_pairs=5):
    """Compare same-named columns. Returns counts only, never values."""
    ih, irows = _read_csv(invented_path)
    rh, rrows = _read_csv(real_path)
    skip = {s.strip().lower() for s in skip}
    key = key.strip().lower() if key else None
    if key and (key not in ih or key not in rh):
        raise SystemExit("key column missing in one of the files")
    if key:
        real_by_key = {r[rh.index(key)]: r for r in rrows if len(r) > rh.index(key)}
        pairs_rows = [(r, real_by_key[r[ih.index(key)]]) for r in irows
                      if len(r) > ih.index(key) and r[ih.index(key)] in real_by_key]
    else:
        pairs_rows = list(zip(irows, rrows))
    compared, failed_cols, corr_fail, near_fail = 0, [], 0, 0
    for ci, name in enumerate(ih):
        if name not in rh or name in skip or name == key:
            continue
        ri = rh.index(name)
        xs, ys = [], []
        for ir, rr in pairs_rows:
            if ci < len(ir) and ri < len(rr):
                a, b = to_num(ir[ci]), to_num(rr[ri])
                if a is not None and b is not None:
                    xs.append(a)
                    ys.append(b)
        if len(xs) < min_pairs:
            continue
        compared += 1
        r = pearson(xs, ys)
        corr_bad = r is not None and r > corr_max
        near = sum(1 for a, b in zip(xs, ys) if (abs(a - b) <= near_tol * abs(b) if b != 0 else a == 0))
        near_bad = near / len(xs) > near_share_max
        if corr_bad:
            corr_fail += 1
        if near_bad:
            near_fail += 1
        if corr_bad or near_bad:
            failed_cols.append(ci + 1)
    return {"columns_compared": compared, "columns_failed": len(failed_cols),
            "failed_by_correlation": corr_fail, "failed_by_near_match": near_fail,
            "failed_invented_column_numbers": failed_cols,
            "result": "FAIL" if failed_cols else "PASS"}


# ----------------------------------------------------------------- CLI


def render(res, as_json, counts_only, limit):
    total = sum(res.counts.values())
    if as_json:
        doc = {"files_scanned": res.files, "skipped_binary": res.skipped_binary,
               "skipped_too_big": res.skipped_big, "counts": dict(res.counts), "total": total,
               "result": "FAIL" if total else "PASS"}
        if not counts_only:
            doc["findings"] = [{"file": p, "line": ln, "rule": r, "masked": m, "commit": c}
                               for p, ln, r, m, c in res.findings[:limit]]
        print(json.dumps(doc, indent=2))
        return
    if not counts_only:
        for p, ln, r, m, c in res.findings[:limit]:
            loc = "%s:%s" % (p, ln) if ln else p
            print("%s  [%s]  %s%s" % (loc, r, m, ("  commit " + c) if c else ""))
        if len(res.findings) > limit:
            print("... %d more findings not shown" % (len(res.findings) - limit))
    print("files scanned: %d, skipped binary: %d, skipped too big: %d"
          % (res.files, res.skipped_binary, res.skipped_big))
    for rule in RULE_TEXT:
        if res.counts.get(rule):
            print("  %-13s %d  (%s)" % (rule, res.counts[rule], RULE_TEXT[rule]))
    print("RESULT: %s (%d findings)" % ("FAIL" if total else "PASS", total))


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="client_data_scan", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="Layer 1 pattern scan (plus Layer 2 denylist if given)")
    s.add_argument("paths", nargs="*", default=["."])
    s.add_argument("--config", default=None)
    s.add_argument("--diff", metavar="RANGE", help="scan only added lines, e.g. origin/main...HEAD")
    s.add_argument("--history", action="store_true", help="scan added lines in all commits")
    s.add_argument("--denylist", default=os.environ.get("CDS_DENYLIST"),
                   help="Layer 2 salted-hash denylist, kept outside repos (or env CDS_DENYLIST)")
    s.add_argument("--repo-name", default=os.environ.get("GITHUB_REPOSITORY"),
                   help="owner/name, selects data_file_allow_paths (default: env GITHUB_REPOSITORY)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--counts-only", action="store_true")

    b = sub.add_parser("denylist-build", help="build a salted-hash denylist from a names file")
    b.add_argument("--names", required=True)
    b.add_argument("--out", required=True)

    h = sub.add_parser("shape", help="Layer 2 shape check, invented against real (local only)")
    h.add_argument("--invented", required=True)
    h.add_argument("--real", required=True)
    h.add_argument("--key")
    h.add_argument("--skip-columns", default="", help="comma separated, for index or date columns")

    a = ap.parse_args(argv)
    if a.cmd == "denylist-build":
        out = build_denylist(a.names, a.out)
        print("denylist written: %(entries_stored)d stored, %(entries_dropped)d dropped, "
              "%(entries_read)d read" % out)
        return 0
    if a.cmd == "shape":
        r = shape_check(a.invented, a.real, a.key, a.skip_columns.split(",") if a.skip_columns else ())
        print("columns compared: %d" % r["columns_compared"])
        print("columns failed: %d (correlation %d, near match %d)"
              % (r["columns_failed"], r["failed_by_correlation"], r["failed_by_near_match"]))
        if r["failed_invented_column_numbers"]:
            print("failed invented column numbers: %s"
                  % ", ".join(map(str, r["failed_invented_column_numbers"])))
        print("RESULT: %s" % r["result"])
        return 1 if r["result"] == "FAIL" else 0

    cfg = load_config(a.config)
    deny = Denylist(a.denylist) if a.denylist else None
    sc = Scanner(cfg, deny, a.repo_name)
    try:
        if a.history or a.diff:
            repo = a.paths[0] if a.paths else "."
            res = scan_history(sc, repo) if a.history else scan_diff(sc, repo, a.diff)
        else:
            res = scan_paths(sc, a.paths)
    except SystemExit as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    render(res, a.json, a.counts_only, int(cfg["max_findings_printed"]))
    return 1 if sum(res.counts.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
