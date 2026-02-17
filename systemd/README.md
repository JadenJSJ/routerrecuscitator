# Router Watchdog systemd setup

1. Run the installer from this repository:

```bash
REPO_PATH=/absolute/path/to/routerrecuscitator
sudo "$REPO_PATH"/install.sh
```

2. Edit `/etc/router-watchdog.env` with your credentials and optional webhook URL.

If you prefer not to use the installer script, manual setup is:

```bash
REPO_PATH=/absolute/path/to/routerrecuscitator
sudo mkdir -p /opt/routerrecuscitator
sudo cp -a "$REPO_PATH"/. /opt/routerrecuscitator/
if [ ! -f /etc/router-watchdog.env ]; then sudo cp /opt/routerrecuscitator/systemd/router-watchdog.env.example /etc/router-watchdog.env; fi
sudo ln -sf /opt/routerrecuscitator/systemd/router-watchdog.service /etc/systemd/system/router-watchdog.service
sudo systemctl daemon-reload
sudo systemctl enable --now router-watchdog.service
sudo systemctl restart router-watchdog.service
```

## Useful commands

```bash
sudo systemctl status router-watchdog.service
sudo journalctl -u router-watchdog.service -f
sudo systemctl restart router-watchdog.service
```

## CSV log

The script writes outage/reboot events to `LOG_CSV_PATH` from `/etc/router-watchdog.env` (default: `/var/log/router_watchdog_events.csv`).
