# Bash completion for ai-checker make targets.
# Requires AI_CHECKER_DIR (set by install-completion.sh).

_ai_fixlist_candidates() {
    # $1 = project name (may be empty for all projects)
    (cd "${AI_CHECKER_DIR:-.}" 2>/dev/null && \
     PYTHONPATH=src uv run --quiet src/fixlist_candidates.py "$1" 2>/dev/null) || true
}

_ngutils_make() {
    local cur="${COMP_WORDS[COMP_CWORD]}"

    # Если Bash разбил слово по '=' (зависит от COMP_WORDBREAKS), склеиваем KEY=VAL
    if [[ "$cur" == "=" && $COMP_CWORD -ge 1 ]]; then
        cur="${COMP_WORDS[COMP_CWORD-1]}="
    elif [[ $COMP_CWORD -ge 2 && "${COMP_WORDS[COMP_CWORD-1]}" == "=" ]]; then
        cur="${COMP_WORDS[COMP_CWORD-2]}=${cur}"
    fi

    # 1. Подстановка значений для уже набранного KNOB=...
    case "$cur" in
        FIXLIST=*)
            local project="" w
            for w in "${COMP_WORDS[@]}"; do
                case "$w" in
                    ai-fix-propose-*) project="${w#ai-fix-propose-}" ;;
                    ai-fix-commit-*)  project="${w#ai-fix-commit-}"  ;;
                    ai-fix-*)          project="${w#ai-fix-}"          ;;
                esac
            done
            local keys val="${cur#FIXLIST=}"
            keys=$(_ai_fixlist_candidates "$project")
            COMPREPLY=($(compgen -W "$keys" -- "$val"))
            return
            ;;
        MODULE=*)
            local out rc val="${cur#MODULE=}"
            out=$(cd "${AI_CHECKER_DIR:-.}" 2>/dev/null && \
                  PYTHONPATH=src uv run --quiet scripts/completion.py modules 2>&1)
            rc=$?
            if (( rc != 0 )); then
                printf '\n%s\n' "$out" >&2
                COMPREPLY=()
                return 1
            fi
            COMPREPLY=($(compgen -W "$out" -- "$val"))
            return
            ;;
        ENGINE=*)
            COMPREPLY=($(compgen -W "chunk ast_libclang" -- "${cur#ENGINE=}"))
            return
            ;;
        FORCE=*|DRY_RUN=*|REFRESH=*|ENABLED=*|VERBOSE=*)
            COMPREPLY=($(compgen -W "1 0 true false" -- "${cur#*=}"))
            return
            ;;
        DOXYLANG=*)
            COMPREPLY=($(compgen -W "ru en" -- "${cur#DOXYLANG=}"))
            return
            ;;
        *=*)
            COMPREPLY=()
            return
            ;;
    esac

    # 2. Если слева уже введена цель — показываем только её неиспользованные кнобы
    local target="" w i
    local -A used_knobs=()
    for (( i = 1; i < COMP_CWORD; i++ )); do
        w="${COMP_WORDS[i]}"
        [[ -z "$w" ]] && continue
        if [[ "$w" == *=* ]]; then
            used_knobs["${w%%=*}="]=1
        elif [[ "$w" == "=" && $i -ge 1 ]]; then
            used_knobs["${COMP_WORDS[i-1]}="]=1
        elif [[ "$w" != -* && -z "$target" ]]; then
            target="$w"
        fi
    done

    if [[ -n "$target" ]]; then
        local knobs filtered="" k
        knobs=$(cd "${AI_CHECKER_DIR:-.}" 2>/dev/null && \
                PYTHONPATH=src uv run --quiet scripts/completion.py knobs "$target" 2>/dev/null)
        for k in $knobs; do
            [[ -z "${used_knobs[$k]+_}" ]] && filtered+=" $k"
        done
        compopt -o nospace 2>/dev/null || true
        COMPREPLY=($(compgen -W "$filtered" -- "$cur"))
        return
    fi

    # 3. Цель ещё не выбрана — показываем список целей ai-checker
    local targets
    targets=$(cd "${AI_CHECKER_DIR:-.}" 2>/dev/null && \
              make -f ai-checker.mk _ai_targets 2>/dev/null)
    COMPREPLY=($(compgen -W "$targets" -- "$cur"))
}

complete -F _ngutils_make make
