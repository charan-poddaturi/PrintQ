# Live demo on a laptop with real printers

Everything runs on ONE Windows laptop: the server, the agent and the printers. Phones join the same Wi-Fi.

## Once, at home (needs internet)
1. Install **SumatraPDF** (64-bit installer): https://www.sumatrapdfreader.org/ . It prints for the agent.
2. In PowerShell, in the project folder:
   ```powershell
   .venv\Scripts\Activate.ps1
   pip install -r backend\requirements.txt -r agent\requirements_agent.txt
   cd backend; alembic upgrade head; cd ..
   ```
3. Open PowerShell **as Administrator** once and allow phones to reach the laptop:
   ```powershell
   netsh advfirewall firewall add rule name="Varna 8000" dir=in action=allow protocol=TCP localport=8000
   ```

## Every time
1. Double-click `start_lan_demo.bat` and leave the window open.
2. Open `http://localhost:8000/dashboard`, log in (`staff@test-shop.local` / `staff123`), the **QR Code** tab, **Generate Pairing Code**.
3. PowerShell, in the project folder:
   ```powershell
   .venv\Scripts\Activate.ps1
   cd agent
   python agent.py --setup
   ```
   Server URL: Enter. Pairing code: paste. Everything else: Enter, but answer **n** to "start when Windows boots".
   It must print `SumatraPDF found`.
4. `python agent.py` and leave the window open.
5. Dashboard, **Settings, Printers**: tick the real printers, untick "Print to PDF", exactly one **Main**, tick **Colour** on the colour one.
6. Phone on the same Wi-Fi: open `http://<laptop address>:8000/s/test-shop` (the address is shown in the server window).

## Checks
- `python agent.py --list-printers` lists every printer and shows `SumatraPDF: <path>`.
- `python agent.py --test-print "Exact printer name"` prints one test page through the same code real orders use and says OK or FAILED. Add `--color` to test a colour printer. Run it before the owner is watching.
- `agent\agent.log` has the details when something fails.
