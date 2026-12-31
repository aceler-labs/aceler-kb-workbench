# Contributing to Aceler KB Workbench

Contributions, bug reports, architecture discussions ([GitHub Discussions](https://github.com/aceler-labs/aceler-kb-workbench/discussions)), and Pull Requests are welcome!

## Pre-Submission Checklist
1. **100% Synthetic Data**: All tests, documentation examples, and `contrib/` utilities must use synthetic placeholder data only. Never include real customer data, pricing, internal hostnames, or credentials.
2. **Local Verification**: Run both checks locally before pushing:
   ```bash
   python3 scripts/check_before_pr.py
   pytest -q
   ```
