---
name: offline-launch
description: Write the root start.sh for a runnable local frontend when establishing or repairing offline delivery.
---

Default for an installed local Vite app. Pass `--app .` for a root project or its directory for a nested project. Absolute paths inside the workspace also work.

```bash
python3 /workspace/.claude/skills/offline-launch/scripts/launcher.py --app app
```

For a different toolchain, supply the full foreground server argv after `--exec`. The command runs in the selected application directory and must bind port 3000. Example for a static multipage site with actual HTML files:

```bash
python3 /workspace/.claude/skills/offline-launch/scripts/launcher.py --app . --exec python3 -m http.server 3000 --bind 0.0.0.0
```

The script prints the generated launcher path. It leaves an existing launcher in place unless you explicitly pass `--replace`. The Vite default uses the installed local CLI and a strict port. Keep the runtime dependencies available in the delivered workspace. Use a server with HTML history fallback for a browser-routed SPA. Run desktop-check in launcher mode to confirm a real paint from a free port. The writer checks paths and writes the launcher. The browser check verifies runtime behavior.
