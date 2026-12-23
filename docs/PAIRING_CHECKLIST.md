# Shop PC Setup Checklist (Under 2 Minutes, Nothing to Type)

> **What you need:** the shop's Windows PC with the printer(s) installed and working in Windows (try printing a test page first), and the shop owner's PrintQ sign-in (or the platform admin's).

1. **[ ] On the shop PC,** open PrintQ in the browser and sign in. Go to **Settings → Connect your shop PC** and tap **Download PrintQ for this shop**. *(Platform admin: `/admin` → the shop's **💻 PC app** button does the same.)*
2. **[ ] Open the downloaded file** and choose **Extract all**.
3. **[ ] Open the new folder and double-click `PrintQ`.** If Windows says "Windows protected your PC", click **More info**, then **Run anyway**.
4. **[ ] A box says "PrintQ is connected."** Click OK. The dashboard turns green (**Shop PC connected / Printer Online**). PrintQ now starts by itself whenever Windows starts. Tape your printed **QR Sheet** at the counter!

The zip already has the shop's web address and a one-time pairing code inside (good for 24 hours, used once), so there is nothing to type and no `config.ini` to edit: PrintQ pairs itself the first time it opens and keeps its own key. If a box says **PrintQ needs a fresh download**, the code was already used or is more than a day old: tap **Download** again and use the newest zip only. Something wrong? Open `PrintQ-debug` instead: it shows a window with what is happening.

**Two or more printers?** Open the Shop Dashboard → **Settings → Printers**. Every printer on the PC is listed. Switch on the ones you want, tick what each can do (B&W / Colour / Double-sided / A4 / A3) and pick the **Main** one. Orders then go to the right printer by themselves. Virtual printers (Print to PDF, OneNote…) are switched off automatically. To send one order's file to a particular printer: open the order → **Print on**.

**No router port forwarding, no firewall rules, no `config.ini` editing required.** If the internet goes down later, click **Quick Print** (`http://127.0.0.1:8766`) to keep printing walk-in files offline.
