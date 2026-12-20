#!/bin/bash
# ============================================================
#  start_chrome.sh  ― 일반 크롬(디버깅 포트 9222)을 백그라운드로 켜 둡니다.
#
#  하는 일
#   · http://127.0.0.1:9222/json/version 이 이미 응답하면
#     "이미 켜져 있음"을 알리고 그대로 끝냅니다(종료 코드 0).
#   · 아니면 구글 크롬을 전용 프로필(~/.home_auto_chrome_cdp)로 백그라운드 실행합니다.
#     (크롬 136+ 는 기본 프로필 폴더에서 --remote-debugging-port 를 막아서
#      별도 프로필 폴더를 씁니다. 개인 크롬과도 겹치지 않습니다)
#   · 최대 5초 동안 9222 포트가 응답하는지 기다린 뒤 결과를 알려 줍니다.
#
#  실행:  bash start_chrome.sh
# ============================================================
set -u

CDP_CHECK_URL="http://127.0.0.1:9222/json/version"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PROFILE_DIR="$HOME/.home_auto_chrome_cdp"

is_up() {
  curl -fsS --max-time 1 "$CDP_CHECK_URL" >/dev/null 2>&1
}

if is_up; then
  echo "이미 크롬(9222)이 켜져 있어요. 그대로 사용합니다."
  exit 0
fi

if [ ! -x "$CHROME" ]; then
  echo "[중단] 구글 크롬을 찾지 못했어요: $CHROME"
  echo "       'Google Chrome' 앱이 Applications 폴더에 있는지 확인해 주세요."
  exit 1
fi

mkdir -p "$PROFILE_DIR"
nohup "$CHROME" \
  --remote-debugging-port=9222 \
  --user-data-dir="$PROFILE_DIR" \
  --no-first-run \
  --no-default-browser-check \
  >/dev/null 2>&1 &

for _ in 1 2 3 4 5 6 7 8 9 10; do
  if is_up; then
    echo "✅ 크롬(9222)을 켰어요. 이제 자동화 스크립트가 이 크롬에 연결됩니다."
    exit 0
  fi
  sleep 0.5
done

echo "[경고] 크롬을 실행했지만 5초 안에 9222 포트가 응답하지 않아요."
echo "       잠시 뒤 다시 확인해 보세요:  curl -s http://127.0.0.1:9222/json/version"
exit 1
