"""Внешняя выборка: строгий детектор на проверках, которые писали другие люди (план доработки R1, шаг 3).

Порядок:
  fetch   взять результаты поиска по коду GitHub из ветки external-search репозитория запусков (их записывает
          сценарий external_search.sh, копия которого лежит здесь же; запросы дословно в search/queries.txt);
  select  отобрать репозитории, зафиксировать коммиты снимков, выделить по одной единице анализа на репозиторий и
          взять первые N единиц, в которых анализатор находит задачу публикации; записать sample.tsv,
          selection_log.tsv, analysis.json (ответы детектора, скрыты от разметки) и labeling.tsv (лист разметки
          без ответов детектора);
  score   по заполненному листу разметки посчитать, сколько проверок засчитано, сколько засчитанных верны и
          сколько блокирующих пропущено и почему;
  replay  восстановить снимки по коммитам из sample.tsv, повторить анализ и сверить ответы с analysis.json.

Единица анализа: процесс, в файле которого найдена команда (если это повторно используемый процесс или сценарий
из .github/workflows --- процессы, которые его вызывают), вместе с вызываемыми локальными процессами и действиями
и процессами-источниками workflow_run. Правила анализатора заморожены (0.4.0). Снимки репозиториев (каталог .github
и локальные действия) хранятся в data/ и в репозиторий не входят.

Запуск из корня репозитория: python experiments/strict/external/external.py fetch|select|score|replay"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))
from cigraph.analyze import job_facts  # noqa: E402
from cigraph.cli import run_one  # noqa: E402
from cigraph.workflow import load_repo, load_workflow  # noqa: E402

SEARCH, DATA = HERE / "search", HERE / "data"
CHECK_RX = re.compile(r"gh attestation verify|slsa-verifier verify-artifact|cosign verify-blob|sha256sum -c|"
                      r"sha256sum --check|diffoscope")
USES_LOCAL = re.compile(r"""uses:\s*['"]?\./([^\s'"@#]*)""")
LABELS = ("да", "нет", "нет пути", "нет публикации", "неясно")
LABEL_COL = "блокирует (да / нет / нет пути / нет публикации / неясно)"
OWN = ("alexqzm/",)                       # репозитории автора, созданные для этой проверки


def sh(*cmd, cwd=None, check=True):
    p = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, cmd))}: {p.stderr.strip()[:300]}")
    return p


def read_tsv(path: Path) -> list:
    return list(csv.DictReader(open(path, encoding="utf-8"), delimiter="\t"))


def write_tsv(path: Path, head: list, rows: list) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        w.writerow(head)
        w.writerows([[str(x).replace("\t", " ").replace("\n", " ") for x in r] for r in rows])


def known_projects() -> set:
    out = set()
    for f in ("projects.tsv", "holdout.tsv", "holdout2.tsv"):
        for line in open(ROOT / "corpus" / f, encoding="utf-8"):
            if line.strip() and not line.startswith("#"):
                out.add(line.split("\t")[0].strip().lower())
    return out


# ------------------------------------------------------------------------------------------------ fetch
def cmd_fetch(a) -> int:
    repo = Path(a.runs_repo)
    sh("git", "fetch", "-q", "origin", "+refs/heads/external-search:refs/remotes/origin/external-search", cwd=repo)
    SEARCH.mkdir(exist_ok=True)
    names = sh("git", "ls-tree", "--name-only", "origin/external-search", cwd=repo).stdout.split()
    for f in ("date.txt", "queries.txt", "counts.tsv", "hits.tsv", "repos.tsv"):
        if f in names:
            (SEARCH / f).write_text(sh("git", "show", f"origin/external-search:{f}", cwd=repo).stdout, encoding="utf-8")
    commit = sh("git", "rev-parse", "origin/external-search", cwd=repo).stdout.strip()
    (SEARCH / "commit.txt").write_text(f"alexqzm/cigraph-strict-runs external-search {commit}\n", encoding="utf-8")
    hits, repos = read_tsv(SEARCH / "hits.tsv"), read_tsv(SEARCH / "repos.tsv")
    print(f"поиск {(SEARCH / 'date.txt').read_text().strip()}: совпадений {len(hits)}, репозиториев {len(repos)}")
    if (SEARCH / "counts.tsv").exists():
        for r in read_tsv(SEARCH / "counts.tsv"):
            print(f"  {r['query']}: найдено {r['total_count']}, получено {r['fetched']}"
                  + (" (неполный ответ)" if r["incomplete_results"] == "true" else ""))
    return 0


# ------------------------------------------------------------------------------------------------ снимки
def snapshot(repo: str, branch: str = "", sha: str = "") -> tuple:
    """Каталог .github (и, по запросу, локальные действия) по последнему коммиту ветки по умолчанию либо по
    заданному коммиту: (каталог, коммит)."""
    d = DATA / repo.replace("/", "__")
    if (d / ".git").exists():
        head = sh("git", "rev-parse", "HEAD", cwd=d).stdout.strip()
        if not sha or head == sha:
            return d, head
        shutil.rmtree(d)
    elif d.exists():
        shutil.rmtree(d)
    DATA.mkdir(exist_ok=True)
    url = f"https://github.com/{repo}"
    if sha:
        d.mkdir()
        sh("git", "init", "-q", cwd=d)
        sh("git", "remote", "add", "origin", url, cwd=d)
        sh("git", "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", sha, cwd=d)
        sh("git", "sparse-checkout", "set", ".github", cwd=d)
        sh("git", "checkout", "-q", "--detach", sha, cwd=d)
    else:
        args = ["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--sparse"] + (["--branch", branch] if branch else [])
        if sh(*args, url, d, check=False).returncode != 0:
            shutil.rmtree(d, ignore_errors=True)
            sh(*(["git", "clone", "-q", "--depth", "1"] + (["--branch", branch] if branch else [])), url, d)
        else:
            sh("git", "sparse-checkout", "set", ".github", cwd=d)
    return d, sh("git", "rev-parse", "HEAD", cwd=d).stdout.strip()


def add_paths(d: Path, paths: list) -> None:
    """Догрузить каталоги локальных действий вне .github (в разреженной копии)."""
    if paths and sh("git", "config", "core.sparseCheckout", cwd=d, check=False).stdout.strip() == "true":
        sh("git", "sparse-checkout", "add", *paths, cwd=d, check=False)


# ----------------------------------------------------------------------------------------- единица анализа
def workflows(d: Path) -> dict:
    """Процессы репозитория: путь -> (Workflow, текст)."""
    wd = d / ".github" / "workflows"
    files = sorted(list(wd.glob("*.yml")) + list(wd.glob("*.yaml"))) if wd.is_dir() else []
    return {str(p.relative_to(d)): (load_workflow(d.resolve(), p.resolve()), p.read_text(encoding="utf-8", errors="replace"))
            for p in files}


def local_refs(text: str) -> list:
    return sorted({m.rstrip("/") for m in USES_LOCAL.findall(text)})


def entries(wfs: dict, hit: str) -> list:
    """Процессы, с которых начинается единица анализа для файла с найденной командой: сам процесс; для повторно
    используемого процесса --- процессы, которые его вызывают; для сценария или иного файла --- процессы,
    в тексте которых он упоминается."""
    todo = [hit] if hit in wfs else [p for p, (_, t) in wfs.items() if Path(hit).name in t]
    out, seen = [], set()
    while todo:
        f = todo.pop(0)
        if f in seen or f not in wfs:
            continue
        seen.add(f)
        if wfs[f][0].callable_only:
            todo += [p for p, (_, t) in wfs.items() if p != f and f in local_refs(t)]
        else:
            out.append(f)
    return sorted(out)


def closure(d: Path, wfs: dict, starts: list) -> tuple:
    """Файлы процессов единицы анализа (вызываемые локальные процессы и источники workflow_run) и каталоги
    локальных действий (с действиями, которые вызывают они сами)."""
    files, actions, todo = set(), set(), list(starts)
    while todo:
        f = todo.pop()
        if f in files or f not in wfs:
            continue
        files.add(f)
        w, text = wfs[f]
        for r in local_refs(text):
            (todo.append(r) if r.startswith(".github/workflows/") else actions.add(r))
        ups = (w.raw_on or {}).get("workflow_run") if isinstance(w.raw_on, dict) else None
        names = ups.get("workflows", []) if isinstance(ups, dict) else []
        names = [names] if isinstance(names, str) else list(names or [])
        todo += [p for p, (x, _) in wfs.items() if x.name in names or Path(p).name in names]
    seen = set()
    while actions - seen:                       # действия, вызывающие другие локальные действия
        add_paths(d, sorted(a for a in actions - seen if a and not a.startswith(".github/")))
        for a in sorted(actions - seen):
            seen.add(a)
            for name in ("action.yml", "action.yaml"):
                p = d / a / name
                if p.is_file():
                    actions |= {r for r in local_refs(p.read_text(encoding="utf-8", errors="replace"))
                                if not r.startswith(".github/workflows/")}
    return sorted(files), sorted(actions)


def build_unit(d: Path, files: list, actions: list, dest: Path) -> None:
    for p in files:
        (dest / p).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(d / p, dest / p)
    if (d / ".github" / "actions").is_dir():
        shutil.copytree(d / ".github" / "actions", dest / ".github" / "actions", dirs_exist_ok=True)
    for a in actions:
        src = d / a
        if a in ("", "."):
            for name in ("action.yml", "action.yaml"):
                if (d / name).is_file():
                    shutil.copy2(d / name, dest / name)
        elif src.is_dir() and not (dest / a).exists():
            shutil.copytree(src, dest / a, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))


def diagnose(path: Path, res: dict) -> list:
    """Почему контроль ребра e34 не засчитан: по задачам публикации линии."""
    jobs = {j.key: j for w in load_repo(path) if not w.callable_only for j in w.jobs}
    out = []
    for k in [k for k in res["target_jobs"] if k in res["lineage"]]:
        f, name = job_facts(jobs[k]), k
        if not f.downloads_art:
            out.append(f"{name}: нет загрузки артефакта запуска (R4)")
        elif f.publish_unguarded:
            out.append(f"{name}: публикация может выполниться после провала (R7)")
        elif not f.first_download_step < min(f.verify_bound_step, f.compare_strict_step) < f.first_publish_step:
            if f.verify or f.compare:
                out.append(f"{name}: проверка не засчитана строгими правилами (R1--R3, R5, R9, R10)")
            else:
                out.append(f"{name}: в задаче нет проверки (R8)")
    return out


def check_lines(text: str) -> list:
    return [(i + 1, l.strip()[:160]) for i, l in enumerate(text.splitlines()) if CHECK_RX.search(l)]


def analyze_unit(d: Path, repo: str, sha: str, hit: str, ents: list) -> tuple:
    """Анализ единицы: (результат анализатора, файлы, действия, причины незасчитывания)."""
    wfs = workflows(d)
    files, actions = closure(d, wfs, ents)
    tmp = Path(tempfile.mkdtemp())
    try:
        build_unit(d, files, actions, tmp)
        res = run_one(tmp, repo)
        why = diagnose(tmp, res) if res["category"] == "publish" and res["edges"]["e34"]["c"] == 0 else []
        return res, files, actions, why
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def link(repo: str, sha: str, path: str) -> str:
    return f"https://github.com/{repo}/blob/{sha}/{path}"


# ----------------------------------------------------------------------------------------------- select
def cmd_select(a) -> int:
    hits, repos = read_tsv(SEARCH / "hits.tsv"), {r["repo"]: r for r in read_tsv(SEARCH / "repos.tsv")}
    skip = set() if a.no_exclude else known_projects()
    by_repo = {}
    for h in hits:
        by_repo.setdefault(h["repo"], [])
        if h["path"] not in [x[0] for x in by_repo[h["repo"]]]:
            by_repo[h["repo"]].append((h["path"], h["query"]))
    meta = {r: repos.get(r, {}) for r in by_repo}
    reason = {}
    for r, m in meta.items():
        if not m.get("fork"):
            reason[r] = "нет сведений о репозитории"
        elif m["fork"] == "true":
            reason[r] = "форк"
        elif m["archived"] == "true":
            reason[r] = "архив"
        elif r.lower() in skip:
            reason[r] = "входит в корпус или выборки К1, К2"
        elif not a.no_exclude and r.lower().startswith(OWN):
            reason[r] = "репозиторий автора"
    cands = sorted([r for r in by_repo if r not in reason], key=lambda r: (-int(meta[r]["stars"] or 0), r.lower()))
    sample, analysis, log, units = [], {}, [], set()
    for r in cands:
        if len(sample) >= a.n:
            break
        try:
            d, sha = snapshot(r, meta[r]["default_branch"])
        except RuntimeError as e:
            log.append((r, meta[r]["stars"], "", "снимок не получен: " + str(e)[:100]))
            continue
        try:
            wfs = workflows(d)
        except Exception as e:  # noqa: BLE001
            log.append((r, meta[r]["stars"], "", f"отказ при чтении описаний: {e.__class__.__name__}"))
            continue
        taken = False
        for hit, q in by_repo[r]:
            if not (d / hit).is_file():
                log.append((r, meta[r]["stars"], hit, f"файла нет в коммите {sha[:12]}"))
                continue
            ents = entries(wfs, hit)
            if not ents:
                log.append((r, meta[r]["stars"], hit, "нет процесса, который его запускает"))
                continue
            if (r, tuple(ents)) in units:
                continue
            try:
                res, files, actions, why = analyze_unit(d, r, sha, hit, ents)
            except Exception as e:  # noqa: BLE001  отказ анализатора на чужом описании тоже результат
                log.append((r, meta[r]["stars"], hit, f"отказ анализатора: {e.__class__.__name__}: {str(e)[:80]}"))
                continue
            units.add((r, tuple(ents)))
            if res["category"] != "publish":
                log.append((r, meta[r]["stars"], hit, "анализатор не нашёл задачи публикации"))
                continue
            n = len(sample) + 1
            text = (d / hit).read_text(encoding="utf-8", errors="replace")
            pubs = [k for k in res["target_jobs"] if k in res["lineage"]]
            sample.append([n, r, meta[r]["stars"], sha, hit, q, " ".join(ents), " ".join(files),
                           " ".join(actions)])
            analysis[str(n)] = {"repo": r, "sha": sha, "hit": hit, "query": q, "entries": ents, "files": files,
                                "actions": actions, "e34": res["edges"]["e34"], "e12": res["edges"]["e12"],
                                "publications": pubs,
                                "publications_outside_entries": [k for k in pubs if k.split(":")[0] not in ents],
                                "strict_checks": res["hygiene"]["strict_checks"],
                                "liberal_checks": res["hygiene"]["liberal_checks"],
                                "not_counted": why, "check_lines": check_lines(text), "errors": res["errors"]}
            log.append((r, meta[r]["stars"], hit, f"взят, № {n}"))
            taken = True
            break
        if not taken and not any(x[0] == r for x in log):
            log.append((r, meta[r]["stars"], "", "нет подходящего процесса"))
    for r in sorted(reason, key=str.lower):
        log.append((r, meta[r].get("stars", ""), "", "исключён: " + reason[r]))
    write_tsv(HERE / "sample.tsv", ["№", "репозиторий", "звёзд", "коммит", "файл с командой", "запрос",
                                     "процессы единицы (начало)", "файлы процессов единицы", "локальные действия"],
              sample)
    (HERE / "analysis.json").write_text(json.dumps(analysis, ensure_ascii=False, indent=1), encoding="utf-8")
    write_tsv(HERE / "selection_log.tsv", ["репозиторий", "звёзд", "файл", "итог"], log)
    lab = []
    for row in sample:
        x = analysis[str(row[0])]
        lines = "; ".join(f"L{ln}: {t}" for ln, t in x["check_lines"][:6])
        if len(x["check_lines"]) > 6:
            lines += f"; и ещё {len(x['check_lines']) - 6}"
        other = " ".join(link(x["repo"], x["sha"], p) for p in x["files"] if p != x["hit"])
        if x["hit"] not in x["files"]:
            other = (f"запускается из: {' '.join(x['entries'])}; " + other).strip()
        lab.append([row[0], row[1], link(x["repo"], x["sha"], x["hit"]), other or "—", lines, "", "", ""])
    write_tsv(HERE / "labeling.tsv", ["№", "репозиторий", "файл с найденной командой", "другие файлы единицы",
                                       "строки с найденными командами", LABEL_COL, "проверка и публикации (строки)",
                                       "пояснение"], lab)
    st = Counter(reason.values())
    print(f"репозиториев в результатах поиска: {len(by_repo)}; исключено: "
          + ", ".join(f"{k} {v}" for k, v in st.most_common()) + f"; кандидатов {len(cands)}; "
          f"просмотрено {len({x[0] for x in log if not x[3].startswith('исключён')})}, взято {len(sample)}")
    return 0


# ------------------------------------------------------------------------------------------------ score
def cp(k: int, n: int, alpha: float = 0.05) -> tuple:
    """Интервал Клоппера --- Пирсона для доли k из n."""
    if n == 0:
        return float("nan"), float("nan")

    def cdf(p, m):
        return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(m + 1)) if m >= 0 else 0.0

    def root(f):                                 # f возрастает на [0, 1]
        lo, hi = 0.0, 1.0
        for _ in range(80):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if f(mid) < 0 else (lo, mid)
        return (lo + hi) / 2
    lo = 0.0 if k == 0 else root(lambda p: (1 - cdf(p, k - 1)) - alpha / 2)
    hi = 1.0 if k == n else root(lambda p: alpha / 2 - cdf(p, k))
    return lo, hi


def share(k: int, n: int) -> str:
    if n == 0:
        return "—"
    lo, hi = cp(k, n)
    return f"{k} из {n} (95%-й интервал {100 * lo:.0f}–{100 * hi:.0f} %)"


def cmd_score(a) -> int:
    lab = {r["№"]: r for r in read_tsv(Path(a.labels or HERE / "labeling.tsv"))}
    analysis = json.loads((HERE / "analysis.json").read_text(encoding="utf-8"))
    rows = []
    for n, x in analysis.items():
        label = (lab.get(n, {}).get(LABEL_COL) or "").strip().lower()
        label = label if label in LABELS else "не размечен"
        c = x["e34"]["c"]
        counted = c >= 1
        if label == "да":
            verdict = "верно" if counted else "пропуск блокирующей"
        elif label == "нет":
            verdict = "ошибка: засчитана неблокирующая" if counted else "верно"
        elif label in ("нет пути", "нет публикации"):
            verdict = f"расхождение: засчитано, хотя {label}" if counted else "вне вопроса"
        else:
            verdict = "—"
        rows.append([n, x["repo"], x["hit"], label, f"засчитан (C = {c})" if counted else "не засчитан",
                     f"класс {x['e34']['class']}", verdict, "; ".join(x["not_counted"]) or "—",
                     "; ".join(x["publications_outside_entries"]) or "—"])
    write_tsv(HERE / "external_results.tsv", ["№", "репозиторий", "файл с командой", "разметка", "детектор", "e34",
                                               "сравнение", "почему не засчитан", "публикации вне процесса с командой"],
              rows)
    by = Counter(r[3] for r in rows)
    counted = [r for r in rows if r[4].startswith("засчитан")]
    tp = sum(r[6] == "верно" and r[3] == "да" for r in rows)
    fp = sum(r[6].startswith("ошибка") for r in rows)
    fn = sum(r[6] == "пропуск блокирующей" for r in rows)
    lines = [f"Единиц анализа: {len(rows)}; разметка: " + ", ".join(f"{k} --- {by[k]}" for k in LABELS + ("не размечен",)
                                                                  if by[k]) + ".",
             f"Засчитано детектором: {len(counted)}; из них блокируют по разметке: {tp}, не блокируют: {fp}, "
             f"неясно: {sum(1 for r in counted if r[3] == 'неясно')}, нет пути или нет публикации: "
             f"{sum(1 for r in counted if r[3] in ('нет пути', 'нет публикации'))}.",
             f"Доля неблокирующих среди засчитанных с ответом «да» или «нет»: {share(fp, tp + fp)}.",
             f"Блокирующих по разметке: {by['да']}; засчитано {share(tp, tp + fn)}; пропущено {fn}."]
    reasons = Counter(x.split(": ", 1)[-1] for r in rows if r[6] == "пропуск блокирующей" for x in r[7].split("; "))
    if reasons:
        lines.append("Причины пропусков (по задачам публикации): "
                     + "; ".join(f"{k} --- {v}" for k, v in reasons.most_common()) + ".")
    if by["нет публикации"]:
        lines.append(f"Задача публикации найдена ошибочно (публикации нет): {share(by['нет публикации'], len(rows))}.")
    if fp == 0 and tp:
        lines.append(f"Ложных засчитываний нет; односторонняя верхняя 95%-я граница их доли {100 * (1 - 0.05 ** (1 / (tp + fp))):.1f} %.")
    (HERE / "summary.md").write_text("# Внешняя выборка: итог\n\n" + "\n".join(f"- {l}" for l in lines) + "\n",
                                     encoding="utf-8")
    print("\n".join(lines))
    return 0


# ----------------------------------------------------------------------------------------------- replay
def cmd_replay(a) -> int:
    analysis = json.loads((HERE / "analysis.json").read_text(encoding="utf-8"))
    bad = 0
    for row in read_tsv(HERE / "sample.tsv"):
        x = analysis[row["№"]]
        d, sha = snapshot(x["repo"], sha=x["sha"])
        res, files, actions, why = analyze_unit(d, x["repo"], sha, x["hit"], x["entries"])
        same = (files == x["files"] and res["edges"]["e34"] == x["e34"] and res["edges"]["e12"] == x["e12"])
        bad += not same
        print(f"{row['№']:>3} {x['repo']}: {'совпадает' if same else 'РАСХОЖДЕНИЕ'}")
    print(f"расхождений: {bad}")
    return 1 if bad else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["fetch", "select", "score", "replay"])
    ap.add_argument("--runs-repo", default=str(Path.home() / "cigraph-strict-runs"),
                    help="клон alexqzm/cigraph-strict-runs (ветка external-search)")
    ap.add_argument("-n", type=int, default=30, help="сколько единиц анализа взять")
    ap.add_argument("--labels", help="заполненный лист разметки (по умолчанию labeling.tsv)")
    ap.add_argument("--no-exclude", action="store_true", help="не исключать проекты корпуса (для проверки сценария)")
    a = ap.parse_args(argv)
    return {"fetch": cmd_fetch, "select": cmd_select, "score": cmd_score, "replay": cmd_replay}[a.command](a)


if __name__ == "__main__":
    raise SystemExit(main())
