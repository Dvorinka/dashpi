#!/bin/sh
rfkill unblock all || true
i=0
while [ ! -e /sys/class/net/wlan0 ] && [ "$i" -lt 80 ]; do
    sleep 0.1
    i=$((i + 1))
done
iw reg set CZ || true
ip link set wlan0 up || true
ip addr replace 10.42.0.1/24 dev wlan0
iw dev wlan0 set power_save off || true
mkdir -p /run/wpa_supplicant
# Persistent Wi-Fi logs on the FAT partition (survive power cuts, unlike the journal);
# fall back to /run if the card is momentarily read-only so the AP still starts.
NETLOG=/run/dashpi-net.log
if touch /boot/firmware/dashpi-wpa.log /boot/firmware/dashpi-dnsmasq.log 2>/dev/null; then
    NETLOG=/boot/firmware
fi
/usr/sbin/wpa_supplicant -B -s -D nl80211 -i wlan0 -c /etc/wpa_supplicant/dashpi-ap.conf -P /run/dashpi-wpa.pid -f "$NETLOG/dashpi-wpa.log"
if [ -e /sys/class/net/usb0 ]; then
    ip link set usb0 up || true
    ip addr replace 10.42.1.1/24 dev usb0
fi
/usr/sbin/dnsmasq \
    --conf-file=/dev/null \
    --pid-file=/run/dashpi-dnsmasq.pid \
    --bind-dynamic \
    --interface=wlan0 \
    --interface=usb0 \
    --except-interface=lo \
    --dhcp-range=interface:wlan0,10.42.0.10,10.42.0.250,255.255.255.0,12h \
    --dhcp-range=interface:usb0,10.42.1.10,10.42.1.50,255.255.255.0,12h \
    --dhcp-option=interface:wlan0,3,10.42.0.1 \
    --dhcp-option=interface:wlan0,6,10.42.0.1 \
    --dhcp-option=interface:usb0,3 \
    --dhcp-option=interface:usb0,6 \
    --no-resolv \
    --no-hosts \
    --address=/dashpi.local/10.42.0.1 \
    --dhcp-leasefile=/run/dashpi-dnsmasq.leases \
    --log-facility="$NETLOG/dashpi-dnsmasq.log"
iw dev wlan0 set power_save off || true
