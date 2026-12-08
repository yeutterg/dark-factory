# Leak gate

This repository is public. `scripts/leak_gate.py` stops private material from reaching it. It checks
what you are about to commit or push for:

- terms on a **private denylist** (company, product, repository, person, host names and so on);
- secret-shaped strings, e-mail addresses, home-directory paths, tailnet host names and IPs;
- forbidden files (`.env`, token files, local profiles, databases, run state).

The denylist is **not in this repository** and must never be committed. By default it is read from
`~/.config/dark-factory/leak-denylist.txt` (one case-insensitive regex per line, `# comment`,
`!regex` for text that is allowed). Set `LEAK_DENYLIST_FILE` to use another path, or `LEAK_DENYLIST`
to pass the text itself (for a CI secret). With no denylist the gate fails closed.

The gate prints the place and the rule name, never the matched text.

```sh
scripts/install-leak-gate [REPO_DIR ...]   # hooks; copies the gate to ~/.config/dark-factory/leak_gate.py
python3 scripts/leak_gate.py staged        # what is staged now
python3 scripts/leak_gate.py tree          # every tracked file
python3 scripts/leak_gate.py history       # every commit on every ref
python3 scripts/leak_gate.py --builtin-only tree   # generic rules only, no denylist
```

Exit status: 0 clean, 1 findings, 2 setup problem. Deliberate fake secrets in tests are listed in
`.leak-gate-allow` (`<rule> <path-regex>`); that file can silence built-in rules only, never denylist
terms. Binary files (images, PDFs) get a warning: open them and check them by eye.

The hooks always run the installed copy (`~/.config/dark-factory/leak_gate.py`, or `LEAK_GATE_BIN`), never a script from
the branch you have checked out. Rerun the installer after the gate changes.
