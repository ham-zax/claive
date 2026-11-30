#!/usr/bin/env bash
# Install the worker tools, Python package, and skills, backing up changed destinations.
# Claude Code uses the shared claive-orchestration skill; Codex has a separate routing adapter.
# TTC experiments are deferred and are not installed by this script.
set -euo pipefail

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
bin_dir=${CLAIVE_BIN_DIR:-$HOME/.local/bin}
codex_skills=${CODEX_HOME:-$HOME/.codex}/skills
claude_skills=${CLAUDE_HOME:-$HOME/.claude}/skills
skill_dir=$codex_skills/claive-routing-codex
backup_base=${XDG_STATE_HOME:-$HOME/.local/state}/claive-install/backups
package_source=$source_dir/bin/claivelib
package_target=$bin_dir/claivelib
pi_skills=${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/skills
dry_run=false
with_pi=false
runtime_only=false
with_tui=false
for arg in "$@"; do
  case $arg in
    --dry-run) dry_run=true ;;
    --pi) with_pi=true ;;
    --runtime-only) runtime_only=true ;;
    --with-tui) with_tui=true ;;
    *) echo 'Usage: install.sh [--dry-run] [--pi] [--runtime-only] [--with-tui]' >&2; exit 2 ;;
  esac
done
for path in "$bin_dir" "$backup_base"; do
  [[ $path == /* ]] || { echo "Installation paths must be absolute: $path" >&2; exit 2; }
done
if ! "$runtime_only"; then
  for path in "$codex_skills" "$claude_skills" "$pi_skills"; do
    [[ $path == /* ]] || { echo "Installation paths must be absolute: $path" >&2; exit 2; }
  done
fi

sources=("$source_dir/bin/claive" "$source_dir/bin/claive-worker"
         "$source_dir/bin/claive-codex" "$source_dir/bin/claive-orch"
         "$source_dir/bin/claive-memcap" "$source_dir/bin/claive-mcp")
targets=("$bin_dir/claive" "$bin_dir/claive-worker"
         "$bin_dir/claive-codex" "$bin_dir/claive-orch"
         "$bin_dir/claive-memcap" "$bin_dir/claive-mcp")
modes=(755 755 755 755 755 755)
# guards[i] parallels sources/targets: empty for launchers, or the skills root
# owning a skill file. Skillshare symlinks the whole skill directory, so a
# target like <skills_root>/<skill>/references/foo.md must also check the skill
# directory two levels up; see symlinked_target below.
guards=()
for _ in "${targets[@]}"; do
  guards+=("")
done
tui_pending=false
tui_stage=''
tui_target_dir=$source_dir/tui/target
if "$with_tui" || { ! "$runtime_only" && [[ $(uname -s) == Linux ]]; }; then
  tui_source=${CLAIVE_TUI_SOURCE:-$tui_target_dir/release/claive-tui}
  if [[ -n ${CLAIVE_TUI_SOURCE:-} ]]; then
    if [[ ! -f $tui_source || ! -x $tui_source ]]; then
      echo "CLAIVE_TUI_SOURCE is not an executable file: $tui_source" >&2
      exit 1
    fi
  elif [[ ! -f $tui_source || ! -x $tui_source ]]; then
    tui_tag=''
    case "$(uname -s):$(uname -m)" in
      Linux:aarch64|Linux:x86_64)
        if command -v curl >/dev/null && command -v sha256sum >/dev/null &&
           [[ -z $(git -C "$source_dir" status --porcelain -- tui 2>/dev/null) ]]; then
          tui_tag=$(git -C "$source_dir" describe --tags --exact-match --match 'v[0-9]*' HEAD 2>/dev/null || true)
          [[ $tui_tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || tui_tag=''
        fi
        ;;
    esac
    cargo=$(command -v cargo || true)
    if [[ -z $cargo && -x $HOME/.cargo/bin/cargo ]]; then
      cargo=$HOME/.cargo/bin/cargo
    fi
    if [[ -n $tui_tag || -n $cargo ]]; then
      tui_pending=true
    elif "$with_tui"; then
      echo 'Install Rust with Cargo, or set CLAIVE_TUI_SOURCE to a native claive-tui binary.' >&2
      exit 1
    else
      echo 'Dashboard skipped: install Rust with Cargo or supply a native CLAIVE_TUI_SOURCE.' >&2
      tui_source=''
    fi
  fi
  if [[ -n $tui_source ]]; then
    tui_index=${#sources[@]}
    sources+=("$tui_source")
    targets+=("$bin_dir/claive-tui")
    modes+=(755)
    guards+=("")
  fi
fi
# --runtime-only syncs the package, launchers, and provenance, and skips every
# skill check and write: Skillshare owns skill destinations, so a divergent or
# broken managed skill link must not block a runtime repair.
if ! "$runtime_only"; then
  sources+=("$source_dir/skills/claive-routing-codex/SKILL.md")
  targets+=("$skill_dir/SKILL.md")
  modes+=(644)
  guards+=("$codex_skills")
fi
# Host-neutral skills go to Codex and Claude Code, and with --pi to a Pi parent agent.
# Pi workers read the same directory; claive's recursion guard stops them launching workers.
# Skipped entirely with --runtime-only (see above).
skill_roots=("$codex_skills" "$claude_skills")
! "$with_pi" || skill_roots+=("$pi_skills")
if ! "$runtime_only"; then
shared_skills=(claive-orchestration)
for skill in "${shared_skills[@]}"; do
  for skills_root in "${skill_roots[@]}"; do
    sources+=("$source_dir/skills/$skill/SKILL.md")
    targets+=("$skills_root/$skill/SKILL.md")
    modes+=(644)
    guards+=("$skills_root")
    # Reference docs ship alongside SKILL.md into <skill>/references/.
    skill_references=$source_dir/skills/$skill/references
    if [[ -d $skill_references ]]; then
      for reference_file in "$skill_references"/*; do
        [[ -f $reference_file ]] || continue
        sources+=("$reference_file")
        targets+=("$skills_root/$skill/references/$(basename -- "$reference_file")")
        modes+=(644)
        guards+=("$skills_root")
      done
    fi
  done
done
fi

# Migrate only links to this checkout's own six launchers. Preserve unrelated
# links and all Skillshare-owned skill links; never install through a symlink.
project_launcher_link() {
  [[ $1 -lt 6 && -L $3 ]] &&
    [[ "$(readlink -f -- "$3")" == "$(readlink -f -- "$2")" ]]
}

# True when path itself or any directory from its parent up to (excluding)
# guard is a symlink, i.e. installing path would write through a link. An empty
# guard keeps the legacy launcher check: only path and its parent directory.
symlinked_target() {
  local path=$1 guard=$2 dir
  if [[ -L $path ]]; then
    return 0
  fi
  dir=$(dirname -- "$path")
  if [[ -z $guard ]]; then
    if [[ -L $dir ]]; then
      return 0
    fi
    return 1
  fi
  while [[ $dir != "$guard" && $dir != / ]]; do
    if [[ -L $dir ]]; then
      return 0
    fi
    dir=$(dirname -- "$dir")
  done
  return 1
}

[[ -d $package_source ]] || { echo "Missing source package: $package_source" >&2; exit 1; }
if [[ -L $package_target || ( -e $package_target && ! -d $package_target ) ]]; then
  echo "Refusing to replace a symlink or non-directory: $package_target" >&2
  exit 1
fi
for index in "${!sources[@]}"; do
  if ! "$tui_pending" || [[ $index != "$tui_index" ]]; then
    [[ -f ${sources[index]} ]] || { echo "Missing source: ${sources[index]}" >&2; exit 1; }
  fi
  source_file=${sources[index]}
  target=${targets[index]}
  if project_launcher_link "$index" "$source_file" "$target"; then
    continue
  fi
  if symlinked_target "$target" "${guards[index]}"; then
    # Skillshare links the SKILL DIRECTORY, not SKILL.md or references/. Never
    # write through it. The repo and managed source must match before the rest
    # of the installer runs.
    if [[ ! -f $target ]] || ! cmp -s -- "$source_file" "$target"; then
      echo "Managed skill link differs or is broken: $target (update Skillshare source and sync)" >&2
      exit 1
    fi
  elif [[ -e $target && ! -f $target ]]; then
    echo "Refusing to replace a non-file: $target" >&2
    exit 1
  fi
done

if "$tui_pending"; then
  if "$dry_run"; then
    if [[ -n $tui_tag ]]; then
      echo "Would fetch the verified claive-tui $tui_tag release for $(uname -m)."
    else
      echo "Would build claive-tui for $(uname -m): $tui_source"
    fi
  else
    if [[ -n $tui_tag ]]; then
      tui_stage=$(mktemp -d)
      trap 'rm -rf -- "$tui_stage"' EXIT
      asset=claive-tui-linux-$(uname -m)
      url=https://github.com/ham-zax/claive/releases/download/$tui_tag/$asset
      if curl --proto '=https' --proto-redir '=https' -fsSL --connect-timeout 10 --max-time 90 -o "$tui_stage/$asset.sha256" "$url.sha256" &&
         curl --proto '=https' --proto-redir '=https' -fsSL --connect-timeout 10 --max-time 90 -o "$tui_stage/$asset" "$url"; then
        if ! (cd "$tui_stage" &&
              read -r expected filename < "$asset.sha256" &&
              [[ $expected =~ ^[[:xdigit:]]{64}$ && $filename == "$asset" ]] &&
              printf '%s  %s\n' "$expected" "$asset" | sha256sum --check --status); then
          echo "Checksum verification failed for $asset ($tui_tag)." >&2
          exit 1
        fi
        chmod 755 -- "$tui_stage/$asset"
        tui_source=$tui_stage/$asset
        sources[tui_index]=$tui_source
      fi
    fi
    if [[ ! -x $tui_source ]]; then
      if [[ -n $cargo ]]; then
        (cd "$source_dir" && "$cargo" build --locked --release --manifest-path tui/Cargo.toml --target-dir "$tui_target_dir")
      elif "$with_tui"; then
        echo "Dashboard release $tui_tag unavailable. Install Rust with Cargo or supply CLAIVE_TUI_SOURCE." >&2
        exit 1
      else
        echo "Dashboard skipped: release $tui_tag unavailable and Cargo was not found." >&2
        tui_source=''
        unset 'sources[tui_index]' 'targets[tui_index]' 'modes[tui_index]' 'guards[tui_index]'
      fi
    fi
  fi
fi
if [[ -n ${tui_source:-} ]] && ! "$dry_run" && ! "$tui_source" --version >/dev/null; then
  echo "Cannot run dashboard binary on this host: $tui_source" >&2
  exit 1
fi

backup_dir=''
ensure_backup_dir() {
  if [[ -z $backup_dir ]]; then
    mkdir -p -- "$backup_base"
    backup_dir=$(mktemp -d "$backup_base/$(date +%Y%m%d-%H%M%S).XXXXXX")
  fi
}

# Install the package before the launcher that imports it.
# provenance.json is installer-generated (see below), so it is excluded here.
if [[ -d $package_target ]] &&
   diff -qr --exclude='__pycache__' --exclude='provenance.json' \
     "$package_source" "$package_target" >/dev/null 2>&1; then
  echo "Already current: $package_target"
else
  if "$dry_run"; then
    echo "Would install package: $package_source -> $package_target"
  else
    if [[ -d $package_target ]]; then
      ensure_backup_dir
      cp -a -- "$package_target" "$backup_dir/claivelib"
    fi
    mkdir -p -- "$bin_dir"
    package_stage=$(mktemp -d "$bin_dir/.claivelib.install.XXXXXX")
    cp -a -- "$package_source/." "$package_stage/"
    find "$package_stage" -type d -name __pycache__ -prune -exec rm -rf -- {} +
    find "$package_stage" -type d -exec chmod 755 -- {} +
    find "$package_stage" -type f -exec chmod 644 -- {} +
    rm -rf -- "$package_target"
    mv -- "$package_stage" "$package_target"
    echo "Installed package: $package_target"
  fi
fi

# Record source revision/path/content fingerprints beside the installed package.
# bin/claivelib/runtime.py reads this for read-only source-to-installed
# drift/smoke checks (callable by `claive doctor`); never edit it by hand.
provenance_target=$package_target/provenance.json
provenance_current() {
  CLAIVE_SOURCE_DIR=$source_dir CLAIVE_PROVENANCE_FILE=$provenance_target python3 - <<'PY'
import json
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(os.environ["CLAIVE_SOURCE_DIR"]) / "bin"))
from claivelib import runtime
fresh = runtime.build_provenance(Path(os.environ["CLAIVE_SOURCE_DIR"]))
try:
    current = json.loads(Path(os.environ["CLAIVE_PROVENANCE_FILE"]).read_text(encoding="utf-8"))
except (OSError, ValueError, AttributeError):
    # Missing, unparsable, or hand-edited to non-dict JSON: stale, rewrite below.
    sys.exit(1)
keys = ("source_dir", "source_revision", "files", "launchers")
sys.exit(0 if all(current.get(key) == fresh[key] for key in keys) else 1)
PY
}
if "$dry_run"; then
  echo "Would write provenance: $provenance_target"
elif provenance_current; then
  echo "Already current: $provenance_target"
else
  if [[ -f $provenance_target ]]; then
    ensure_backup_dir
    cp -p -- "$provenance_target" "$backup_dir/provenance.json"
  fi
  CLAIVE_SOURCE_DIR=$source_dir CLAIVE_PROVENANCE_FILE=$provenance_target python3 - <<'PY'
import json
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(os.environ["CLAIVE_SOURCE_DIR"]) / "bin"))
from claivelib import runtime
provenance_file = Path(os.environ["CLAIVE_PROVENANCE_FILE"])
record = runtime.build_provenance(Path(os.environ["CLAIVE_SOURCE_DIR"]))
provenance_file.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY
  chmod 644 -- "$provenance_target"
  echo "Wrote provenance: $provenance_target"
fi

for index in "${!sources[@]}"; do
  source_file=${sources[index]}
  target=${targets[index]}
  if project_launcher_link "$index" "$source_file" "$target"; then
    if "$dry_run"; then
      echo "Would migrate project launcher link with backup: $target"
    else
      ensure_backup_dir
      cp -a -- "$target" "$backup_dir/$(basename -- "$target")"
      launcher_stage=$(mktemp "$bin_dir/.claive.launcher.XXXXXX")
      install -m "${modes[index]}" -- "$source_file" "$launcher_stage"
      mv -T -- "$launcher_stage" "$target"
      echo "Migrated project launcher link: $target"
    fi
    continue
  fi
  if symlinked_target "$target" "${guards[index]}"; then
    echo "Already current (managed link): $target"
    continue
  fi
  if [[ -f $target ]] && cmp -s -- "$source_file" "$target" &&
     [[ $(stat -c '%a' -- "$target") == "${modes[index]}" ]]; then
    echo "Already current: $target"
    continue
  fi
  if "$dry_run"; then
    echo "Would install: $source_file -> $target (mode ${modes[index]})"
    continue
  fi
  if [[ -f $target ]]; then
    ensure_backup_dir
    backup_name=$(basename -- "$target")
    if [[ -n ${guards[index]} && $target == "${guards[index]}"/* ]]; then
      # Skill files: prefix the backup with the skills root and the path inside
      # it (SKILL.md keeps its historical <root>-<skill>.SKILL.md name), so the
      # same reference file backed up from codex, claude, and pi never collides.
      backup_name="$(basename -- "$(dirname -- "${guards[index]}")")-${target#"${guards[index]}"/}"
      backup_name=${backup_name//\//.}
    fi
    cp -p -- "$target" "$backup_dir/$backup_name"
  fi
  mkdir -p -- "$(dirname -- "$target")"
  install -m "${modes[index]}" -- "$source_file" "$target"
  echo "Installed: $target"
done

# Retire only the exact launcher previously installed by this project.
# Preserve unrelated files and symlinks at the old name.
legacy_launcher=$bin_dir/muse-worker
if [[ -f $legacy_launcher && ! -L $legacy_launcher ]] &&
   cmp -s -- "$legacy_launcher" <(cat <<'LEGACY'
#!/usr/bin/env bash
# Keep a Muse worker available for follow-ups with visible progress.
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
exec "$script_dir/codex-workers" open "$@"
LEGACY
); then
  if "$dry_run"; then
    echo "Would retire launcher: $legacy_launcher"
  else
    ensure_backup_dir
    cp -p -- "$legacy_launcher" "$backup_dir/muse-worker"
    rm -- "$legacy_launcher"
    echo "Retired launcher: $legacy_launcher"
  fi
fi

# Retire the pre-rename codex-* commands and codex_workers package installed by this
# project (identified by their references to it); preserve symlinks and unrelated files.
for legacy in codex-workers codex-subagent-worker codex-with-workers codex-orch; do
  legacy_path=$bin_dir/$legacy
  if [[ ! -f $legacy_path || -L $legacy_path ]] ||
     ! grep -q 'codex_workers\|codex-workers' -- "$legacy_path"; then
    continue
  fi
  if "$dry_run"; then
    echo "Would retire: $legacy_path"
  else
    ensure_backup_dir
    cp -p -- "$legacy_path" "$backup_dir/$legacy"
    rm -- "$legacy_path"
    echo "Retired: $legacy_path"
  fi
done
legacy_package=$bin_dir/codex_workers
if [[ -d $legacy_package && ! -L $legacy_package && -f $legacy_package/cli.py && -f $legacy_package/engine.py ]]; then
  if "$dry_run"; then
    echo "Would retire package: $legacy_package"
  else
    ensure_backup_dir
    cp -a -- "$legacy_package" "$backup_dir/codex_workers"
    rm -rf -- "$legacy_package"
    echo "Retired package: $legacy_package"
  fi
fi
[[ -z $backup_dir ]] || echo "Previous files saved in: $backup_dir"
echo 'Global AGENTS.md is managed separately; reference/global-AGENTS.md is a snapshot.'
