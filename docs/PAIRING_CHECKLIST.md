# Shop PC Setup Checklist (Under 5 Minutes, Zero Technical Help)

> **What you need:** Your Windows shop PC plugged into the printer, plus the **Server URL** and short **Pairing Code** (looks like `PQ-1-A1B2C3`) from PrintQ Admin.

1. **[ ] Download & unzip** `PrintQ-Agent` onto the shop PC (e.g. `Desktop\PrintQ`). *(Total time: ~1 min)*
2. **[ ] Double-click** `setup.bat` (or run `PrintQAgent.exe --setup`). *(~30 sec)*
3. **[ ] Paste the Server URL** when asked (example: `https://printq.in`) and press **Enter**. *(~15 sec)*
4. **[ ] Type your Pairing Code** (example: `PQ-1-A1B2C3`) and press **Enter** — no long API keys or `config.ini` files needed! *(~15 sec)*
5. **[ ] Pick your printer number** from the numbered list shown on screen (press **Enter** to reuse the same printer for B&W / Color / A3 if you only have one printer). *(~30 sec)*
6. **[ ] Press Enter** on the remaining prompts to keep safe defaults (auto-start with Windows = **Yes**, Auto-WhatsApp = **No**). *(~30 sec)*
7. **[ ] Start PrintQ Agent** (`PrintQAgent.exe`) and check your Shop Dashboard: the top indicator turns green (**Printer Online**). Tape your printed **QR Sheet** at the counter! *(~1 min)*

**No router port forwarding, no firewall rules, no `config.ini` editing required.** If the internet goes down later, click **Quick Print** (`http://127.0.0.1:8766`) to keep printing walk-in files offline.
