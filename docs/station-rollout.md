# Register and pair the fleet

Use the same `weightScaleinstall-flow` bundle on every device. Keep the existing EI-A-001 enrollment and its local capture data on that machine. Give each new device a unique ID and its own pairing file.

## Register a machine in LOS

Sign in as `super.admin`, open **Stations**, and select **Add machine**. Choose the branch code, enter the machine name, station ID and hardware serial number, and confirm the LOS address the machine can reach. Select **Register machine**, then download the CSV or JSON from the confirmation. Use **Pairing files** on the station row to view or download either format again. Each file contains an individual machine credential. Transfer the corresponding file privately and keep it out of the shared installation bundle.

For an older station whose pairing details are unavailable, enter the existing token from its original CSV or JSON and save it. If the token is lost, use **I don’t have the token** and **Issue replacement token**. This invalidates the former token. Import the newly issued file on the machine to reconnect it.

LOS encrypts retrievable tokens using the server's `LOS_PAIRING_SECRET` when configured, otherwise it uses the database password. Keep that secret stable across server moves and restores. If the encryption secret changes, re-save affected credentials from existing pairing files or issue replacements.

For CSV, copy [pair_station_csv.py](../scripts/pair_station_csv.py) and the downloaded file to the machine. From its Weight Scale app directory, run:

```bash
python3 /private/path/pair_station_csv.py /private/path/station-EI-A-002.csv
```

On Windows, run `py -3.10 C:\Private\pair_station_csv.py C:\Private\station-EI-A-002.csv` from the app directory. The helper passes the pairing settings to the installed `scripts/setup_los_station.py`. Start or restart the machine app after pairing. For installations that already accept a profile, you can download the JSON directly and follow the commands below.

## Batch registration on the LOS server

Create a CSV of new devices using the existing LOS branch codes. For example, if `BR-A` is the branch code:

```csv
station_id,branch_code,name
EI-A-002,BR-A,Counter 2
EI-A-003,BR-A,Counter 3
```

From the LOS project root, load the existing server environment and run the batch registration command.

```bash
set -a
source .env
set +a
(cd backend && ../.venv/bin/python -m los.register_stations \
  /path/to/stations.csv --url https://los.example.internal \
  --output "$HOME/los-station-pairing-batch")
```

Use the LOS address reachable by the devices. The command requires a new output directory and rejects unknown branches or existing station IDs. It creates a distinct station credential for each device and saves one private JSON file per ID. Transfer the corresponding JSON privately to each device. Keep these files outside the shared installation bundle. Use a new CSV and output directory for each additional batch.

## On each device

Copy the updated USB bundle to the local disk and install it following `README_FIRST.txt`. For an existing installation, stop the app and update its app files using the bundle. Preserve its local `data` directory, settings and saved pairing profile.

On Ubuntu, pair after installation:

```bash
bash app.sh pair-los --profile /private/path/station-EI-A-002.json
bash app.sh start
```

On Windows, run after the offline setup from the app folder:

```powershell
py -3.10 scripts/setup_los_station.py --profile 'C:\Private\station-EI-A-002.json'
.\scripts\start_windows_offline.ps1
```

The import tests the credential and branch against LOS before saving it locally. Remove the transferred copy from the device after pairing according to your credential handling procedure. The installed pairing remains in the user profile.

Open **Inspection** on the device and check the ID and local preflight. In LOS, sign in as the super administrator and use the branch filter in **Inspection** to confirm the same ID, a recent sample and the hardware states. Start with one additional station and complete a fictional jewellery, pledge and release sequence before repeating the process on other devices.

When a branch has several enabled stations, choose a station on the loan before requesting jewellery capture. Pledge uses the jewellery station because it holds the local session. Release uses the station from the original verified pledge. If a station needs replacement while it still holds required local evidence, retain its data and coordinate the handover before starting tare.

## Reassign a machine to another branch

In **Stations**, select **Reassign** on the machine row, choose the destination branch and confirm. The station keeps its ID and pairing token. Existing loan records stay with their original branches. LOS blocks the move while a capture or reset is pending, or while an existing loan needs pledge or release tare on the station. After the move, open **Pairing files** and import the updated profile on the machine to apply the new branch and time zone.
