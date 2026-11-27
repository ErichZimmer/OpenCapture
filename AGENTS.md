# OpenCapture Python style

Use the logical spacing and readable argument layout in the OpenPIV calibration
branch as the reference for OpenCapture Python. See the [calibration module](https://github.com/ErichZimmer/openpiv-python/tree/%23220-calibration/openpiv/calibration).

- Group related statements. Use one blank line between phases such as input validation, preparing data, changing state, and returning a result.
- Use four spaces. Give long signatures, calls, and records one argument or field per line. Keep short statements on one line when they read clearly.
- Prefer single quotes for ordinary strings. Use triple double quotes for docstrings and whichever quotes make a message easier to read. Prepare long error messages and those with several interpolated fields before raising the exception.
- Name the parts of compound conditions and nested expressions when that makes the rule easier to read. Write loops and guard clauses directly when they make the sequence clearer.
- Run `ruff format --check opencapture setup.py` and `ruff check opencapture setup.py`. Read changed functions to check the spacing between steps and the clarity of the control flow.
