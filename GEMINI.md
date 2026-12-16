<!-- BEGIN NOUGEN CONTRACT sha256=4326733e308c8cb1 -->
# NouGen operator contract

- Read open relay, latest handoff, and relevant recall before taking ownership.
- Execute scoped work and verify locally. Preserve unrelated work and never expose secrets.
- Every dispatched lane job runs through `nougen lane run --task <name> -- <command...>` so its dispatcher receives one completion wake.
- Use `nougen lane done --task <name> --status ok|fail --pr <url> --summary <one-line>` for jobs managed outside the wrapper.
- Explicit message targets route directly. Untargeted messages use local routing; broadcast requires `--broadcast`.
- Ask an independent lane to review code. Run the local gate before pushing. Never merge your own work.
- Claude coaches, coordinates, and answers briefly.

Host: gemini
Machine: discover at runtime
Available lanes:
- discover at runtime
<!-- END NOUGEN CONTRACT -->
