"""PC review queue for Marketa Trefilova's FastShare film preparation.

The server keeps its cases in state/film-review.json on main of
arkados/marketa-trefilova-to-prehrajto and reads answers from
rules/film-review.json there. This script mirrors the cases into a local
queue, hands batches to the PC inbox and publishes validated answers.
"""
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

PC = Path.home() / ".local/state/pocitac"
STATE = Path.home() / ".local/state/marketa-review"
REPO = STATE / "repo"
REMOTE = "https://github.com/arkados/marketa-trefilova-to-prehrajto.git"
CASES = "state/film-review.json"
RULES = "rules/film-review.json"
MARKER = "Markéta, interní kontrola"
LEASE = 1800
BATCH = 10
QUERY_MAX = 200


def valid_query(query):
    """Same rule as the server (film_review.py): printable, bounded, no URL."""
    return 0 < len(query) <= QUERY_MAX and query.isprintable() and "://" not in query


def database(path):
    db = sqlite3.connect(path, timeout=30)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS schedule (id INTEGER PRIMARY KEY, last_run INTEGER, collected TEXT);
        INSERT OR IGNORE INTO schedule VALUES (1, NULL, NULL);
        CREATE TABLE IF NOT EXISTS events (
            film INTEGER, seq INTEGER, state TEXT, reason TEXT, payload TEXT,
            arrived INTEGER, lease INTEGER DEFAULT 0, decision TEXT,
            PRIMARY KEY(film, seq)
        );
        CREATE TABLE IF NOT EXISTS renewed(stamp INTEGER PRIMARY KEY, expiry INTEGER);
        CREATE TABLE IF NOT EXISTS reviewed (
            film INTEGER, seq INTEGER, digest TEXT, PRIMARY KEY(film, seq)
        );
        CREATE TABLE IF NOT EXISTS findings (
            film INTEGER, seq INTEGER, finding TEXT NOT NULL,
            PRIMARY KEY(film, seq)
        );
        CREATE VIEW IF NOT EXISTS current_cases AS
            SELECT e.* FROM events e WHERE seq=(SELECT max(seq) FROM events WHERE film=e.film);
    """)
    return db


def number(value, minimum=1):
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError("Invalid identifier")
    return value


def git(*args, check=True, env=None):
    result = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True,
                            timeout=300, env=env, stdin=subprocess.DEVNULL)
    if check and result.returncode:
        raise RuntimeError(f"git {args[0]} failed ({result.returncode}): {result.stderr.strip()[:300]}")
    return result.stdout


def fetch():
    if not (REPO / ".git").exists():
        REPO.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--no-checkout",
                        REMOTE, str(REPO)], check=True, timeout=600, capture_output=True)
        # Only the answers are ever checked out; the cases are read with git show.
        git("sparse-checkout", "set", "--no-cone", "/rules/")
    git("fetch", "-q", "--depth", "1", "origin", "main")


def remote_file(path, revision):
    result = subprocess.run(["git", "-C", str(REPO), "show", f"{revision}:{path}"],
                            capture_output=True, timeout=120)
    return result.stdout if result.returncode == 0 else None


def lookup_case(case, film, metadata):
    """Enrich an open lookup without changing the server's display name or decision."""
    if (case.get("state") != "review" or case.get("original_language")
            or not isinstance(film, dict) or not isinstance(metadata, dict)):
        return case
    tmdb = str(film.get("tmdb_id") or "")
    language = metadata.get("original_language")
    original = metadata.get("original_title")
    if (case["film_id"] != film.get("cr_film_id") or not case.get("year")
            or case["year"] != film.get("year") or not case.get("title") or case["title"] != film.get("title")
            or not tmdb.isdigit() or metadata.get("original_source") != f"https://www.themoviedb.org/movie/{tmdb}"
            or not isinstance(language, str) or not re.fullmatch("[a-z]{2}", language)
            or not isinstance(original, str) or not original.strip()):
        return case
    for row in (case, film):
        if ((row.get("original_title") and row["original_title"] != original)
                or (row.get("original_language") and row["original_language"] != language)):
            return case
    result = dict(case, original_title=original, original_language=language)
    title = metadata.get("title")
    if (metadata.get("language") == "en" and isinstance(title, str) and valid_query(title)
            and title not in (case.get("title"), original, case.get("english_title"))):
        result["search_titles"] = list(dict.fromkeys([*case.get("search_titles", []), title]))
    return result


def lookup_catalog(revision):
    # A missing optional snapshot must not block collection of server decisions.
    try:
        titles = json.loads(remote_file("state/english-titles.json", revision) or "{}")
        backlog = remote_file("backlog/films.jsonl.gz", revision)
        if isinstance(titles, dict) and titles and backlog:
            rows = (json.loads(line) for line in gzip.decompress(backlog).splitlines() if line.strip())
            return {str(row["cr_film_id"]): row for row in rows}, titles
    except (ValueError, KeyError, TypeError, OSError, EOFError, subprocess.TimeoutExpired):
        pass
    return {}, {}


def collect(db, now):
    fetch()
    revision = git("rev-parse", "origin/main").strip()
    data = json.loads(remote_file(CASES, revision) or "{}")
    cases = data.get("cases", {})
    catalog, titles = lookup_catalog(revision)
    with db:
        for key, case in cases.items():
            film, seq = number(int(key)), number(case["seq"])
            if case["film_id"] != film:
                raise ValueError("Inconsistent case")
            case = lookup_case(case, catalog.get(key), titles.get(key))
            db.execute("""INSERT OR IGNORE INTO events(film,seq,state,reason,payload,arrived)
                          VALUES (?,?,?,?,?,?)""",
                       (film, seq, case["state"], str(case.get("reason")), json.dumps(case, ensure_ascii=False), now))
            # The server closes cases (found, selected, missing) and reopens
            # rejected answers under a new sequence number.
            db.execute("UPDATE events SET state=?, reason=?, payload=? WHERE film=? AND seq=?",
                       (case["state"], str(case.get("reason")), json.dumps(case, ensure_ascii=False), film, seq))
            if case["state"] != "review":
                db.execute("DELETE FROM reviewed WHERE film=? AND seq=?", (film, seq))
        db.execute("UPDATE schedule SET collected=?", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),))


def case_digest(case):
    """Fingerprint the case payload presented to the reviewer."""
    return hashlib.sha256(json.dumps(case, sort_keys=True).encode()).hexdigest()


def claim(db, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        last = db.execute("SELECT last_run FROM schedule").fetchone()[0]
        if last is not None and now - last < 300:
            return []
        # A rejected answer reopens the film under a new case with a zero
        # lease. Keep the older lease in the ordering so it cannot jump ahead
        # of films that have never been handed to a reviewer.
        rows = db.execute("""
            SELECT current.payload, reviewed.digest FROM current_cases AS current
            LEFT JOIN reviewed USING (film, seq)
            WHERE state='review' AND lease<=? AND decision IS NULL
            ORDER BY max(lease, coalesce((
                SELECT max(previous.lease) FROM events AS previous
                WHERE previous.film=current.film AND previous.seq<current.seq
            ), 0)),
                     reason='suggestion_rejected' DESC,
                     count(*) OVER (PARTITION BY reason) DESC,
                     coalesce(json_extract(payload,'$.priority_rank'), 1e9), current.seq
        """, (now,))
        cases = []
        for payload, reviewed_digest in rows:
            case = json.loads(payload)
            if reviewed_digest is not None and reviewed_digest == case_digest(case):
                continue
            cases.append(case)
            if len(cases) == BATCH:
                break
        if cases:
            db.execute("UPDATE schedule SET last_run=?", (now,))
            db.executemany("UPDATE events SET lease=? WHERE film=? AND seq=?",
                           [(now + LEASE, c["film_id"], c["seq"]) for c in cases])
        return cases


def inbox_waiting():
    if (PC / "single-mode").exists():
        return True
    for path in (PC / "inbox").glob("*/*.json"):
        try:
            if json.loads(path.read_text()).get("text", "").startswith(MARKER):
                return True
        except (FileNotFoundError, ValueError):
            continue
    return False


def paused():
    """Keep the per-account stop across service restarts and script upgrades."""
    return (STATE / "paused").exists()


def dispatch(db, now):
    if paused() or inbox_waiting():
        return
    if db.execute("""SELECT 1 FROM current_cases WHERE lease>? AND decision IS NULL
                      AND state='review'""", (now,)).fetchone():
        return
    cases = claim(db, now)
    if not cases:
        return
    # A fixed reminder through the regular PC inbox, never raw case content.
    text = (
        f"{MARKER} bez hlasu. Dávka {now} ({len(cases)} filmů, které automat na FastShare nenašel). "
        "Předej obvyklou cestou jednomu vyhrazenému agentovi Markéty v marketa-trefilova-to-prehrajto, "
        "pokud už nepracuje. Pokyny v ~/.local/lib/marketa-review/instructions.md, "
        f"výpis python3 ~/.local/lib/marketa-review/review.py batch {now}. "
        "Kontrola veřejného FastShare jen s platným oprávněním Chromium MCP. "
        "Opakované příčiny řešit obecně s regresními testy a srovnáním na vzorku. "
        "Žádné přímé nahrávání ani změny oprávnění."
    )
    try:
        subprocess.run([str(Path.home() / ".config/pocitac/bin/pocitac-handoff"), "report", "--watchdog"],
                       input=text, text=True, timeout=60, check=True)
    except (OSError, subprocess.SubprocessError):
        with db:
            db.execute("UPDATE events SET lease=0 WHERE lease=?", (now + LEASE,))
            db.execute("UPDATE schedule SET last_run=NULL")
        raise


def batch(db, stamp, now, *, record_read=False):
    if stamp > now:
        return []
    with db:
        db.execute("BEGIN IMMEDIATE")
        renewal = db.execute("SELECT expiry FROM renewed WHERE stamp=?", (stamp,)).fetchone()
        expiry = renewal[0] if renewal else stamp + LEASE
        if expiry <= now:
            # A late batch may be resumed only if no newer one took over.
            if renewal or db.execute("SELECT last_run FROM schedule").fetchone()[0] != stamp:
                return []
            db.execute("UPDATE events SET lease=? WHERE lease=? AND decision IS NULL", (now + LEASE, expiry))
            expiry = now + LEASE
            db.execute("INSERT INTO renewed VALUES(?, ?)", (stamp, expiry))
        cases = [json.loads(row[0]) for row in db.execute("""SELECT payload FROM current_cases
                 WHERE lease=? AND decision IS NULL AND state='review'""", (expiry,))]
        if record_read:
            db.executemany("""INSERT INTO reviewed VALUES (?, ?, ?)
                              ON CONFLICT(film, seq) DO UPDATE SET digest=excluded.digest""",
                           [(case["film_id"], case["seq"], case_digest(case)) for case in cases])
        return cases


def validate(result):
    """The server row for one decision, or None for an unusable one."""
    answer = result.get("answer")
    if answer == "missing":
        return {"seq": result["seq"], "answer": "missing"}
    if type(answer) is int and answer > 0:
        query = str(result.get("query", "")).strip()
        if valid_query(query):
            return {"seq": result["seq"], "answer": str(answer), "query": query}
    return None


def publish(rows):
    """Merge decisions into rules/film-review.json on main."""
    token = subprocess.run(["gh", "auth", "token", "--user", "arkados"], capture_output=True,
                           text=True, timeout=30, check=True).stdout.strip()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "MARKETA_TOKEN": token}
    helper = "!f(){ echo username=arkados; echo password=$MARKETA_TOKEN; }; f"
    for _ in range(5):
        fetch()
        git("checkout", "-q", "-B", "decide", "origin/main")
        path = REPO / RULES
        data = json.loads(path.read_text()) if path.exists() else {}
        data.setdefault("decisions", {})
        for film, row in rows.items():
            data["decisions"][str(film)] = {**row, "decided_at": time.strftime("%Y-%m-%dT%H:%M:%SZ")}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
        git("add", RULES)
        if not git("status", "--porcelain", "--", RULES).strip():
            return
        git("-c", "user.name=arkados", "-c", "user.email=arkados@users.noreply.github.com",
            "commit", "-q", "-m", f"chore(review): record {len(rows)} manual film lookup decision(s)")
        pushed = subprocess.run(["git", "-C", str(REPO), "-c", "credential.helper=", "-c",
                                 f"credential.helper={helper}", "push", "-q", "origin", "HEAD:main"],
                                capture_output=True, text=True, timeout=300, env=env)
        if pushed.returncode == 0:
            return
        time.sleep(5)
    raise RuntimeError("Could not publish the decision to main")


def apply(db, cases, results):
    allowed = {(c["film_id"], c["seq"]) for c in cases}
    done = []
    for result in results:
        key = number(result["film_id"]), number(result["seq"])
        if key not in allowed or result.get("answer") == "retry":
            continue
        row = validate(result)
        if row is None:
            continue
        publish({key[0]: row})
        with db:
            db.execute("UPDATE events SET decision=? WHERE film=? AND seq=?",
                       (json.dumps(result, ensure_ascii=False), *key))
        done.append(key)
    return done


def keep(db, cases, results):
    """Record why cases remain pending without publishing a server decision."""
    allowed = {(c["film_id"], c["seq"]) for c in cases}
    findings = []
    for result in results:
        key = number(result["film_id"]), number(result["seq"])
        finding = result["finding"].strip()
        if key not in allowed or not finding:
            raise ValueError("Stale case or empty finding")
        findings.append((*key, finding))
    with db:
        db.executemany("""INSERT INTO findings VALUES (?,?,?)
            ON CONFLICT(film,seq) DO UPDATE SET finding=excluded.finding""", findings)


def main(mode):
    os.umask(0o077)
    if mode != "report" and paused():
        # A stale inbox reminder must not hand out or renew a batch.
        if mode == "batch":
            print("[]")
        elif mode not in ("collect", "review"):
            raise SystemExit("Local film review is paused")
        return
    STATE.mkdir(parents=True, exist_ok=True)
    db = database(STATE / "queue.sqlite")
    if mode == "collect":
        collect(db, int(time.time()))
    elif mode == "review":
        with (STATE / "agent.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            dispatch(db, int(time.time()))
    elif mode in ("batch", "decide", "keep"):
        stamp = int(sys.argv[2])
        if mode == "batch":
            print(json.dumps(batch(db, stamp, int(time.time()), record_read=True), ensure_ascii=False, indent=1))
        else:
            result = json.load(sys.stdin)
            with (STATE / "agent.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                cases = batch(db, stamp, int(time.time()))
                if mode == "keep":
                    keep(db, cases, result)
                    print(f"Recorded {len(result)} findings for pending cases")
                else:
                    if not apply(db, cases, [result]):
                        raise SystemExit("Stale, invalid or unconfirmed decision")
                    print("Decision recorded on main; preparation verifies it within minutes")
    elif mode == "report":
        for row in db.execute("""SELECT reason, film, seq, state, decision FROM events
                WHERE decision IS NOT NULL ORDER BY reason, seq"""):
            print(json.dumps([*row[:4], json.loads(row[4])], ensure_ascii=False))
        for row in db.execute("""SELECT c.film, c.seq, f.finding FROM current_cases c
                JOIN findings f USING (film, seq)
                WHERE c.state='review' AND c.decision IS NULL ORDER BY c.seq"""):
            print(json.dumps(["kept", *row], ensure_ascii=False))
        print("open:", db.execute("""SELECT count(*) FROM current_cases
                WHERE state='review' AND decision IS NULL""").fetchone()[0])
        for reason, count in db.execute("""SELECT reason, count(*) FROM current_cases
                WHERE state='review' AND decision IS NULL GROUP BY reason ORDER BY 2 DESC"""):
            print(f"  {reason}: {count}")
    else:
        raise SystemExit("Expected collect, review, batch, decide, keep or report")


if __name__ == "__main__":
    main(sys.argv[1])
