# Router Watchdog systemd setup

1. Copy this repository to a stable location, e.g. `/opt/routerrecuscitator`.
2. Copy `systemd/router-watchdog.env.example` to `/etc/router-watchdog.env`.
3. Edit `/etc/router-watchdog.env` with your credentials and optional webhook URL.
4. Install the service file:

```bash
sudo ln -sf /opt/routerrecuscitator/systemd/router-watchdog.service /etc/systemd/system/router-watchdog.service
sudo systemctl daemon-reload
sudo systemctl enable --now router-watchdog.service
```

## Useful commands

```bash
sudo systemctl status router-watchdog.service
sudo journalctl -u router-watchdog.service -f
sudo systemctl restart router-watchdog.service
```

## CSV log

The script writes outage/reboot events to `LOG_CSV_PATH` from `/etc/router-watchdog.env` (default: `/var/log/router_watchdog_events.csv`).
