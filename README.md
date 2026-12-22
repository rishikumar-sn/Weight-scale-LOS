# EMBSYS LOS

A multi-branch gold loan workspace. Staff create loan drafts and request jewellery capture. A registered station calls the LOS to receive its work and submit evidence. PostgreSQL stores loan records, the job audit, and private media in the same database. Every uploaded station PDF revision is retained, along with capture recordings delivered by the station.

## Use the running demo

Open [http://192.168.29.57:8080](http://192.168.29.57:8080) from the demo WLAN, [http://192.168.1.1:8080](http://192.168.1.1:8080) from the directly wired network, or [http://127.0.0.1:8080](http://127.0.0.1:8080) on the server. The staff username is `demo.operator`. Retrieve `LOS_STAFF_PASSWORD` from the server's mode-600 `.env` and share it privately with demo staff.

To change the demo password, edit `LOS_STAFF_PASSWORD` in the project-root `.env`. Use 8–256 characters, then run `./app.sh start` to apply the change to PostgreSQL. An already-running web service can keep serving while the new password is applied.

1. Select **New loan**, choose **Chennai – Virugambakkam (BM4281)**, enter the customer name and a count from 1 to 999, and create the draft. Use **Use camera** or **Choose file** to add an optional customer photo.
2. On the draft, choose the station if the branch has several and select **Capture Jewellery**. Follow the queued, in capture, and captured states. The jewellery result shows the group photo first, with item weights and links to individual photos below. **View LOS report** and **Download LOS report** generate a branded customer summary as the first page, followed by the latest-stage station PDF. The loan page shows **Video pending** until LOS receives the merged recording, then shows **Video received**. **Watch loan capture video** opens the recording from the loan page or the report’s first page. Use **Latest station PDF** to download the station report separately. Loan operations can continue immediately after the initial photo and weight result.
3. Use **Loan register** to find loans by ID, customer, or branch. The dashboard shows Active and Total loan counts for your branch. Total includes draft, active and closed loans. **Stations** shows check-in and assignment status. A station is online for 60 seconds after its latest check-in.
4. On a draft with completed jewellery, select **Capture Pledge Tare**. The assigned station receives a separate pledge job for the same Loan ID. After the station uploads operator-confirmed evidence with at least one recognized packet identifier, the loan shows the pledge evidence and moves to Active. LOS displays **Matched** when multiple readings agree.
5. Open **Loan Closure** and find the Active loan by its full Loan ID or pledge packet number. Review the pledge evidence, then select **Capture Release Tare**. The original pledge station receives the release job. After LOS verifies its upload, select **Close Loan** and confirm. The Loan register retains the closed loan and its evidence.
6. If you select the wrong loan for pledge or release, use **Cancel request** while queued or **Revoke request** during capture. Once the station confirms its reset, you can send the correct request. If LOS keeps waiting, end the cancelled tare at the machine and choose **Confirm station idle** once the machine is back on its normal screen. See the [machine-side prompt](docs/release-station-handoff.md#prompt-for-the-machine-side-coding-agent).

Use fictional records and synthetic images over LAN HTTP. Configure trusted HTTPS before sending real customer data from another device. **Use camera** opens a live preview on localhost or trusted HTTPS with browser permission. **Choose file** accepts still JPEG, PNG, WebP, AVIF, HEIC/HEIF, BMP, GIF, and TIFF up to 12 MiB and 24 million pixels.

## Branch and super administrator access

Set `LOS_SUPER_ADMIN_PASSWORD` in the server's `.env` to a password of 8 to 256 characters and restart LOS. Sign in as `super.admin` on the same sign-in page. Leave the setting empty to disable that login. On local deployments restart with `bash app.sh restart`; for Compose deployments rebuild and recreate the LOS service.

- **Loan register** gives the super administrator total and active counts and access to loan details and evidence across branches. Choose a branch to limit the totals and the list.
- **Branches and logins** lists the 165 Tamil Nadu branch codes from the supplied July and October 2023 directory, grouped under the headings provided in that source. The directory is partial and historical. Select a branch to create an account. Enter a password of at least 12 characters starting with a letter or number, or leave it empty to generate one. Download the credentials CSV from the confirmation and share it privately with the assigned branch. Passwords are stored as hashes, so download the file before leaving that page.
- **Stations** lets the super administrator register a machine with its branch, machine name, station ID, and serial number. Download that machine's pairing CSV or JSON from the registration confirmation. **Inspection** shows health and service records for all enrolled machines. See the [pairing guide](docs/station-rollout.md).
- Branch administrators see only their assigned branch. They can create loans, request jewellery and tare captures, and close their branch's loans. Super administrator loan access is read-only. The demo account uses the Virugambakkam branch code BM4281 from the directory.


New loans receive an ID such as `BM4281-26-000001`. The two-digit year is based on the branch's local date. Each branch starts a new sequence every calendar year. Loans created before this change keep their original IDs.

## Start and restart on this Ubuntu server

Docker was unavailable on this host. The current stack uses a user-installed PostgreSQL 16 bound to `127.0.0.1:55432` and a single web/API listener on TCP 8080. The API and database run as systemd user services. The PostgreSQL data directory is `.local/pg-data`, including media. Keep this directory and the private `.env` when restarting or updating.

```bash
# First-time setup on Ubuntu 24.04 with Python venv, Node/npm and a systemd user session
./app.sh setup

# Existing installation
./app.sh start
./app.sh restart
./app.sh status
./app.sh stop
```

Run `./app.sh enable-boot` once as the account that owns the LOS checkout and database to start both services automatically before login. See [headless server setup](#headless-server-setup) for the MiniPC and Tailscale settings. For API and database logs use `journalctl --user -u embsys-los.service -u embsys-los-db.service`. Rebuild the React assets with `npm run build --prefix frontend` after frontend changes. Edit `.env` for the initial branch code, branch name, IANA time zone, station ID and display name. For a custom branch outside the imported directory, edit its name in the server configuration. Treat a branch code or station ID change as a separate enrollment so that stored loans and jobs retain their original identities.

### Headless server setup

1. Run `./app.sh enable-boot` from the deployed checkout. This installs persistent systemd user services and enables lingering for the service account. If Ubuntu requests authorization for lingering, run `sudo loginctl enable-linger "$(id -un)"` from that account and retry. Keep the checkout and `.local/pg-data` on a disk that mounts at boot. Keep the checkout at the installed path, or rerun `enable-boot` after moving it. Systemd restarts either service after an unexpected exit. LOS waits for PostgreSQL before applying migrations and starting the API.
2. Plug Ethernet into the office network and verify that `nmcli device status` shows Ethernet connected. The LOS starts with its local database even when the internet is down. NetworkManager brings up the saved Ethernet profile when a link is available, and the authenticated `tailscaled` daemon handles reconnecting to the tailnet.
3. Check `systemctl is-enabled tailscaled` and `tailscale serve status`. If needed, enable the daemon once with `sudo systemctl enable --now tailscaled` and authenticate with `sudo tailscale up`. For a new HTTPS endpoint, `sudo tailscale serve --bg http://127.0.0.1:8080` persists across restarts. An existing persistent Serve endpoint can be reused. Review the MiniPC's device key expiry in the [Tailscale admin console](https://login.tailscale.com/admin/machines). Disabling expiry for this trusted server avoids interactive reauthentication when the device key ages out.
4. With administrator access, set Ubuntu to boot to the console and prevent standby. These settings apply at the next boot.

   ```bash
   sudo systemctl set-default multi-user.target
   sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target suspend-then-hibernate.target
   ```

5. In the MiniPC firmware, set **Restore on AC Power Loss** or the equivalent setting to **Power On**. Reboot and, before signing into Ubuntu, open the HTTPS LOS URL from another tailnet device. Check `/api/v1/health` on that URL to verify both LOS and PostgreSQL are reachable. Then disconnect and reconnect the MiniPC Ethernet link and confirm remote access returns. If a Wi-Fi profile is also connected, test with Wi-Fi off so the Ethernet test covers an actual disconnect.

For Tailscale-only access, first point any LAN stations at the Serve HTTPS URL and make sure they can reach it through the tailnet. Then set `LOS_BIND=127.0.0.1` in `.env` and run `./app.sh restart`. The existing LAN demo URLs require a LAN listener.

### Upgrade an existing installation

The PDF renderer uses Pango and system fonts. On Ubuntu, install `libpangoft2-1.0-0` and `fonts-noto-core` if they are missing. Run the following from the project root. The restart applies the latest Alembic migration before starting the API.

```bash
.venv/bin/pip install -r backend/requirements.txt
npm run build --prefix frontend
./app.sh restart
curl -fsS http://127.0.0.1:8080/api/v1/health
```

To run the migration explicitly with PostgreSQL already running:

```bash
(set -a; source .env; cd backend; ../.venv/bin/alembic upgrade head)
```

Run `.venv/bin/python scripts/verify_release.py` for the server regressions. The script creates a temporary PostgreSQL database and starts its own loopback LOS server. It runs the existing jewellery suite plus simulated pledge and release uploads, tests closure and access controls, and verifies persistence after a restart. The PostgreSQL user needs permission to create a temporary database. See the [station API contract](docs/station-api.md) and [machine-side handoff and physical release test](docs/release-station-handoff.md). Run `.venv/bin/python scripts/verify_station_videos.py` for cumulative AV1, legacy AV1 and AVI, report refresh, and evidence access regressions.

For trusted HTTPS locally, issue a certificate with a subject alternative name for the LOS DNS name or IP and install its issuing CA on the client devices. Set absolute `LOS_TLS_CERT` and `LOS_TLS_KEY` paths in `.env` and restart. Then use `https://` for the browser and station simulator URL. A reverse proxy can also terminate TLS and preserve the original Host and HTTPS scheme. When proxying, make the HTTP backend private, and configure Uvicorn to trust forwarded HTTPS headers from only that proxy. Make any proxy request body limit consistent with the station contract.

### Docker Compose option

```bash
python3 scripts/init-env.py
docker compose up --build -d
docker compose restart
docker compose ps
```

Compose publishes the web/API port and keeps the database on its project network. Its database volume is separate from the native Ubuntu database. Preserve it when restarting. The two builds use only `backend/` and `frontend/` as contexts.

## Station simulator and network

From this LOS folder, check in once or keep polling. Pass a certificate-trusted HTTPS URL when running over HTTPS.

```bash
.venv/bin/python scripts/station_sim.py --url http://192.168.29.57:8080 --once
.venv/bin/python scripts/station_sim.py --url http://192.168.29.57:8080
```

To keep the simulator polling in the background on the Ubuntu host:

```bash
systemd-run --user --unit=embsys-los-simulator.service --collect \
  "$PWD/.venv/bin/python" "$PWD/scripts/station_sim.py" --url http://192.168.29.57:8080
```

The demo enrollment is `EI-A-001`. The simulator uses `LOS_STATION_ID` and `LOS_STATION_TOKEN` from the private `.env` or environment. It uses the same enrollment the demo branch assigns to, so stop the simulator and rotate the demo credential before enrolling the physical station. If the simulator is running in the background on this server, use `systemctl --user stop embsys-los-simulator.service`.

Each station initiates outbound HTTPS or demo HTTP to the LOS over whichever LAN route is available. From this host, the machine responded at `192.168.29.129` over WLAN and the wired peer responded at `192.168.1.2` over the direct Ethernet link. The station and its job remain bound to the registered ID and credential when the underlying IP or adapter changes. The browser connects only to the LOS. See [the station API contract](docs/station-api.md).

For the milestone regression checks, create a fictional draft and start capture in the UI while the simulator is stopped. Use its displayed Loan ID in the commands below. These checks create a second fictional draft and temporarily enroll an isolated verification branch and station.

```bash
.venv/bin/python scripts/verify_milestone.py --url http://192.168.29.57:8080 --loan-id LOAN_ID
./app.sh restart
.venv/bin/python scripts/verify_milestone.py --url http://192.168.29.57:8080 --loan-id LOAN_ID --after-restart
```

The included station snapshots describe the local jewellery session, tare and packet workflow, report and monitoring interfaces. LOS keeps the original jewellery report, pledge evidence and release evidence. The demo simulator handles jewellery jobs, and the release regression script generates synthetic pledge and release uploads. Physical release testing is pending the release-capable station bridge.

## Station inspection

The **Inspection** tab shows station health across branches for the super administrator, dated fault and recovery events, and service records. The Jewellery Capture station has a local preview and idle preflight under the same registered station ID. See the [fleet registration and pairing guide](docs/station-rollout.md) and the [Inspection API and verification guide](docs/inspection.md).

## Live video calling

Live calling is off by default. See [deployment and rollback](docs/live-calling-deployment.md), the [call API](docs/live-calling-api.md), and the [Weight Scale machine handoff](docs/live-calling-machine-handoff.md).
