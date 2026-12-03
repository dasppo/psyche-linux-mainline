#!/sbin/openrc-run
# SPDX-License-Identifier: GPL-3.0-only

description="Restore a plausible system time before network synchronization"

depend() {
    provide clock
    before chronyd
}

restore_clock() {
    local image_time floor ceiling drift_time now source
    image_time=$(stat -c %Y "$1") || return 1
    if [ "$image_time" -le 0 ]; then
        eerror "Invalid clock reference on $1"
        return 1
    fi
    floor=$image_time
    source="image installation time"
    # Allow older images to boot, but reject the roughly 64-year RTC jump.
    ceiling=$((image_time + 32 * 365 * 86400))
    if [ -f "$2" ] && [ -s "$2" ] && drift_time=$(stat -c %Y "$2"); then
        if [ "$drift_time" -gt "$floor" ] && [ "$drift_time" -le "$ceiling" ]; then
            floor=$drift_time
            source="chrony drift file"
        fi
    fi

    now=$(date -u +%s) || return 1
    if [ "$now" -ge "$floor" ] && [ "$now" -le "$ceiling" ]; then
        return 0
    fi
    einfo "Restoring the system clock to epoch $floor ($source)"
    date -u -s "@$floor" >/dev/null || return 1
    # Some date implementations only print a warning if setting the clock fails.
    now=$(date -u +%s) || return 1
    [ "$now" -ge "$floor" ] && [ "$now" -le "$ceiling" ]
}

start() {
    ebegin "Checking the system clock"
    restore_clock /etc/init.d/psyche-rtc-sanity /var/lib/chrony/chrony.drift
    eend $? "Failed to restore a plausible system time"
}
