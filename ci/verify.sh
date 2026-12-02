#!/bin/sh
# сверка файла $2 с дайджестом $1
set -e
echo "$1  $2" | sha256sum -c -
