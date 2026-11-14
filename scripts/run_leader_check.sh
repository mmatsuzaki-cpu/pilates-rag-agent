#!/bin/bash
# 店長・リーダー基準チェック（毎日 10:20/13:20/16:20/19:20 起動）
#  前月分の下書きを松崎さんへDM → ✅でOKが付いたら #ピラティス_リーダー に投稿
#  済み判定は data/leader_check/state.json（投稿済みなら即終了）
cd "$(dirname "$0")/.." || exit 1
mkdir -p output/logs
LOG="output/logs/leader_check_$(date +%Y-%m).log"
{
    echo "==== leader_check $(date '+%Y-%m-%d %H:%M:%S')"
    # バリュー360スプシの「自己評価」「相互評価」タブを1日1回作り直す（フォームの新しい回答を反映）
    MARK="data/leader_check/value360_$(date +%Y-%m-%d).done"
    if [ ! -f "$MARK" ]; then
        /usr/bin/env python3 src/value360_tabs.py && date > "$MARK"
    fi
    /usr/bin/env python3 src/leader_check.py --auto
    echo "完了 rc=$? $(date '+%H:%M:%S')"
} >> "$LOG" 2>&1
