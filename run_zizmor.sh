#!/usr/bin/env bash
# Запуск zizmor на снимках каталога .github корпуса и контрольных выборок К1, К2 (замечание 2 рецензии статьи
# в журнале «Информатика и автоматизация»). Снимки лежат в каталоге input/ ветки zizmor-input: по каталогу на
# репозиторий, коммиты снимков — в input/<выборка>/snapshot.tsv. zizmor запускается без сети (--offline): аудиты,
# которым нужен GitHub API, не выполняются. Результаты (версия, по файлу JSON на репозиторий, коды завершения)
# отправляются в ветку zizmor-results этого репозитория; рабочий каталог и текущая ветка не меняются.
#   git fetch -q origin zizmor-input && git show origin/zizmor-input:run_zizmor.sh > /tmp/run_zizmor.sh && bash /tmp/run_zizmor.sh
set -u
git rev-parse --show-toplevel >/dev/null 2>&1 || { echo "Запустите в клоне alexqzm/cigraph-strict-runs"; exit 1; }
if ! command -v zizmor >/dev/null; then
  python3 -m pip install --quiet --user zizmor || { echo "Не удалось установить zizmor (pip install zizmor)"; exit 1; }
  export PATH="$HOME/.local/bin:$PATH"
fi
command -v zizmor >/dev/null || { echo "zizmor не найден после установки"; exit 1; }
work=$(mktemp -d)
git fetch -q origin zizmor-input || exit 1
git archive origin/zizmor-input input | tar -x -C "$work" || exit 1
out="$work/out"; mkdir -p "$out"
zizmor --version > "$out/version.txt"
date -u +%Y-%m-%dT%H:%M:%SZ > "$out/date.txt"
echo "zizmor: $(cat "$out/version.txt")"
printf 'set\trepo\texit\tfindings\n' > "$out/runs.tsv"
for set in corpus holdout holdout2; do
  mkdir -p "$out/$set"
  cp "$work/input/$set/snapshot.tsv" "$out/$set/snapshot.tsv"
  for d in "$work/input/$set"/*/; do
    name=$(basename "$d")
    zizmor --offline --format json "$d" > "$out/$set/$name.json" 2> "$out/$set/$name.err"
    code=$?
    n=$(python3 -c 'import json,sys
try: print(len(json.load(open(sys.argv[1]))))
except Exception: print("-")' "$out/$set/$name.json")
    printf '%s\t%s\t%s\t%s\n' "$set" "$name" "$code" "$n" >> "$out/runs.tsv"
    echo "$set/$name: код $code, находок $n"
  done
done
export GIT_INDEX_FILE="$work/index"
(cd "$out" && find . -type f | sed 's|^\./||') | while read -r f; do
  git update-index --add --cacheinfo "100644,$(git hash-object -w "$out/$f"),$f"
done
tree=$(git write-tree)
unset GIT_INDEX_FILE
msg="Находки $(cat "$out/version.txt") на снимках корпуса, К1 и К2 ($(cat "$out/date.txt"), без сети)

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_01WgLGuKtoTgK6PfuxqLTumV"
commit=$(GIT_AUTHOR_NAME="Alexander Kuzmin" GIT_AUTHOR_EMAIL="alexander.kouzmin@gmail.com" \
         GIT_COMMITTER_NAME="Alexander Kuzmin" GIT_COMMITTER_EMAIL="alexander.kouzmin@gmail.com" \
         git commit-tree "$tree" -m "$msg")
if git -c credential.helper= -c 'credential.helper=!gh auth git-credential' push -q origin "+$commit:refs/heads/zizmor-results"; then
  echo "Готово: результаты в ветке zizmor-results."
else
  echo "Отправить не удалось; результаты в $out"
fi
