#!/usr/bin/env bash
# 遠端 rerank 探針——每次執行是一次**無狀態**的單點觀測。
#
# 為什麼需要它：線上問答的 cross-encoder rerank 可以走遠端 GPU（`RERANK_REMOTE_URL` 指向一台跑 TEI 的 Pod，
# `app/services/rerank.py` 的 `_RemoteCrossEncoder`）。那台 Pod 不見時 web 會自動退回本機 CPU、候選數降回 16——
# 問答照樣回得出來、/healthz 照樣綠，沒有人會知道品質與延遲已經退回去了，而 Pod 不會自己回來。
#
# 檢查三件事，照順序、任一失敗就停：
#   1. `GET /health` 回 200（Pod 活著、TEI 起來了）
#   2. `GET /info` 的 `model_id` 等於 `RERANK_MODEL`（跑的是不是同一顆模型；分數尺度不同的模型不能混用）
#   3. 一個極小的 `POST /rerank` 回 200 且帶分數（推論真的走得通）
#
# 設定從 repo 根的 `.env` 讀（web 用的同一份）：`RERANK_REMOTE_URL`、`RERANK_REMOTE_API_KEY`、`RERANK_MODEL`。
# **逐行解析、絕不 source**。金鑰只經 stdin 餵給 curl 的設定檔（`-K -`），不進 argv、不進任何輸出。
#
# 職責邊界（與 check_feed_health.sh 相同）：本檔只回報「此刻的事實」。incident 狀態、去重、提醒節奏、恢復判定、
# webhook 投遞全部屬於 P5（scripts/incident_handler.sh，**不改它**），由 deploy/systemd/report-mark-rerank-incident.service
# 以另一組 INCIDENT_* 環境變數跑。
#
# 刻意不用 Python／uv／.venv：與其他探針同一個理由（venv 損毀時相依它的探針會與被監控的東西一起死）。
# 這裡只用 curl／coreutils。
#
# 退出碼與 P5 的對應（incident_handler.sh 既有的分級，不必改它）：
#   0 → 健康
#   1 → CRITICAL「探針回報失敗」：Pod 連不上或 /health 不是 200（Pod 不見、被回收、還在開機）
#   2 → CRITICAL「探針回報失敗」：Pod 有回應但不能用——金鑰被拒、模型不符、/info 讀不懂、/rerank 失敗
#   3 → 不適用：`RERANK_REMOTE_URL` 是空的＝這台沒有用遠端 rerank。P5 把 3 當健康，不開事件
#       （unit 以 SuccessExitStatus=3 接受它）
#   4 → WARNING：探針自己不能執行（缺 curl、讀不到 .env）——是「我不知道」不是「壞了」
set -u

STEP_TIMEOUT="${RERANK_HEALTH_TIMEOUT:-10}"
HEALTH_RETRIES="${RERANK_HEALTH_RETRIES:-2}"
HEALTH_RETRY_WAIT="${RERANK_HEALTH_RETRY_WAIT:-5}"
DEFAULT_MODEL="BAAI/bge-reranker-v2-m3"

# 退出碼契約（tests/test_check_rerank_health.py 釘死；P5 依此分級）
EXIT_OK=0
EXIT_UNREACHABLE=1
EXIT_UNUSABLE=2
EXIT_NOT_APPLICABLE=3
EXIT_TOOLING=4

# 所有失敗訊息共用的一句：出事時該知道的現況與處置。
FALLBACK_NOTE="rerank 已自動退回本機 CPU、候選數 16；處置：在辦公室主機跑 scripts/rerank_pod.py on --yes（Pod 停著就啟動、不見就新建；見 docs/production_resilience.md「遠端 rerank 探針」）"

# repo 根由腳本自身位置推導（與 incident_handler.sh 同慣用語）
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
ENV_FILE="${RERANK_HEALTH_ENV_FILE:-$ROOT/.env}"

emit() {
    # status step http_code latency_ms attempts reason
    printf 'ts=%s component=rerank probe=remote_http status=%s step=%s http_code=%s latency_ms=%s attempts=%s reason=%s\n' \
        "$(date -Iseconds)" "$1" "$2" "$3" "$4" "$5" "$6"
}

command -v curl >/dev/null 2>&1 || {
    emit tooling none 000 0 0 curl_not_found
    echo "check_rerank_health: 找不到 curl，無法探測" >&2
    exit "$EXIT_TOOLING"
}

[ -r "$ENV_FILE" ] || {
    emit tooling none 000 0 0 env_file_unreadable
    echo "check_rerank_health: 讀不到 .env（repo 根），無法判斷這台有沒有用遠端 rerank" >&2
    exit "$EXIT_TOOLING"
}

# 從 .env 取一個鍵的值：取最後一筆 `KEY=…`（可有 `export ` 前綴），去掉頭尾空白與成對的引號；
# 沒加引號的值在「空白＋#」之後視為行內註解。檔案內容只當資料讀，不執行。
env_value() {
    local key="$1" line value=""
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        case "$line" in export[[:space:]]*) line="${line#export}"; line="${line#"${line%%[![:space:]]*}"}" ;; esac
        case "$line" in "$key="*) value="${line#*=}" ;; *) continue ;; esac
        value="${value#"${value%%[![:space:]]*}"}"
        case "$value" in
            \"*) value="${value#\"}"; value="${value%%\"*}" ;;
            \'*) value="${value#\'}"; value="${value%%\'*}" ;;
            \#*) value="" ;;
            *)   value="${value%%[[:space:]]#*}"
                 value="${value%"${value##*[![:space:]]}"}" ;;
        esac
    done < "$ENV_FILE"
    printf '%s' "$value"
}

BASE_URL="$(env_value RERANK_REMOTE_URL)"
while [ "${BASE_URL%/}" != "$BASE_URL" ]; do BASE_URL="${BASE_URL%/}"; done
API_KEY="$(env_value RERANK_REMOTE_API_KEY)"
MODEL="$(env_value RERANK_MODEL)"
[ -n "$MODEL" ] || MODEL="$DEFAULT_MODEL"

if [ -z "$BASE_URL" ]; then
    emit not_applicable none 000 0 0 remote_url_empty
    echo "check_rerank_health: RERANK_REMOTE_URL 是空的，這台沒有用遠端 rerank（不適用，不告警）" >&2
    exit "$EXIT_NOT_APPLICABLE"
fi

# 金鑰裡不該有控制字元；有的話就是設定寫壞了，不要把它送進 curl 的設定檔。
case "$API_KEY" in
    *[[:cntrl:]]*)
        emit tooling none 000 0 0 api_key_malformed
        echo "check_rerank_health: RERANK_REMOTE_API_KEY 含控制字元，檢查 .env" >&2
        exit "$EXIT_TOOLING"
        ;;
esac

# 一次 HTTP 請求。**URL 與金鑰都不進 argv**：以 curl 設定檔的形式從 stdin 餵進去（`-K -`），
# `ps` 看不到。結果放在 HTTP_CODE／HTTP_BODY／HTTP_MS／CURL_RC。
# 用法：request <path> [json 本體]
request() {
    local path="$1" data="${2:-}" out start_ns end_ns
    local esc_url esc_key
    esc_url="${BASE_URL//\\/\\\\}"; esc_url="${esc_url//\"/\\\"}"
    esc_key="${API_KEY//\\/\\\\}"; esc_key="${esc_key//\"/\\\"}"
    CURL_RC=0
    start_ns=$(date +%s%N)
    out="$(
        {
            printf 'url = "%s%s"\n' "$esc_url" "$path"
            [ -n "$API_KEY" ] && printf 'header = "Authorization: Bearer %s"\n' "$esc_key"
            if [ -n "$data" ]; then
                printf 'header = "Content-Type: application/json"\n'
                printf 'data = "%s"\n' "${data//\"/\\\"}"
            fi
        } | curl -s -w $'\n%{http_code}' --connect-timeout "$STEP_TIMEOUT" --max-time "$STEP_TIMEOUT" -K - 2>/dev/null
    )" || CURL_RC=$?
    end_ns=$(date +%s%N)
    HTTP_MS=$(( (end_ns - start_ns) / 1000000 ))
    HTTP_CODE="$(printf '%s' "$out" | tail -n1)"
    case "$HTTP_CODE" in ''|*[!0-9]*) HTTP_CODE=000 ;; esac
    HTTP_BODY="$(printf '%s' "$out" | head -n-1 | tr -d '\n' | head -c 4096)"
}

fail() {
    # exit_code step attempts reason 人看的原因
    emit alert "$2" "$HTTP_CODE" "$HTTP_MS" "$3" "$4"
    echo "check_rerank_health: $5。$FALLBACK_NOTE" >&2
    exit "$1"
}

# 401／403 在任何一步都是同一件事：金鑰被拒（TEI 設了 API_KEY 時每個端點都要 Bearer）。
auth_rejected() {
    case "$HTTP_CODE" in 401|403) return 0 ;; esac
    return 1
}

# ── 1. /health ─────────────────────────────────────────────────────────────
# 只有這一步重試：Pod 經代理對外，偶發的一次連線失敗或 5xx 不該直接變成一則告警。
attempt=0
while [ "$attempt" -lt "$HEALTH_RETRIES" ]; do
    attempt=$((attempt + 1))
    request /health
    [ "$HTTP_CODE" = "200" ] && break
    auth_rejected && break
    [ "$attempt" -lt "$HEALTH_RETRIES" ] && sleep "$HEALTH_RETRY_WAIT"
done
if auth_rejected; then
    fail "$EXIT_UNUSABLE" health "$attempt" auth_rejected "遠端 rerank 拒絕金鑰（/health 回 $HTTP_CODE；檢查 RERANK_REMOTE_API_KEY 與 Pod 的 API_KEY 是否一致）"
fi
if [ "$HTTP_CODE" = "000" ]; then
    fail "$EXIT_UNREACHABLE" health "$attempt" "unreachable_curl_rc_${CURL_RC}" "連不上遠端 rerank 的 Pod（/health 沒有回應，curl rc=$CURL_RC）"
fi
if [ "$HTTP_CODE" != "200" ]; then
    fail "$EXIT_UNREACHABLE" health "$attempt" "health_http_${HTTP_CODE}" "遠端 rerank 的 /health 回 $HTTP_CODE（Pod 不見、被回收或還沒起來）"
fi

# ── 2. /info：模型要相同 ───────────────────────────────────────────────────
request /info
if auth_rejected; then
    fail "$EXIT_UNUSABLE" info 1 auth_rejected "遠端 rerank 拒絕金鑰（/info 回 $HTTP_CODE；檢查 RERANK_REMOTE_API_KEY 與 Pod 的 API_KEY 是否一致）"
fi
if [ "$HTTP_CODE" != "200" ]; then
    fail "$EXIT_UNUSABLE" info 1 "info_http_${HTTP_CODE}" "遠端 rerank 的 /info 失敗（HTTP $HTTP_CODE，curl rc=$CURL_RC）"
fi
served="$(printf '%s' "$HTTP_BODY" | sed -n 's/.*"model_id"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -c 200)"
if [ -z "$served" ]; then
    fail "$EXIT_UNUSABLE" info 1 info_unreadable "遠端 rerank 的 /info 讀不出 model_id"
fi
if [ "$served" != "$MODEL" ]; then
    # 只收安全字元再印：這個字串來自遠端。
    served_safe="$(printf '%s' "$served" | tr -c 'A-Za-z0-9_./:-' '_')"
    fail "$EXIT_UNUSABLE" info 1 model_mismatch "遠端 rerank 跑的模型是 ${served_safe}，不是 RERANK_MODEL（${MODEL}）"
fi

# ── 3. 極小的 /rerank ──────────────────────────────────────────────────────
request /rerank '{"query":"ping","texts":["ping"],"raw_scores":true,"truncate":true}'
if auth_rejected; then
    fail "$EXIT_UNUSABLE" rerank 1 auth_rejected "遠端 rerank 拒絕金鑰（/rerank 回 $HTTP_CODE；檢查 RERANK_REMOTE_API_KEY 與 Pod 的 API_KEY 是否一致）"
fi
if [ "$HTTP_CODE" != "200" ]; then
    fail "$EXIT_UNUSABLE" rerank 1 "rerank_http_${HTTP_CODE}" "遠端 rerank 的 /rerank 失敗（HTTP $HTTP_CODE，curl rc=$CURL_RC）"
fi
case "$HTTP_BODY" in
    *'"score"'*) ;;
    *) fail "$EXIT_UNUSABLE" rerank 1 rerank_unreadable "遠端 rerank 的 /rerank 回 200 但沒有分數" ;;
esac

emit ok rerank "$HTTP_CODE" "$HTTP_MS" "$attempt" healthy
exit "$EXIT_OK"
