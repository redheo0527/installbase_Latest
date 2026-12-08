#!/bin/bash

# 1. 경로 정의
BASE_DIR="/srv/django/config/installbase"
REFRESH_TOKEN_FILE="$BASE_DIR/refresh_token"
ACCESS_TOKEN_FILE="$BASE_DIR/access_token"
LOG_FILE="/var/log/ib_warranty_update_log/token_refresh.log"

# 2. 기존 Refresh Token 읽기 (파일 존재 확인 및 공백 제거)
if [ ! -s "$REFRESH_TOKEN_FILE" ]; then
    echo "$(date): [오류] Refresh Token 파일이 비어있거나 없습니다." >> "$LOG_FILE"
    exit 1
fi

# 파일에서 기존 리프레시 토큰 읽기
OLD_REFRESH=$(tr -d '\r\n ' < "$REFRESH_TOKEN_FILE")

# 3. API 호출
# --data 부분에서 변수를 '"$OLD_REFRESH"'로 감싸 JSON 형식을 유지합니다.
RESPONSE=$(curl --request POST \
  --url https://api.activeiq.netapp.com/v1/tokens/accessToken \
  --header 'Accept: application/json' \
  --header 'Content-Type: application/json' \
  --data '{"refresh_token":"'"$OLD_REFRESH"'"}' \
  --silent)

# 4. 새로운 토큰 추출 (jq -r 옵션으로 양 끝 따옴표 제거)
# .access_token과 .refresh_token 키를 사용합니다.
NEW_ACCESS=$(echo "$RESPONSE" | jq -r '.access_token // empty')
NEW_REFRESH=$(echo "$RESPONSE" | jq -r '.refresh_token // empty')

# 5. 결과 검증 및 파일 저장
if [ -n "$NEW_ACCESS" ] && [ "$NEW_ACCESS" != "null" ]; then
    
    # Access Token 저장 (기존 내용 삭제 후 순수 문자열만 기록)
    echo -n "$NEW_ACCESS" > "$ACCESS_TOKEN_FILE"
    
    # Refresh Token 저장 (새 토큰이 응답에 포함된 경우에만 교체)
    if [ -n "$NEW_REFRESH" ] && [ "$NEW_REFRESH" != "null" ]; then
        echo -n "$NEW_REFRESH" > "$REFRESH_TOKEN_FILE"
        echo "$(date): [성공] Access 및 Refresh 토큰(순수 문자열) 갱신 완료" >> "$LOG_FILE"
    else
        echo "$(date): [성공] Access 토큰 갱신 완료 (새 Refresh 토큰 없음)" >> "$LOG_FILE"
    fi
else
    # 추출 실패 시 (응답 에러 등) 응답 전문을 로그에 남김
    echo "$(date): [실패] 토큰 추출 실패. API 응답: $RESPONSE" >> "$LOG_FILE"
    exit 1
fi
