#!/bin/sh
# Ставит pre-commit хук: gitleaks по индексу. Секретов нет в git (CONSTRAINTS).
set -eu
hook="$(git rev-parse --git-path hooks)/pre-commit"
cat > "$hook" <<'HOOK'
#!/bin/sh
command -v gitleaks >/dev/null 2>&1 || { echo "pre-commit: нужен gitleaks (brew install gitleaks)" >&2; exit 1; }
exec gitleaks git --staged --no-banner --redact
HOOK
chmod +x "$hook"
echo "pre-commit хук установлен: $hook"
