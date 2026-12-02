#!/usr/bin/env bash
# Поиск по коду GitHub для внешней выборки (план доработки R1, шаг 3) к статье о строгом детекторе ci-evidence-graph.
# Запросы записаны дословно по плану; поиск выполняется за один раз, дата сохраняется вместе с результатами.
# Поиск по коду требует учётной записи пользователя (токен Codespaces для него не подходит):
#   unset GITHUB_TOKEN; gh auth login -h github.com -w
#   bash external_search.sh
# Результаты (date.txt, queries.txt, hits.tsv, repos.tsv) отправляются в ветку external-search этого репозитория,
# рабочий каталог не меняется.
QUERIES=(
  'path:.github/workflows "gh attestation verify"'
  'path:.github/workflows "slsa-verifier verify-artifact"'
  'path:.github/workflows "cosign verify-blob"'
  'path:.github/workflows "sha256sum -c"'
  'path:.github/workflows diffoscope'
)
command -v jq >/dev/null || { echo "Нужен jq"; exit 1; }
gh api user --jq .login >/dev/null 2>&1 || { echo "Сначала выполните: unset GITHUB_TOKEN; gh auth login -h github.com -w"; exit 1; }
git rev-parse --show-toplevel >/dev/null 2>&1 || { echo "Запустите в клоне alexqzm/cigraph-strict-runs"; exit 1; }
out=$(mktemp -d)
date -u +%Y-%m-%dT%H:%M:%SZ > "$out/date.txt"
printf '%s\n' "${QUERIES[@]}" > "$out/queries.txt"
printf 'query\trepo\tpath\turl\tfork\n' > "$out/hits.tsv"
for q in "${QUERIES[@]}"; do
  for page in 1 2 3 4 5 6 7 8 9 10; do
    if ! resp=$(gh api -X GET search/code -f q="$q" -f per_page=100 -f page="$page" 2>&1); then
      echo "«$q», страница $page: $(echo "$resp" | head -1)"
      case "$resp" in *"rate limit"*|*"secondary"*) sleep 60; continue ;; esac
      break
    fi
    n=$(echo "$resp" | jq '.items | length')
    echo "$resp" | jq -r --arg q "$q" '.items[] | [$q, .repository.full_name, .path, .html_url, (.repository.fork | tostring)] | @tsv' >> "$out/hits.tsv"
    echo "«$q», страница $page: $n (всего по запросу: $(echo "$resp" | jq .total_count))"
    sleep 7                                  # поиск по коду: не больше 10 запросов в минуту
    [ "$n" -lt 100 ] && break
  done
done
tail -n +2 "$out/hits.tsv" | cut -f2 | sort -u > "$out/repos.txt"
echo "Репозиториев: $(wc -l < "$out/repos.txt"); сведения о них..."
printf 'repo\tfork\tarchived\tstars\tdefault_branch\tpushed_at\n' > "$out/repos.tsv"
while read -r r; do
  gh api "repos/$r" --jq '[.full_name, .fork, .archived, .stargazers_count, .default_branch, .pushed_at] | @tsv' \
    >> "$out/repos.tsv" 2>/dev/null || printf '%s\t\t\t\t\t\n' "$r" >> "$out/repos.tsv"
done < "$out/repos.txt"
export GIT_INDEX_FILE="$out/index"
for f in date.txt queries.txt hits.tsv repos.tsv; do
  git update-index --add --cacheinfo "100644,$(git hash-object -w "$out/$f"),$f"
done
tree=$(git write-tree)
commit=$(git commit-tree "$tree" -m "Поиск по коду GitHub для внешней выборки ($(cat "$out/date.txt"))")
unset GIT_INDEX_FILE
if git push -q origin "+$commit:refs/heads/external-search"; then
  echo "Готово: $(($(wc -l < "$out/hits.tsv") - 1)) совпадений в $(wc -l < "$out/repos.txt") репозиториях, ветка external-search."
else
  echo "Отправить не удалось; файлы в $out"
fi
