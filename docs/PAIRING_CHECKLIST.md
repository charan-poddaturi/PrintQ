# Shop PC Setup Checklist (Under 5 Minutes, Zero Technical Help)

> **What you need:** Your Windows shop PC with the printer(s) installed and working in Windows (try printing a test page first), **SumatraPDF** installed (https://www.sumatrapdfreader.org/), plus the **Server URL** and one-time **Pairing Code** (looks like `PQ-1-A1B2-C3D4`). The owner finds both in the Shop Dashboard: **Settings → Connect your shop PC → Get my code**.

1. **[ ] Download & unzip** the shop PC app onto the shop PC (the link is in **Settings → Connect your shop PC**; e.g. unzip to `Desktop\PrintQ`). *(Total time: ~1 min)*
2. **[ ] Double-click** `setup.bat`. *(~30 sec)*
3. **[ ] Paste the Server URL** when asked (example: `https://printq.in`) and press **Enter**. *(~15 sec)*
4. **[ ] Type your Pairing Code** (example: `PQ-1-A1B2C3`) and press **Enter** — no long API keys or `config.ini` files needed! *(~15 sec)*
5. **[ ] Nothing to pick.** The setup shows the printers it found on the PC — that's it. You choose which ones to use later in the Shop Dashboard (**Settings → Printers**). One printer? It just works. *(~10 sec)*
6. **[ ] Press Enter** on the remaining prompts to keep safe defaults (auto-start with Windows = **Yes**, Auto-WhatsApp = **No**). *(~30 sec)*
7. **[ ] Double-click** `start.bat` to start the agent (it also starts by itself when Windows starts) and check your Shop Dashboard: the top indicator turns green (**Printer Online**). Tape your printed **QR Sheet** at the counter! *(~1 min)*

**Two or more printers?** Open the Shop Dashboard → **Settings → Printers**. Every printer on the PC is listed. Switch on the ones you want, tick what each can do (B&W / Colour / Double-sided / A4 / A3) and pick the **Main** one. Orders then go to the right printer by themselves. Virtual printers (Print to PDF, OneNote…) are switched off automatically. To send one order's file to a particular printer: open the order → **Print on**.

**No router port forwarding, no firewall rules, no `config.ini` editing required.** If the internet goes down later, click **Quick Print** (`http://127.0.0.1:8766`) to keep printing walk-in files offline.
