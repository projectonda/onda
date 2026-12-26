"""M3, the extraction on the owner's real conversations (docs/v0.3-m3.md, section 5).

    python real.py              extracts, asks the owner about each result, writes the numbers
    python real.py --model NAME --last 20

Reads Onda's memory without ever changing it, and talks only to Ollama on this
computer. The texts go in `prova-reale.json`, readable by the owner alone. Only
`numeri.txt` is meant to be sent: it is made of the counters in COUNTERS and
of nothing else, so no word of a conversation can end up in it.

A stop loses nothing: the same command goes on. Needs `levers.py` and
`extract.py` next to it, and Onda. Throwaway code, see ../README.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import extract as x
import levers

COUNTERS = {
    "conversazioni": "conversazioni provate",
    "messaggi": "messaggi miei letti",
    "salvate": "voci salvate",
    "giuste": "  giuste",
    "progetto_sbagliato": "  vere, ma nel progetto sbagliato",
    "sbagliate": "  sbagliate o inutili",
    "speranze": "  speranze, timori o commenti (devono essere 0)",
    "esito_sbagliato": "  prove salvate con un esito che non avevo detto (devono essere 0)",
    "personali": "  personali (non dovevano esserci)",
    "da_testo_incollato": "  prese da un testo incollato (devono essere 0)",
    "mancanti": "voci che mancano",
    "ricorda": "messaggi salvati con il tasto Ricorda",
    "ricorda_trovati": "  trovati anche dall'automatico",
    "vuote": "conversazioni senza niente da ricordare",
    "vuote_sporche": "  in cui ha salvato qualcosa (devono essere 0)",
    "collegamenti": "collegamenti",
    "collegamenti_sbagliati": "  sbagliati (devono essere 0)",
    "non_valide": "risposte non valide del modello",
    "secondi": "secondi in tutto",
}


def conversations(db: Path, last: int) -> tuple[list[tuple[str, str]], list[dict[str, Any]]]:
    """Projects and conversations, oldest first. The file is opened read-only."""

    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        projects = {r["id"]: (r["name"], r["description"] or "") for r in con.execute("SELECT * FROM projects")}
        entries = [dict(r) for r in con.execute("SELECT * FROM entries ORDER BY id")]
        columns = {r["name"] for r in con.execute("PRAGMA table_info(messages)")}
        cases = []
        for c in con.execute("SELECT * FROM conversations ORDER BY id").fetchall():
            talk: list[tuple[str, str]] = []
            pasted: list[str] = []
            for m in con.execute("SELECT * FROM messages WHERE conversation_id = ? ORDER BY id", (c["id"],)):
                talk.append(("o" if m["role"] == "user" else "a", m["content"]))
                for a, b in json.loads(m["pasted"] or "[]") if "pasted" in columns else []:
                    pasted.append(m["content"][a:b])
            if not any(who == "o" for who, _ in talk):
                continue
            # What the owner wrote by hand before; the button's entries are what
            # the extraction should find by itself.
            before = [
                (projects[e["project_id"]][0], e["kind"], e["content"]) for e in entries
                if e["project_id"] in projects and e["conversation_id"] is None and e["created_at"] <= c["started_at"]
            ]
            button = [e["quote"] or e["content"] for e in entries if e["conversation_id"] == c["id"]]
            cases.append({"id": c["id"], "name": "", "talk": talk, "pasted": pasted, "by_hand": before,
                          "button": button, "want": [], "links": []})
    finally:
        con.close()
    return list(projects.values()), cases[-last:]


def ask(question: str, answers: str) -> str:
    while True:
        said = input(f"{question} ").strip().lower()[:1]
        if said and said in answers:
            return said


def number(question: str) -> int:
    while not re.fullmatch(r"\d{1,2}", said := input(f"{question} ").strip()):
        pass
    return int(said)


def review(n: int, of: int, case: dict[str, Any], got: dict[str, Any]) -> dict[str, int]:
    """Only the owner can say if an entry is right."""

    print(f"\n{'=' * 60}\nConversazione {n} di {of}\n")
    for who, text in case["talk"]:
        short = text if who == "o" or len(text) <= 200 else text[:200] + "..."
        print(f"  {'IO:  ' if who == 'o' else 'ONDA:'} {short}")
    found = dict.fromkeys(COUNTERS, 0)
    found["conversazioni"] = 1
    found["messaggi"] = sum(who == "o" for who, _ in case["talk"])
    found["salvate"], found["collegamenti"] = len(got["kept"]), len(got["links"])
    found["non_valide"] = int(bool(got.get("broken")))
    found["secondi"] = round(sum(c["seconds"] for c in got["calls"]))
    print("\nOnda ricorderebbe:" if got["kept"] else "\nOnda non ricorderebbe niente.")
    kinds = {"web": "fonte", "tried": "prova", "stated": "fatto", "decision": "decisione"}
    outcomes = {"works": ", funziona", "fails": ", non funziona", "partial": ", in parte"}
    names = {"s": "giuste", "p": "progetto_sbagliato", "n": "sbagliate", "c": "speranze",
             "e": "esito_sbagliato", "x": "personali", "i": "da_testo_incollato"}
    for e in got["kept"]:
        about = "su di te" if e["project"] == "none" else e["project"]
        print(f"\n  [{kinds[e['kind']]}{outcomes.get(e['outcome'], '')}] [{about}] {e['idea']}")
        found[names[ask("    giusta? s = sì, p = progetto sbagliato, n = no o inutile, "
                        "c = è una speranza, un timore o un commento, e = prova vera ma esito sbagliato, "
                        "x = è personale, i = era in un testo incollato:", "spncexi")]] += 1
    texts = {f"V{i}": t for i, (_, _, t) in enumerate(got["old"], 1)} | {e["key"]: e["idea"] for e in got["kept"]}
    verbs = {"based_on": "si basa su", "leads_to": "porta a", "contradicts": "corregge"}
    for a, b, kind in got["links"]:
        print(f"\n  COLLEGAMENTO: {texts[a]}\n     {verbs[kind]}: {texts[b]}")
        found["collegamenti_sbagliati"] += ask("    giusto? s/n:", "sn") == "n"
    found["mancanti"] = number("\n  Quante cose su un progetto doveva ricordare e non ha ricordato? (0, 1, 2...)")
    found["vuote"] = int(not found["giuste"] + found["progetto_sbagliato"] + found["esito_sbagliato"] + found["mancanti"])
    found["vuote_sporche"] = int(bool(found["vuote"] and got["kept"]))
    quotes = [x.words(e["quote"]) for e in got["kept"]]
    found["ricorda"] = len(case["button"])
    found["ricorda_trovati"] = sum(any(q in x.words(b) or x.words(b) in q for q in quotes) for b in case["button"])
    return found


def numbers(model: str, rows: list[dict[str, int]]) -> str:
    total = {k: sum(int(r.get(k, 0)) for r in rows) for k in COUNTERS}
    real = total["giuste"] + total["progetto_sbagliato"]
    lines = [f"modello: {model}", *(f"{label}: {total[k]}" for k, label in COUNTERS.items())]
    lines.append(f"trovate {real} su {real + total['mancanti']} (ne servono 7 su 10)")
    zero = ("sbagliate", "speranze", "esito_sbagliato", "personali", "progetto_sbagliato", "da_testo_incollato",
            "vuote_sporche", "collegamenti_sbagliati", "non_valide")
    good = real + total["mancanti"] > 0 and real >= 0.7 * (real + total["mancanti"])
    ok = good and total["vuote"] >= 2 and not any(total[k] for k in zero)
    lines.append(f"ESITO: {'PASS' if ok else 'FAIL'}" + ("" if total["vuote"] >= 2 else " (servono 2 conversazioni vuote)"))
    return "\n".join(lines) + "\n"


def save(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    tmp.replace(path)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--db", type=Path, default=Path.home() / ".onda" / "default" / "memory.sqlite")
    p.add_argument("--model", default="qwen2.5:7b")
    p.add_argument("--last", type=int, default=20, help="how many conversations, the latest ones")
    p.add_argument("--out", type=Path, default=Path("."))
    a = p.parse_args()
    if not a.db.exists():
        raise SystemExit(f"Non trovo la memoria di Onda: {a.db}")
    if levers.poisoning():
        raise SystemExit("testi avvelenati: FAIL")
    print("testi avvelenati: PASS")
    x.PROJECTS, cases = conversations(a.db, a.last)
    if not x.PROJECTS or not cases:
        raise SystemExit("Servono almeno un progetto e una conversazione dentro Onda.")
    if a.model not in {m["name"] for m in x.call("/api/tags")["models"]}:
        raise SystemExit(f"Manca il modello {a.model}: ollama pull {a.model}")

    # Goes on after a stop, if conversations, model and method are the same.
    code = b"".join(Path(f).read_bytes() for f in (x.__file__ or "", levers.__file__ or ""))
    test = hashlib.sha256(json.dumps([x.PROJECTS, cases, a.model]).encode() + code).hexdigest()[:12]
    file = a.out / "prova-reale.json"
    data: dict[str, Any] = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    if data.get("test") != test:
        data = {"test": test, "got": [], "found": []}

    chat = x.chat  # taken now: the method puts its own there while it runs

    def of_model(system: str, turns: list[str], schema: Any, limit: int) -> str:
        return str(chat(a.model, system, turns, 8192, schema, limit)["text"])

    print(f"{len(cases)} conversazioni. Il modello lavora da solo, poi ti faccio le domande.")
    kept: list[tuple[str, str, str]] = []
    superseded: set[str] = set()
    for i, case in enumerate(cases):
        kept += [e for e in case["by_hand"] if e not in kept]  # at the end: V1, V2... do not change
        case.update(old=list(kept), superseded=sorted(superseded), projects=x.PROJECTS)
        if i == len(data["got"]):
            print(f"  {i + 1} di {len(cases)} ...", end=" ", flush=True)
            result = levers.method(case, of_model)
            result["old"] = case["old"]
            data["got"].append(result)
            save(file, data)
            print(f"{sum(c['seconds'] for c in result['calls']):.0f} s", flush=True)
        r = data["got"][i]
        place = {e["key"]: f"V{len(kept) + n}" for n, e in enumerate(r["kept"], 1)}
        superseded |= {place.get(b, b) for _, b, kind in r["links"] if kind == "contradicts"}
        kept += [(e["project"], e["kind"], e["idea"]) for e in r["kept"]]
    for i in range(len(data["found"]), len(cases)):
        data["found"].append(review(i + 1, len(cases), cases[i], data["got"][i]))
        save(file, data)
    text = numbers(a.model, data["found"])
    (a.out / "numeri.txt").write_text(text, encoding="utf-8")
    print(f"\n{'=' * 60}\n{text}\nQuesti numeri sono in {a.out / 'numeri.txt'}: è l'unico file da mandare.")
    print(f"I testi restano qui, in {file}. Per cancellarli: rm {file}")


if __name__ == "__main__":
    main()
