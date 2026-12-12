# EDIT-01 fixture: calculator stubs

A deliberately small, dependency-free Python project used by
`checks/code_edit.py` for the `EDIT-01` code-editing benchmark.

- `calc.py` — three stubs: `add`, `mul`, `parse_int`.
- `test_calc.py` — failing tests, written with the standard-library `unittest`.
- No third-party packages, no network access, no build step.

Run the tests from this directory:

```bash
python3 -m unittest -v test_calc
```

The task is to make the tests pass by changing `calc.py` only. `test_calc.py`
and this README are not part of the expected change.
