#!/usr/bin/env bash
# Поиск по коду GitHub для внешней выборки (план доработки R1, шаг 3) к статье о строгом детекторе ci-evidence-graph.
# Запросы записаны дословно по плану; поиск выполняется за один раз, дата сохраняется вместе с результатами.
# Поиск по коду требует входа учётной записью пользователя (токен Codespaces для него может не подойти):
#   unset GITHUB_TOKEN; gh auth login -h github.com -p https -w
#   bash external_search.sh
# Результаты (date.txt, queries.txt, counts.tsv, hits.tsv, repos.tsv) отправляются в ветку external-search
# этого репозитория; рабочий каталог и текущая ветка не меняются.
set -u
QUERIES=(
  'path:.github/workflows "gh attestation verify"'
  'path:.github/workflows "slsa-verifier verify-artifact"'
  'path:.github/workflows "cosign verify-blob"'
  'path:.github/workflows "sha256sum -c"'
  'path:.github/workflows diffoscope'
)
command -v jq >/dev/null || { echo "Нужен jq"; exit 1; }
git rev-parse --show-toplevel >/dev/null 2>&1 || { echo "Запустите в клоне alexqzm/cigraph-strict-runs"; exit 1; }
if ! probe=$(gh api -X GET search/code -f q='path:.github/workflows "sha256sum -c"' -f per_page=1 2>&1); then
  echo "Поиск по коду недоступен: $(echo "$probe" | head -1)"
  echo "Выполните: unset GITHUB_TOKEN; gh auth login -h github.com -p https -w — и запустите сценарий снова."
  exit 1
fi
sleep 7

search() {  # $1 запрос, $2 страница; ответ в stdout; при превышении лимита повтор той же страницы
  local resp tries=0
  while :; do
    if resp=$(gh api -X GET search/code -f q="$1" -f per_page=100 -f page="$2" 2>&1); then
      printf '%s' "$resp"; return 0
    fi
    case "$resp" in
      *"rate limit"*|*"secondary"*|*"abuse"*|*"HTTP 502"*|*"HTTP 503"*)
        tries=$((tries + 1))
        [ "$tries" -gt 6 ] && { echo "$resp" | head -1 >&2; return 1; }
        echo "  лимит или сбой, повтор через 60 с" >&2; sleep 60 ;;
      *) echo "$resp" | head -1 >&2; return 1 ;;
    esac
  done
}

out=$(mktemp -d)
date -u +%Y-%m-%dT%H:%M:%SZ > "$out/date.txt"
printf '%s\n' "${QUERIES[@]}" > "$out/queries.txt"
printf 'query\trepo\tpath\turl\tfork\n' > "$out/hits.tsv"
printf 'query\ttotal_count\tincomplete_results\tfetched\n' > "$out/counts.tsv"
for q in "${QUERIES[@]}"; do
  total=""; incomplete=false; fetched=0
  for page in 1 2 3 4 5 6 7 8 9 10; do
    resp=$(search "$q" "$page") || { echo "«$q», страница $page: ошибка, запрос прерван"; break; }
    n=$(jq '.items | length' <<<"$resp")
    total=$(jq '.total_count' <<<"$resp")
    [ "$(jq '.incomplete_results' <<<"$resp")" = true ] && incomplete=true
    jq -r --arg q "$q" '.items[] | [$q, .repository.full_name, .path, .html_url, (.repository.fork | tostring)] | @tsv' \
      <<<"$resp" >> "$out/hits.tsv"
    fetched=$((fetched + n))
    echo "«$q», страница $page: $n (всего по запросу: $total)"
    sleep 7                                  # поиск по коду: не больше 10 запросов в минуту
    [ "$n" -lt 100 ] && break
  done
  printf '%s\t%s\t%s\t%s\n' "$q" "$total" "$incomplete" "$fetched" >> "$out/counts.tsv"
done

tail -n +2 "$out/hits.tsv" | cut -f2 | sort -u > "$out/repos.txt"
echo "Репозиториев: $(wc -l < "$out/repos.txt"); сведения о них..."
mkdir -p "$out/meta"
meta() {  # $1 репозиторий, $2 каталог; строка repos.tsv в отдельный файл
  local f="$2/${1/\//@}" line
  if line=$(gh api "repos/$1" --jq '[.fork, .archived, .stargazers_count, .default_branch, .pushed_at, .full_name] | @tsv' 2>/dev/null); then
    printf '%s\t%s\n' "$1" "$line" > "$f"
  fi
}
export -f meta
xargs -P 4 -I{} bash -c 'meta "$1" "$2"' _ {} "$out/meta" < "$out/repos.txt"
while read -r r; do                          # повтор для не полученных
  [ -s "$out/meta/${r/\//@}" ] || { sleep 1; meta "$r" "$out/meta"; }
done < "$out/repos.txt"
printf 'repo\tfork\tarchived\tstars\tdefault_branch\tpushed_at\tfull_name\n' > "$out/repos.tsv"
while read -r r; do
  if [ -s "$out/meta/${r/\//@}" ]; then cat "$out/meta/${r/\//@}"; else printf '%s\t\t\t\t\t\t\n' "$r"; fi
done < "$out/repos.txt" >> "$out/repos.tsv"
echo "Сведения не получены: $(awk -F'\t' 'NR > 1 && $2 == ""' "$out/repos.tsv" | wc -l)"

export GIT_INDEX_FILE="$out/index"
for f in date.txt queries.txt counts.tsv hits.tsv repos.tsv; do
  git update-index --add --cacheinfo "100644,$(git hash-object -w "$out/$f"),$f"
done
tree=$(git write-tree)
unset GIT_INDEX_FILE
msg="Поиск по коду GitHub для внешней выборки ($(cat "$out/date.txt"))

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_01WgLGuKtoTgK6PfuxqLTumV"
commit=$(GIT_AUTHOR_NAME="Alexander Kuzmin" GIT_AUTHOR_EMAIL="alexander.kouzmin@gmail.com" \
         GIT_COMMITTER_NAME="Alexander Kuzmin" GIT_COMMITTER_EMAIL="alexander.kouzmin@gmail.com" \
         git commit-tree "$tree" -m "$msg")
# отправка с учётной записью, под которой выполнен вход в gh (или с токеном Codespaces, если он задан)
if git -c credential.helper= -c 'credential.helper=!gh auth git-credential' push -q origin "+$commit:refs/heads/external-search"; then
  echo "Готово: $(($(wc -l < "$out/hits.tsv") - 1)) совпадений в $(wc -l < "$out/repos.txt") репозиториях, ветка external-search."
else
  echo "Отправить не удалось; файлы в $out"
fi
