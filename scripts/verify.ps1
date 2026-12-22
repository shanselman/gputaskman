$ErrorActionPreference = 'Stop'

uv --directory (Split-Path -Parent $PSScriptRoot) run --locked python -m unittest -v `
    tests.test_wslhost.HostRowTests.test_wsl_replay_reports_new_match_without_promoting_guesses `
    tests.test_wslhost.HostRowTests.test_incomplete_vm_memory_cannot_supply_context_guesses_or_partial_totals
exit $LASTEXITCODE
