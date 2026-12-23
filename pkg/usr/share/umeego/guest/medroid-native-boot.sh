#!/bin/sh
# Native AArch32 MeeGo 1.2 Harmattan PR1.3 UI bootstrap (Phase 4, inside userns).
# Runs directly on the host ARM64 kernel via CONFIG_COMPAT (zero QEMU TCG).
set -eu

export PATH=/sbin:/bin:/usr/sbin:/usr/bin
export HOME=/home/user
export USER=user
export LOGNAME=user
export DISPLAY=${MEDROID_DISPLAY:-:9}
export DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/n00-shell-session-bus
export QT_IM_MODULE=MInputContext
export LANG=${LANG:-en_US.UTF-8}

HELPER_DIR=/usr/local/libexec/medroid
NATIVE_HELPERS=/usr/local/lib/medroid-helpers
ORIENT_DIR=/tmp/n00-qemu-orientation
LOG_DIR=/tmp/medroid-logs
mkdir -p "$LOG_DIR" /var/run/dbus /var/lib/dbus /dev/shm /tmp/.X11-unix /run/medroid
chmod 1777 /tmp /dev/shm /var/run 2>/dev/null || true

# Copy host-injected control token where sailfish-exit expects it.
if [ -r /run/medroid/hostctl.token ]; then
    cp -f /run/medroid/hostctl.token /tmp/medroid-ctl.token 2>/dev/null || true
    chmod 0600 /tmp/medroid-ctl.token 2>/dev/null || true
fi

# System bus config compatible with single-UID unprivileged user namespace (no setuid).
cat > /tmp/medroid-sysbus.conf <<'EOF'
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>system</type>
  <listen>unix:path=/var/run/dbus/system_bus_socket</listen>
  <auth>EXTERNAL</auth>
  <auth>ANONYMOUS</auth>
  <allow_anonymous/>
  <standard_system_servicedirs/>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
    <allow user="*"/>
  </policy>
</busconfig>
EOF

cat > /tmp/medroid-sessbus.conf <<'EOF'
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:path=/tmp/n00-shell-session-bus</listen>
  <auth>EXTERNAL</auth>
  <auth>ANONYMOUS</auth>
  <allow_anonymous/>
  <standard_session_servicedirs/>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
    <allow user="*"/>
  </policy>
</busconfig>
EOF

wait_sock() {
    s="$1"; max_ms="$2"
    perl -e '
        my ($p, $m) = @ARGV;
        my $t = 0;
        while (!-S $p && $t < $m) { select(undef, undef, undef, 0.02); $t += 20; }
        exit(-S $p ? 0 : 1);
    ' "$s" "$max_ms"
}

wait_x11() {
    n="$1"; max_ms="$2"
    perl -MSocket -e '
        my ($n, $m) = @ARGV;
        my $path = "/tmp/.X11-unix/X$n";
        my $t = 0;
        while ($t < $m) {
            exit(0) if -S $path;
            socket(my $s, PF_UNIX, SOCK_STREAM, 0);
            if ($s && connect($s, pack_sockaddr_un("\0$path"))) { close($s); exit(0); }
            close($s) if $s;
            select(undef, undef, undef, 0.02);
            $t += 20;
        }
        exit(1);
    ' "$n" "$max_ms"
}

# Prepare ContextKit provider registry and export GUI/EGL environment BEFORE
# launching dbus-daemon --session so every D-Bus-activated Harmattan app
# (Calculator, Clock, Calendar, Settings, Notes, etc.) inherits them.
rm -rf "$ORIENT_DIR"
mkdir -m 0755 -p "$ORIENT_DIR/providers"
cp /usr/share/contextkit/providers/*.context "$ORIENT_DIR/providers/" 2>/dev/null || true
if [ -f "$ORIENT_DIR/providers/com.nokia.SensorService.context" ]; then
    perl -0777 -i -pe 's{<key name="(?:Screen[.]TopEdge|Position[.]IsFlat)"/>}{}g' \
        "$ORIENT_DIR/providers/com.nokia.SensorService.context" || true
fi
cat > "$ORIENT_DIR/providers/org.harmattan.QemuOrientation.context" <<'EOF'
<?xml version="1.0"?>
<provider xmlns="http://contextkit.freedesktop.org/Provider" bus="session" service="org.harmattan.QemuOrientation">
  <key name="Screen.TopEdge"/>
  <key name="Position.IsFlat"/>
</provider>
EOF
if [ -x "$NATIVE_HELPERS/medroid-battery-provider" ]; then
    rm -f "$ORIENT_DIR/providers/battery.context" \
          "$ORIENT_DIR/providers/com.nokia.icd2.context" \
          "$ORIENT_DIR/providers/bluez.context" \
          "$ORIENT_DIR/providers/profile.context" \
          "$ORIENT_DIR/providers/com.nokia.csd.CSNet.context" \
          "$ORIENT_DIR/providers/com.nokia.positioningd.context" \
          "$ORIENT_DIR/providers/mce.context"
    if [ -f "$ORIENT_DIR/providers/com.nokia.SensorService.context" ]; then
        perl -0777 -i -pe 's{<key name="Screen[.]IsCovered"/>}{}g' \
            "$ORIENT_DIR/providers/com.nokia.SensorService.context" || true
    fi
    if [ -f "$ORIENT_DIR/providers/com.nokia.CallUi.Context.context" ]; then
        perl -0777 -i -pe 's{<key name="Phone[.]Call"\s*/>}{}g' \
            "$ORIENT_DIR/providers/com.nokia.CallUi.Context.context" || true
    fi
    cat > "$ORIENT_DIR/providers/org.medroid.Battery.context" <<'EOF'
<?xml version="1.0"?>
<provider xmlns="http://contextkit.freedesktop.org/Provider" bus="session" service="org.medroid.Battery">
  <key name="Battery.ChargePercentage"/>
  <key name="Battery.ChargeBars"/>
  <key name="Battery.OnBattery"/>
  <key name="Battery.LowBattery"/>
  <key name="Battery.IsCharging"/>
  <key name="System.OfflineMode"/>
  <key name="System.InternetEnabled"/>
  <key name="System.WlanEnabled"/>
  <key name="System.PowerSaveMode"/>
  <key name="Internet.NetworkState"/>
  <key name="Internet.NetworkType"/>
  <key name="Internet.NetworkName"/>
  <key name="Internet.SignalStrength"/>
  <key name="Bluetooth.Enabled"/>
  <key name="Bluetooth.Visible"/>
  <key name="Bluetooth.Connected"/>
  <key name="Profile.Name"/>
  <key name="Cellular.RegistrationStatus"/>
  <key name="Cellular.ServiceStatus"/>
  <key name="Cellular.SignalBars"/>
  <key name="Cellular.SignalStrength"/>
  <key name="Cellular.NetworkName"/>
  <key name="Cellular.ExtendedNetworkName"/>
  <key name="Cellular.Technology"/>
  <key name="Cellular.DataTechnology"/>
  <key name="Cellular.PacketData"/>
  <key name="Phone.Call"/>
  <key name="Location.SatPositioningState"/>
  <key name="Location.Coordinates"/>
  <key name="Screen.Blanked"/>
  <key name="Screen.IsCovered"/>
</provider>
EOF
fi
[ -n "${MEDROID_MT_SHM:-}" ] && export MEDROID_MT_SHM
export CONTEXT_PROVIDERS="$ORIENT_DIR/providers"
export QT_GRAPHICSSYSTEM=raster
export M_FORCE_LOCAL_THEME=1
mkdir -p /home/user/.gstreamer-0.10 /home/user/MyDocs/DCIM 2>/dev/null || true
export GST_REGISTRY=/home/user/.gstreamer-0.10/registry-medroid.arm.bin
if [ -d /usr/local/lib/medroid-egl ]; then
    export LD_LIBRARY_PATH="/usr/local/lib/medroid-egl${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
# Bridge host PulseAudio socket + cookie so all Harmattan apps (ALSA, libpulse,
# GStreamer, meegofeedbackd) play audio and record via the host microphone.
if [ -r /run/medroid/pulse/cookie ]; then
    mkdir -p /home/user /root 2>/dev/null || true
    cp -f /run/medroid/pulse/cookie /home/user/.pulse-cookie 2>/dev/null || true
    cp -f /run/medroid/pulse/cookie /root/.pulse-cookie 2>/dev/null || true
    chmod 0600 /home/user/.pulse-cookie /root/.pulse-cookie 2>/dev/null || true
    export PULSE_COOKIE=/run/medroid/pulse/cookie
fi
if [ -S /var/run/pulse/native ]; then
    export PULSE_SERVER=unix:/var/run/pulse/native
    [ -r /etc/pulse/client.conf ] && export PULSE_CLIENTCONFIG=/etc/pulse/client.conf
fi
FEEDBACK_PRELOAD=""
for fso in libmedroid_immvibe_shim.so libmedroid_ngf_shim.so; do
    if [ -f "$NATIVE_HELPERS/$fso" ] && [ "${MEDROID_NO_FEEDBACK_SHIM:-0}" != "1" ]; then
        FEEDBACK_PRELOAD="${FEEDBACK_PRELOAD:+$FEEDBACK_PRELOAD:}$NATIVE_HELPERS/$fso"
    fi
done
BASE_PRELOAD=""
if [ -f "$NATIVE_HELPERS/libmedroid_xi2_touch.so" ] && [ "${MEDROID_NO_XI2_TOUCH:-0}" != "1" ]; then
    BASE_PRELOAD="$NATIVE_HELPERS/libmedroid_xi2_touch.so"
fi
if [ -n "$FEEDBACK_PRELOAD" ]; then
    BASE_PRELOAD="${BASE_PRELOAD:+$BASE_PRELOAD:}$FEEDBACK_PRELOAD"
fi
if [ -n "$BASE_PRELOAD" ]; then
    export LD_PRELOAD="$BASE_PRELOAD"
fi

dbus-uuidgen --ensure=/var/lib/dbus/machine-id 2>/dev/null || true

rm -f /var/run/dbus/pid /var/run/dbus/system_bus_socket /tmp/n00-shell-session-bus
dbus-daemon --nofork --config-file=/tmp/medroid-sysbus.conf >"$LOG_DIR/system-dbus.log" 2>&1 &
dbus-daemon --nofork --config-file=/tmp/medroid-sessbus.conf >"$LOG_DIR/session-dbus.log" 2>&1 &

disp_num=${DISPLAY#:}
wait_sock /var/run/dbus/system_bus_socket 5000 || echo "MEDROID_WARN: system dbus timeout"
wait_sock /tmp/n00-shell-session-bus 5000 || echo "MEDROID_WARN: session dbus timeout"
wait_x11 "$disp_num" 10000 || { echo "MEDROID_ERR: X$disp_num missing"; exit 1; }

# Portrait orientation provider (Screen.TopEdge = top) & host battery bridge
if [ -x "$HELPER_DIR/n00-orientation-provider" ]; then
    mkfifo "$ORIENT_DIR/control"
    sh -c "exec 3<>'$ORIENT_DIR/control'; exec '$HELPER_DIR/n00-orientation-provider' top <&3" >"$LOG_DIR/orientation.log" 2>&1 &
fi
if [ -x "$NATIVE_HELPERS/medroid-battery-provider" ]; then
    "$NATIVE_HELPERS/medroid-battery-provider" >"$LOG_DIR/battery.log" 2>&1 &
fi

# mthemedaemon
rm -f /var/run/m.mthemedaemon /tmp/m.mthemedaemon
ln -s /var/run/m.mthemedaemon /tmp/m.mthemedaemon
mthemedaemon >"$LOG_DIR/mthemedaemon.log" 2>&1 &
wait_sock /var/run/m.mthemedaemon 15000 || echo "MEDROID_WARN: mthemedaemon timeout"

# Optional mcompositor (requires Phase 4 32-bit EGL/GLES2 bridge) with respawn loop
STOP_FLAG=/tmp/medroid-stopping
rm -f "$STOP_FLAG"
if [ "${MEDROID_NO_COMPOSITOR:-0}" != "1" ]; then
    (
        use_handoff=1
        [ "${MEDROID_NO_HANDOFF:-0}" = "1" ] && use_handoff=0
        restarts=0
        window_start=$(date +%s 2>/dev/null || echo 0)
        handoff_crashes=0
        while [ ! -f "$STOP_FLAG" ]; do
            comp_preload=""
            if [ "$use_handoff" = "1" ] && [ -f "$HELPER_DIR/n00-compositor-handoff.so" ]; then
                comp_preload="$HELPER_DIR/n00-compositor-handoff.so"
            fi
            if [ -f "$NATIVE_HELPERS/libmedroid_swipe_shim.so" ] && [ "${MEDROID_NO_SWIPE_SHIM:-0}" != "1" ]; then
                comp_preload="${comp_preload:+$comp_preload:}$NATIVE_HELPERS/libmedroid_swipe_shim.so"
            fi
            for extra_so in libmedroid_immvibe_shim.so libmedroid_ngf_shim.so; do
                if [ -f "$NATIVE_HELPERS/$extra_so" ]; then
                    comp_preload="${comp_preload:+$comp_preload:}$NATIVE_HELPERS/$extra_so"
                fi
            done
            set +e
            if [ -n "$comp_preload" ]; then
                LD_PRELOAD="$comp_preload" mcompositor -nohung >>"$LOG_DIR/mcompositor.log" 2>&1
            else
                LD_PRELOAD="" mcompositor -nohung >>"$LOG_DIR/mcompositor.log" 2>&1
            fi
            rc=$?
            set -e
            echo "MEDROID_MCOMP_EXITED rc=$rc handoff=$use_handoff" >>"$LOG_DIR/mcompositor.log"
            [ -f "$STOP_FLAG" ] && break
            if [ "$use_handoff" = "1" ]; then
                if [ "$rc" -ge 122 ] && [ "$rc" -le 128 ]; then
                    use_handoff=0
                    echo "MEDROID_MCOMP_FALLBACK_NO_HANDOFF rc=$rc" >>"$LOG_DIR/mcompositor.log"
                elif [ "$rc" -eq 134 ] || [ "$rc" -eq 139 ]; then
                    handoff_crashes=$((handoff_crashes + 1))
                    if [ "$handoff_crashes" -ge 2 ]; then
                        use_handoff=0
                        echo "MEDROID_MCOMP_FALLBACK_NO_HANDOFF crashes=$handoff_crashes" >>"$LOG_DIR/mcompositor.log"
                    fi
                fi
            fi
            now_s=$(date +%s 2>/dev/null || echo 0)
            if [ $((now_s - window_start)) -ge 60 ]; then
                window_start=$now_s
                restarts=0
            fi
            restarts=$((restarts + 1))
            if [ "$restarts" -gt 6 ]; then
                echo "MEDROID_MCOMP_RESPAWN_PAUSED" >>"$LOG_DIR/mcompositor.log"
                sleep 5
                restarts=0
                window_start=$(date +%s 2>/dev/null || echo 0)
            else
                sleep 0.3 2>/dev/null || sleep 1
            fi
        done
    ) </dev/null >/dev/null 2>&1 &
    # Wait briefly for compositor initialization (up to 4s)
    perl -e '
        my $t = 0;
        while ($t < 4000) {
            if (open my $f, "<", "/tmp/medroid-logs/mcompositor.log") {
                local $/; my $c = <$f> // "";
                last if $c =~ /No EGL tfp support|N00_COMPOSITOR_HANDOFF|MEDROID_SWIPE_WIDTH/;
            }
            select(undef, undef, undef, 0.05); $t += 50;
        }
    '
fi

echo "MEDROID_NATIVE_UI_STARTING"
meegotouchhome -local-theme -graphicssystem raster >"$LOG_DIR/meegotouchhome.log" 2>&1 &
HOME_PID=$!

# Start optional sysuid, meegofeedbackd, and Maliit keyboard unless minimal mode is requested
if [ "${MEDROID_MINIMAL_UI:-0}" != "1" ]; then
    (
        if [ -x /usr/bin/meegofeedbackd ] && [ "${MEDROID_NO_FEEDBACK:-0}" != "1" ]; then
            if [ ! -f /home/user/.gconf/meegotouch/input_feedback/volume/%gconf.xml ] && [ -x /usr/bin/gconftool-2 ]; then
                gconftool-2 --type string --set /meegotouch/input_feedback/volume/pulse medium 2>/dev/null || true
                gconftool-2 --type string --set /meegotouch/input_feedback/volume/vibra high 2>/dev/null || true
            fi
            fb_preload="$FEEDBACK_PRELOAD"
            if [ -f "$NATIVE_HELPERS/libmedroid_ts_shim.so" ] && [ -p /dev/input/ts ]; then
                fb_preload="${fb_preload:+$fb_preload:}$NATIVE_HELPERS/libmedroid_ts_shim.so"
            fi
            (
                while [ ! -f "$STOP_FLAG" ]; do
                    set +e
                    LD_PRELOAD="$fb_preload" /usr/bin/meegofeedbackd --log >>"$LOG_DIR/meegofeedbackd.log" 2>&1
                    rc=$?
                    set -e
                    echo "MEDROID_FEEDBACKD_EXITED rc=$rc" >>"$LOG_DIR/meegofeedbackd.log"
                    [ -f "$STOP_FLAG" ] && break
                    sleep 2
                done
            ) </dev/null >/dev/null 2>&1 &
        fi
        # Wait briefly for battery/network provider so sysuid gets real bars on first paint
        perl -e '
            my $t = 0;
            while ($t < 1500) {
                if (open my $f, "<", "/tmp/medroid-logs/battery.log") {
                    local $/; my $c = <$f> // "";
                    last if $c =~ /MEDROID_BATTERY_PROVIDER_READY/;
                }
                select(undef, undef, undef, 0.05); $t += 50;
            }
        '
        sleep 1
        if [ -x /usr/bin/sysuid ]; then
            sys_preload=""
            if [ -f "$NATIVE_HELPERS/libmedroid_battery_shim.so" ]; then
                sys_preload="$NATIVE_HELPERS/libmedroid_battery_shim.so"
            fi
            if [ -n "$BASE_PRELOAD" ]; then
                sys_preload="${sys_preload:+$sys_preload:}$BASE_PRELOAD"
            fi
            (
                while [ ! -f "$STOP_FLAG" ]; do
                    set +e
                    if [ -n "$sys_preload" ]; then
                        LD_PRELOAD="$sys_preload" sysuid -local-theme -graphicssystem raster >>"$LOG_DIR/sysuid.log" 2>&1
                    else
                        LD_PRELOAD="" sysuid -local-theme -graphicssystem raster >>"$LOG_DIR/sysuid.log" 2>&1
                    fi
                    rc=$?
                    set -e
                    echo "MEDROID_SYSUID_EXITED rc=$rc" >>"$LOG_DIR/sysuid.log"
                    [ -f "$STOP_FLAG" ] && break
                    sleep 1
                done
            ) </dev/null >/dev/null 2>&1 &
        fi
        if [ -x /usr/bin/meego-im-uiserver ] && [ "${MEDROID_NO_IM:-0}" != "1" ]; then
            sleep 1
            meego-im-uiserver -use-self-composition -software -local-theme -graphicssystem raster >"$LOG_DIR/maliit.log" 2>&1 &
        fi
    ) </dev/null >/dev/null 2>&1 &
fi

# Silence noisy tracker-store D-Bus errors when running single-UID userns
mkdir -p /root/.local/share/tracker /home/user/.local/share/tracker 2>/dev/null || true

# Stay alive as PID-namespace init until meegotouchhome exits or SIGTERM arrives
trap ': > "$STOP_FLAG"; kill -TERM -1 2>/dev/null || true; exit 0' TERM INT
wait "$HOME_PID"
rc=$?
: > "$STOP_FLAG"
echo "MEDROID_NATIVE_HOME_EXITED rc=$rc"
exit "$rc"
