# shellcheck shell=bash disable=SC2034
# Single list of the monitor's units, sourced by install.sh, uninstall.sh and bin/netmon.
# To add a collector: create systemd/<name>.service.in and .timer.in, then add <name> here.
TIMER_LIST="netcheck net_advanced speed_logger multi_speed sys_monitor device_scan port_scan dns_check wifi_scan pi_health alerts path_monitor link_health modem_stats modem_link hop_loss daily_baseline routerlog_watch lan_speed service_check quality_score weather daily_summary selfcheck review_digest weekly_report monthly_report backup maintenance abuse_report selfimprove ci_watch"
SERVICE_LIST="netmon-api netmon-web netmon-blip netmon-share netmon-routerlog netmon-gateway netmon-capture netmon-noise"
