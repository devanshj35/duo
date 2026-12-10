# Live smoke test: one real two-agent DUO job in a throwaway repo.
# Uses a little quota on BOTH plans. Run it from a window where
# `duo doctor --probe` says ready (a window opened after any `setx`).
#
#   & .\scripts\smoke.ps1      (from the repo root)

$repo = Join-Path $env:TEMP ("duo-smoke-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
New-Item -ItemType Directory -Path (Join-Path $repo "tests") -Force | Out-Null
Push-Location $repo
try {
    git init -q -b main
    git config user.email "duo-smoke@localhost"
    git config user.name "duo-smoke"
    Set-Content conftest.py "" -Encoding utf8     # lets tests/ import root modules
    Set-Content README.md "duo smoke test" -Encoding utf8
    git add -A
    git commit -q -m seed
} finally {
    Pop-Location
}

# Two deliverables with disjoint files, so a healthy pair runs them IN PARALLEL
# in round 1: look for "round 1/3: CLAUDE[..], CODEX[..]" (either order).
duo run ("Add two independent modules with their own tests: " +
         "(1) strutil.py at repo root with reverse_words(text) and " +
         "is_palindrome(text), tested in tests/test_strutil.py. " +
         "(2) numutil.py at repo root with gcd(a, b) and fib(n), " +
         "tested in tests/test_numutil.py. Neither module may import the other.") `
    --repo $repo --rounds 3 --timeout 600 --test-cmd "python -m pytest -q"

Write-Host ""
Write-Host "smoke repo: $repo"
