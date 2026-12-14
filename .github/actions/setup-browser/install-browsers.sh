#!/usr/bin/env bash
set -eo pipefail

# The mirror can trickle bytes indefinitely without hitting apt's inactivity
# timeout. Bound each attempt and clear dpkg locks before changing mirrors.
# sudo may leave apt-get outside the process group that timeout signals.
echo 'Acquire::http::Timeout "30"; Acquire::https::Timeout "30"; Acquire::Retries "3";' \
  | sudo tee /etc/apt/apt.conf.d/99-ci-fetch-timeouts >/dev/null
# Keep downloaded .debs in a cacheable directory: the slow part of
# this step is fetching them from the runner's apt mirror.
mkdir -p "$HOME/playwright-apt-archives"
echo "Dir::Cache::archives \"$HOME/playwright-apt-archives\";" \
  | sudo tee /etc/apt/apt.conf.d/99-ci-apt-archives >/dev/null
for i in 1 2 3; do
  timeout -k 10 180 npx playwright install --with-deps chromium && break
  echo "playwright install attempt $i failed"
  [ "$i" = 3 ] && exit 1
  # A stalled regional mirror (azure, ec2) stays stalled for the retries, so fall back to archive.ubuntu.com.
  sudo sed -i '/[a-z0-9]\.archive\.ubuntu\.com/d' /etc/apt/apt-mirrors.txt 2>/dev/null || true
  sudo pkill -TERM -x apt-get || true
  sudo pkill -TERM -x dpkg || true
  sleep 5
  sudo pkill -KILL -x apt-get || true
  sudo pkill -KILL -x dpkg || true
  for _ in 1 2 3 4 5; do
    pgrep -x apt-get >/dev/null || pgrep -x dpkg >/dev/null || break
    sleep 2
  done
  sudo timeout -k 10 30 dpkg --configure -a || true
  sleep 10
done
