#!/bin/sh
# Boot the harness emulator, serve adb on every interface at 5037 for the apps-runner (interop/apps/android_device.py),
# and make Caddy's internal root a system CA. Readiness: /tmp/ready, made last, once the emulator is set up.
set -eu
ROOT=/caddy-data/harness-root.crt
i=0
while [ ! -s "$ROOT" ]; do
    i=$((i + 1)); [ "$i" -gt 60 ] && { echo "boot: no CA at $ROOT after 60s" >&2; exit 1; }
    sleep 1
done
[ -e /dev/kvm ] || { echo "boot: no /dev/kvm: run the emulator service with the kvm device" >&2; exit 1; }

# A fresh data partition every boot: no state carries from one run to the next. `-gpu guest` renders inside the guest,
# so the emulator's host-side renderer (gfxstream) never runs: under swiftshader_indirect and swangle_indirect it
# crashes the whole emulator when some apps draw (Summit, Thunder).
emulator -avd harness -no-window -no-audio -no-boot-anim -no-snapshot -wipe-data -gpu guest \
    -no-metrics -netdelay none -netspeed full &
emulator=$!
# One adb server for the whole life of the container, listening on every interface: the runner connects to
# android-emulator:5037, and this script's own adb commands use the same server.
adb -a -P 5037 start-server
adb wait-for-device
i=0
until [ "$(adb shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" = 1 ]; do
    i=$((i + 1)); [ "$i" -gt 300 ] && { echo "boot: the emulator never finished booting" >&2; exit 1; }
    sleep 1
done

# The system CA store is read-only: /system/etc/security/cacerts up to Android 13, the conscrypt APEX's cacerts from 14
# on. A tmpfs over /system/etc/security/cacerts, refilled with the stock roots plus the harness root, needs no remount and
# no reboot. From 14 on it is then bind-mounted over the APEX directory inside zygote's mount namespace (and those of the
# apps already running), so every app started afterwards reads it. Named by OpenSSL's old subject hash, as Android names
# its roots.
hash=$(openssl x509 -inform PEM -subject_hash_old -in "$ROOT" -noout)
# adbd restarts as root; just after boot it can drop the request ("unable to connect for root: closed")
i=0
until [ "$(adb shell id -u 2>/dev/null | tr -d '\r')" = 0 ]; do
    i=$((i + 1)); [ "$i" -gt 30 ] && { echo "boot: adbd never ran as root" >&2; exit 1; }
    adb root > /dev/null 2>&1 || true
    sleep 2
    adb wait-for-device
done

# Certificate Transparency: from Android 17 an app targeting it refuses a certificate without SCTs that chains to a
# system CA, and the harness CA's certificates can have none (Summit: "NOT_ENOUGH_SCTS"). A real instance's publicly
# logged certificate has them, so this is the harness's own artefact. Its switches are read-only flags; the documented
# off state is a device with no CT log list ("if no log list is available on the device ... CT enforcement will be
# disabled", developer.android.com/privacy-and-security/certificate-transparency-policy). So the list the boot
# downloaded goes, and an immutable empty file takes the directory's place, which the updater cannot replace.
adb shell "set -e
    if [ -d /data/misc/keychain ]; then
        rm -rf /data/misc/keychain/ct
        touch /data/misc/keychain/ct
        chattr +i /data/misc/keychain/ct
    fi"
adb push "$ROOT" "/data/local/tmp/$hash.0" > /dev/null
adb shell "set -e
    stock=/system/etc/security/cacerts
    [ -d /apex/com.android.conscrypt/cacerts ] && stock=/apex/com.android.conscrypt/cacerts
    mkdir -p -m 700 /data/local/tmp/cacerts
    cp \$stock/* /data/local/tmp/cacerts/
    mount -t tmpfs tmpfs /system/etc/security/cacerts
    cp /data/local/tmp/cacerts/* /system/etc/security/cacerts/
    cp /data/local/tmp/$hash.0 /system/etc/security/cacerts/
    chown root:root /system/etc/security/cacerts/*
    chmod 644 /system/etc/security/cacerts/*
    chcon u:object_r:system_file:s0 /system/etc/security/cacerts/*
    if [ -d /apex/com.android.conscrypt/cacerts ]; then
        for zygote in \$(pidof zygote) \$(pidof zygote64); do
            nsenter --mount=/proc/\$zygote/ns/mnt -- mount --bind /system/etc/security/cacerts /apex/com.android.conscrypt/cacerts
            for pid in \$(ps -o PID= -P \$zygote); do
                nsenter --mount=/proc/\$pid/ns/mnt -- mount --bind /system/etc/security/cacerts /apex/com.android.conscrypt/cacerts || true
            done
        done
    fi
    settings put global window_animation_scale 0
    settings put global transition_animation_scale 0
    settings put global animator_duration_scale 0"
adb shell "ls /system/etc/security/cacerts/$hash.0" > /dev/null
if adb shell "[ -d /apex/com.android.conscrypt/cacerts ]"; then
    zygote=$(adb shell "pidof zygote64 || pidof zygote" | tr -d '\r' | cut -d' ' -f1)
    adb shell "nsenter --mount=/proc/$zygote/ns/mnt -- ls /apex/com.android.conscrypt/cacerts/$hash.0" > /dev/null \
        || { echo "boot: the harness CA is not in zygote's view of the conscrypt APEX" >&2; exit 1; }
fi
# Chrome (and so every app's custom-tab login) trusts its own root store plus the user's CAs, never the system's: the
# harness root goes in the user store too (where Settings would put it). Chrome counts a user CA as private, so it also
# takes that CA's certificate for a reserved name such as piefed.test, which it refuses from a public root
# (ERR_CERT_NON_UNIQUE_NAME). The system WebView does count the system copy as public and refuses piefed.test: a
# WebView login cannot pass here, and the apps that offer one log in through the browser instead (test_android_apps).
# --disable-fre: Chrome's first-run screens, read from this file on a debuggable image (the one that lets `adb root`).
adb shell "set -e
    mkdir -p /data/misc/user/0/cacerts-added
    cp /data/local/tmp/$hash.0 /data/misc/user/0/cacerts-added/$hash.0
    chown -R system:system /data/misc/user/0/cacerts-added
    chmod 644 /data/misc/user/0/cacerts-added/$hash.0
    restorecon -R /data/misc/user/0/cacerts-added
    echo '_ --disable-fre --no-first-run --no-default-browser-check' > /data/local/tmp/chrome-command-line
    chmod 644 /data/local/tmp/chrome-command-line"
# Android's connectivity check, pointed at the harness (connectivity.test, Caddyfile) so the network is validated, not
# "No internet": apps hold back on an unvalidated one (WorkManager's network constraints among them). Wi-Fi off and on
# again has it checked anew.
adb shell "set -e
    settings put global captive_portal_https_url https://connectivity.test/generate_204
    settings put global captive_portal_http_url http://connectivity.test/generate_204
    settings put global captive_portal_fallback_url http://connectivity.test/generate_204
    settings put global captive_portal_other_fallback_urls http://connectivity.test/generate_204
    svc data disable"
# Wi-Fi alone (mobile data off: apps that sync on Wi-Fi only wait on a cellular one), checked anew by turning it off
# and on and joining the emulator's open network (AndroidWifi) again; again until it is up and validated
# Whether Android counts the Wi-Fi network as validated, which is what apps wait for.
validated() { adb shell dumpsys connectivity | grep -E 'Transports: WIFI.*VALIDATED' > /dev/null; }
for attempt in 1 2 3 4; do
    adb shell "svc wifi disable; sleep 2; svc wifi enable; sleep 3; cmd wifi connect-network AndroidWifi open" \
        > /dev/null 2>&1 || true
    for _ in $(seq 20); do validated && break; sleep 2; done
    validated && break
done
validated && echo "boot: Wi-Fi is up and validated" || echo "boot: Wi-Fi is not validated (apps may hold back)" >&2
echo "boot: $(adb shell dumpsys webviewupdate | grep -m1 'Current WebView package' | tr -d '\r')"
echo "boot: ready (harness CA $hash.0)"
touch /tmp/ready
wait $emulator
