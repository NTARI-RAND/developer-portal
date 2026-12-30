#!/usr/bin/env python3
"""Key check for NTARI-RAND: before archive uploads and before merges.

Looks for passwords, tokens and private keys.

  check-keys.py REPO.git [REPO.git ...]
      Before an upload: EVERYTHING a full-history bundle would publish, that is
      every file version, commit message and tag reachable from any ref of a
      bare repository, pull request refs included.

  check-keys.py --pr REPO NUMBER[@COMMIT] [NUMBER[@COMMIT] ...]
      Before a merge: every file version and commit message the pull request
      would add to its base branch, also those a later commit in it removes. The
      code is fetched into a temporary folder as data. It is never checked out
      or run. Merge only the commit id that the check prints. With @COMMIT it is
      an error if the pull request has moved on to another commit.

Exit 0 = clean, 1 = key found, 2 = error. Callers must treat every exit code
except 0 as "do not upload" or "do not merge".
Found values are never printed: only a masked start, the length and a SHA-256
prefix. Values a person has reviewed (dead keys, examples) are listed by SHA-256
in key-check-reviewed.json next to this file, and do not block.

Limit: it knows the common key formats and values assigned to names such as
"password" or "secret". It cannot recognise a key that looks like plain text.
"""
import concurrent.futures as cf
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REVIEWED = os.path.join(HERE, "key-check-reviewed.json")

# name, literal that must be present (cheap first test), pattern (group 1 = value)
FORMATS = [
    ("aws-access-key", [b"AKIA", b"ASIA"], rb"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b"),
    ("github-token", [b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_"], rb"\b(gh[pousr]_[A-Za-z0-9]{36,})"),
    ("github-pat", [b"github_pat_"], rb"\b(github_pat_[A-Za-z0-9_]{50,})"),
    ("gitlab-token", [b"glpat-"], rb"\b(glpat-[A-Za-z0-9_\-.]{20,})"),
    ("bitbucket-token", [b"ATATT", b"ATBB"], rb"\b(ATATT3[A-Za-z0-9_\-=]{50,}|ATBB[A-Za-z0-9]{28,})"),
    ("slack-token", [b"xox", b"xapp-"], rb"\b(xox[abeoprs]-[A-Za-z0-9-]{20,}|xapp-\d-[A-Za-z0-9-]{20,})"),
    ("slack-webhook", [b"hooks.slack.com"], rb"(hooks\.slack\.com/(?:services|workflows)/T[A-Za-z0-9]+/[A-Za-z0-9/]{20,})"),
    ("discord-webhook", [b"/api/webhooks/"], rb"(discord(?:app)?\.com/api/webhooks/\d{15,}/[A-Za-z0-9_\-]{40,})"),
    ("stripe-key", [b"sk_live_", b"rk_live_", b"sk_test_", b"rk_test_", b"whsec_"], rb"\b((?:[sr]k_(?:live|test)_|whsec_)[A-Za-z0-9]{20,})"),
    ("google-api-key", [b"AIza"], rb"\b(AIza[0-9A-Za-z_\-]{35})(?![0-9A-Za-z_\-])"),
    ("google-oauth-secret", [b"GOCSPX-"], rb"\b(GOCSPX-[A-Za-z0-9_\-]{20,})"),
    ("google-refresh-token", [b"1//0"], rb"\b(1//0[A-Za-z0-9_\-]{40,})"),
    ("anthropic-key", [b"sk-ant-"], rb"\b(sk-ant-[A-Za-z0-9_\-]{30,})"),
    ("openai-key", [b"sk-proj-", b"T3BlbkFJ"], rb"\b(sk-(?:proj-)?[A-Za-z0-9_\-]{20,}T3BlbkFJ[A-Za-z0-9_\-]{20,})"),
    ("huggingface-token", [b"hf_"], rb"\b(hf_[A-Za-z0-9]{34})\b"),
    ("npm-token", [b"npm_"], rb"\b(npm_[A-Za-z0-9]{36})\b"),
    ("pypi-token", [b"pypi-AgE"], rb"\b(pypi-AgE[A-Za-z0-9_\-]{50,})"),
    ("sendgrid-key", [b"SG."], rb"\b(SG\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{30,})"),
    ("digitalocean-token", [b"dop_v1_"], rb"\b(dop_v1_[a-f0-9]{64})\b"),
    ("tailscale-key", [b"tskey-"], rb"\b(tskey-[a-z]+-[A-Za-z0-9\-]{20,})"),
    ("appsync-key", [b"da2-"], rb"\b(da2-[a-z0-9]{26})\b"),
    ("age-key", [b"AGE-SECRET-KEY-1"], rb"(AGE-SECRET-KEY-1[0-9A-Z]{58})"),
    ("private-key", [b"PRIVATE KEY"], rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----((?:\\[rn]|[\s\"'+,])*[A-Za-z0-9+/=][A-Za-z0-9+/=\s\\\"',:.()\-]{60,}?)-----END"),
]
FORMATS = [(n, lits, re.compile(p)) for n, lits, p in FORMATS]

# A password inside an address: scheme://user:PASSWORD@host
URL_SCHEME = re.compile(rb"(?:mongodb(?:\+srv)?|postgres(?:ql)?|mysql|mariadb|rediss?|amqps?|smtps?|https?|ftp)$")
URL_REST = re.compile(rb"://[^\s:/@\"'<>{}$%]{0,64}:([^\s/@\"'<>{}$%`\\]{6,128})@[A-Za-z0-9.\-]+")

# A value given to a name such as "password": must also look random.
NAMES = [b"passw", b"passphrase", b"secret", b"token", b"api_key", b"api-key", b"apikey", b"access_key", b"access-key", b"accesskey",
         b"private_key", b"private-key", b"privatekey", b"credential"]
NAMED = re.compile(
    rb"[\w\-]{4,40}[\"']?[ \t]{0,4}(?::=|=>|[:=])[ \t]{0,4}(?:[\"'`]([A-Za-z0-9+/_\-=.!@#%^&*]{16,200})[\"'`]|([A-Za-z0-9+/_\-=]{20,200})[ \t]*(?:[\r\n]|$))"
)
PLACEHOLDER = re.compile(rb"(?i)example|sample|placeholder|change[_\-]?me|your[_\-]|dummy|fake|xxxx|redacted|123456789|abcdef|test[_\-]|[_\-]test|localhost|process\.env|os\.environ|getenv")


def entropy(v):
    return -sum(c / len(v) * math.log2(c / len(v)) for c in (v.count(b) for b in set(v)))


def looks_random(v):
    """Digits and letters mixed, high entropy, and not an identifier or a path."""
    if not (re.search(rb"\d", v) and re.search(rb"[A-Za-z]", v)):
        return False
    if v.count(b"/") > 2 or v.count(b".") > 2 or PLACEHOLDER.search(v):
        return False
    if re.fullmatch(rb"[0-9a-fA-F]+", v):
        return len(v) >= 32 and entropy(v) >= 3.0
    return entropy(v) >= 3.7


def positions(data, literal):
    at = data.find(literal)
    while at != -1:
        yield at
        at = data.find(literal, at + len(literal))


def scan(data):
    for name, lits, rx in FORMATS:
        if any(l in data for l in lits):
            for m in rx.finditer(data):
                value = m.group(1)
                if name == "private-key":
                    value = re.sub(rb"\\[rn]|[\s\"'+,\\]", b"", value)
                yield name, value
    if b"@" in data:
        for at in positions(data, b"://"):
            m = URL_REST.match(data, at)
            if m and URL_SCHEME.search(data[max(0, at - 12):at]) and not PLACEHOLDER.search(m.group(0)):
                yield "url-password", m.group(1)
    lower = data.lower()
    for literal in NAMES:
        for at in positions(lower, literal):
            m = NAMED.match(data, at)
            if m:
                value = m.group(1) or m.group(2)
                if looks_random(value):
                    yield "named-secret", value


def git(repo, *args, **kw):
    return subprocess.run(["git", "-C", repo, *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw).stdout


CHUNK = 48 << 20  # bytes of content per piece of work


def list_repo(repo, revs=("--all",), tip="HEAD"):
    """Every object that `revs` reaches, cut into pieces. --all = what a full bundle holds."""
    paths = {}
    for line in git(repo, "rev-list", "--objects", *revs).splitlines():
        oid, _, path = line.partition(b" ")
        paths.setdefault(oid, path)
    # Annotated tags are objects too, and rev-list leaves out the unnamed ones.
    tags = git(repo, "for-each-ref", "--format=%(objectname) %(objecttype)") if "--all" in revs else b""
    for line in tags.splitlines():
        oid, _, kind = line.partition(b" ")
        if kind == b"tag":
            paths.setdefault(oid, b"(tag)")
    if not paths:
        raise RuntimeError("no objects found")
    with tempfile.TemporaryFile() as ids:
        ids.write(b"\n".join(paths) + b"\n")
        ids.seek(0)
        info = subprocess.run(["git", "-C", repo, "cat-file", "--batch-check"], stdin=ids, stdout=subprocess.PIPE, check=True).stdout.splitlines()
    pieces, piece, total, count = [], [], 0, 0
    for line in info:
        part = line.split()
        if len(part) != 3 or part[1] == b"missing":
            raise RuntimeError(f"unreadable object: {line!r}")
        if part[1] == b"tree":  # file names are checked through the path list
            continue
        piece.append((part[0], paths[part[0]]))
        total += int(part[2])
        count += int(part[2])
        if total >= CHUNK or len(piece) >= 4000:
            pieces.append(piece)
            piece, total = [], 0
    if piece:
        pieces.append(piece)
    if len(info) != len(paths):
        raise RuntimeError(f"listed {len(info)} of {len(paths)} objects")
    head = {l.split(b"\t")[0].split()[-1] for l in git(repo, "ls-tree", "-r", tip).splitlines()}
    names = [("path", rule, value) for rule, value in scan(b"\n".join(sorted(set(paths.values()))))]
    return pieces, head, names, len(paths), count


def scan_piece(repo, piece):
    """Read and check one piece. Raises unless every object in it was read in full."""
    hits = []
    # The id list goes through a file: a pipe on both ends can deadlock.
    with tempfile.TemporaryFile() as ids:
        ids.write(b"\n".join(oid for oid, _ in piece) + b"\n")
        ids.seek(0)
        proc = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], stdin=ids, stdout=subprocess.PIPE, bufsize=1 << 20)
        try:
            for oid, path in piece:
                header = proc.stdout.readline().split()
                if len(header) != 3 or header[0] != oid:
                    raise RuntimeError(f"unreadable object: {header!r}")
                data = proc.stdout.read(int(header[2]))
                proc.stdout.read(1)
                if len(data) != int(header[2]):
                    raise RuntimeError("object cut short")
                place = path.decode("utf-8", "replace") or f"({header[1].decode()} message)"
                hits += [(oid, place, rule, value) for rule, value in scan(data)]
        except BaseException:
            proc.kill()
            raise
        if proc.wait() != 0:
            raise RuntimeError("git cat-file failed")
    return hits


def reason(e):
    if isinstance(e, subprocess.CalledProcessError) and e.stderr:
        return e.stderr.decode("utf-8", "replace").strip()[:200]
    return f"{type(e).__name__}: {e}"


def scan_all(repos, workers, revs=("--all",), tip="HEAD"):
    """Yield (repo, found, objects, bytes, error). Any failure becomes an error for that repo."""
    with cf.ProcessPoolExecutor(workers) as pool:
        listed = {repo: pool.submit(list_repo, repo, revs, tip) for repo in repos}
        work = {}
        for repo in repos:
            try:
                pieces, head, names, objects, size = listed[repo].result()
                work[repo] = ([pool.submit(scan_piece, repo, p) for p in pieces], head, names, objects, size)
            except Exception as e:
                work[repo] = e
        for repo in repos:
            if isinstance(work[repo], Exception):
                yield repo, None, 0, 0, reason(work[repo])
                continue
            jobs, head, names, objects, size = work[repo]
            try:
                hits = [(None, "(file name)", rule, value) for _, rule, value in names]
                for j in jobs:
                    hits += j.result()
            except Exception as e:
                yield repo, None, 0, 0, reason(e)
                continue
            found = {}
            for oid, place, rule, value in hits:
                digest = hashlib.sha256(value).hexdigest()
                hit = found.setdefault(digest, {"rule": rule, "mask": value[:4].decode("latin-1") + "...", "len": len(value), "sha256": digest, "places": set(), "on_main": False})
                hit["places"].add(place)
                hit["on_main"] |= oid in head
            yield repo, found, objects, size, None


REMOTE = os.environ.get("KEYCHECK_REMOTE", "https://github.com/NTARI-RAND/{}.git")


def local_copies(repo):
    """Folders with copies of our repositories, from key-check-local.json if there is one. Saves download time only."""
    try:
        with open(os.path.join(HERE, "key-check-local.json"), encoding="utf-8") as f:
            places = json.load(f)["copies"]
    except (OSError, ValueError, KeyError):
        return []
    return [p for p in (c.format(repo) + "/objects" for c in places) if os.path.isdir(p)]


def check_pr(repo, number, reviewed, workers):
    """Return 0, 1 or 2 for one pull request."""
    number, _, expected = number.partition("@")
    label = f"{repo}#{number}"
    if not re.fullmatch(r"[A-Za-z0-9._-]+", repo) or not number.isdigit():
        print(f"key check: {label}: ERROR not a repo name and a number")
        return 2
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        try:
            subprocess.run(["git", "init", "-q", "--bare", tmp], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            # Borrow history from a local copy so that only the new part is downloaded.
            have = local_copies(repo)
            if have:
                with open(os.path.join(tmp, "objects", "info", "alternates"), "w", newline="\n") as f:
                    f.write("\n".join(have) + "\n")
            url = REMOTE.format(repo)
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            # HEAD is the repository's main branch, whatever its name is.
            git(tmp, "-c", "credential.helper=", "fetch", "-q", "--no-tags", url, f"+refs/pull/{number}/head:refs/pr/head", "+HEAD:refs/pr/base", env=env)
            head = git(tmp, "rev-parse", "refs/pr/head").decode().strip()
            if expected and expected != head:
                print(f"key check: {label}: ERROR the pull request is now at {head}, not {expected}")
                return 2
            count = int(git(tmp, "rev-list", "--count", "refs/pr/head", "^refs/pr/base"))
            if count == 0:
                print(f"key check: {label}: ERROR no new commits, already on the main branch?")
                return 2
            _, found, seen, size, error = next(scan_all([tmp], workers, ("refs/pr/head", "^refs/pr/base"), "refs/pr/head"))
        except Exception as e:
            error, found = reason(e), None
        if error:
            print(f"key check: {label}: ERROR {error}")
            return 2
        new = [h for d, h in found.items() if d not in reviewed]
        print(f"key check: {label}: {'BLOCKED' if new else 'clean'} at {head} ({count} commits, {seen} objects, {len(new)} new, {len(found) - len(new)} reviewed)")
        for h in new:
            places = sorted(h["places"])
            print(f"  {h['rule']} {h['mask']} len={h['len']} sha={h['sha256'][:12]} still in the latest version={'yes' if h['on_main'] else 'no'} in {places[0]}" + (f" +{len(places) - 1} more" if len(places) > 1 else ""))
        return 1 if new else 0


def main(argv):
    as_json = "--json" in argv
    repos = [a for a in argv if a != "--json"]
    if not repos:
        print(__doc__)
        return 2
    try:
        with open(REVIEWED, encoding="utf-8") as f:
            reviewed = json.load(f)["reviewed"]
    except FileNotFoundError:
        reviewed = {}
    except Exception as e:
        print(f"key check: ERROR cannot read {REVIEWED}: {e}")
        return 2

    status, out = 0, []
    # Half the processor at most, so the machine stays usable.
    workers = max(1, (os.cpu_count() or 2) // 2)
    if repos[0] == "--pr":
        if len(repos) < 3:
            print(__doc__)
            return 2
        return max(check_pr(repos[1], n, reviewed, workers) for n in repos[2:])
    for repo, found, seen, size, error in scan_all(repos, workers):
        name = os.path.basename(repo.rstrip("/\\"))
        if error:
            status = 2
            print(f"key check: {name}: ERROR {error}")
            continue
        new = [h for d, h in found.items() if d not in reviewed]
        print(f"key check: {name}: {'BLOCKED' if new else 'clean'} ({seen} objects, {size >> 20} MB, {len(new)} new, {len(found) - len(new)} reviewed)")
        for h in sorted(new, key=lambda h: (h["rule"], h["sha256"])):
            places = sorted(h["places"])
            print(f"  {h['rule']} {h['mask']} len={h['len']} sha={h['sha256'][:12]} main={'yes' if h['on_main'] else 'no'} in {places[0]}" + (f" +{len(places) - 1} more" if len(places) > 1 else ""))
            out.append({"repo": name, **h, "places": places})
        if new:
            status = max(status, 1)
    if as_json:
        with open("key-check-found.json", "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
