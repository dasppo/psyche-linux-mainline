#!/bin/sh
# Set a fallback clock before network time synchronization.
YEAR=$(date +%Y 2>/dev/null || echo 1970)
if [ "$YEAR" -lt 2026 ] || [ "$YEAR" -gt 2040 ]; then
    echo "[psyche-rtc] 检测到异常系统年份 ($YEAR)，重置至安全基线 2026-11-24 00:00:00 UTC"
    date -u -s "2026-11-24 00:00:00" >/dev/null 2>&1 || true
fi
