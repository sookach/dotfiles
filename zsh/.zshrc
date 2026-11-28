export PATH="/opt/homebrew/opt/llvm/bin:/opt/homebrew/bin:$HOME/.cargo/bin:$PATH"
export LDFLAGS="-L/opt/homebrew/opt/llvm/lib/c++ -L/opt/homebrew/opt/llvm/lib/unwind -lunwind"

typeset -i HISTSIZE=16384
typeset -i SAVEHIST=16384
typeset HISTFILE="$HOME/.config/zsh/.zsh_history"
mkdir -p $(dirname "$HISTFILE")

setopt HIST_FCNTL_LOCK
setopt HIST_IGNORE_DUPS
setopt HIST_IGNORE_SPACE
setopt SHARE_HISTORY

unsetopt APPEND_HISTORY
unsetopt EXTENDED_HISTORY
unsetopt HIST_EXPIRE_DUPS_FIRST
unsetopt HIST_FIND_NO_DUPS
unsetopt HIST_IGNORE_ALL_DUPS
unsetopt HIST_SAVE_NO_DUPS

[ -f ~/.zshenv.local ] && source ~/.zshenv.local

# Install zinit
typeset ZINIT_HOME="$HOME/.local/share/zinit/zinit.git"
[ ! -d $ZINIT_HOME ] && mkdir -p "$(dirname $ZINIT_HOME)"
[ ! -d $ZINIT_HOME/.git ] && git clone https://github.com/zdharma-continuum/zinit.git "$ZINIT_HOME"
source "$ZINIT_HOME/zinit.zsh"

zinit light zsh-users/zsh-completions
zinit light Aloxaf/fzf-tab
zinit light zdharma-continuum/fast-syntax-highlighting

autoload -Uz compinit
compinit
zinit cdreplay -q
[[ "${FAST_THEME_NAME:-}" != 'cracked' && -f ~/.config/fsh/cracked.ini ]] && fast-theme -q XDG:cracked

alias vi=nvim
alias vim=nvim
alias view=nvim --

alias ls='lsd'
alias la='ls -A'
alias ll='ls -l'
alias lla='ls -lA'
alias llt='ls -l --tree'
alias lt='ls --tree'

alias zj=zellij
function zj-rt { zj ac rename-tab "$@" }

alias drwn='sudo darwin-rebuild switch --flake ~/src/nix-darwin'

function skull { printf '\u2620' }

function yy() {
  local tmp="$(mktemp -t "yazi-cwd.XXXXX")"
  yazi "$@" --cwd-file="$tmp"
  if cwd="$(<"$tmp")" && [ -n "$cwd" ] && [ "$cwd" != "$PWD" ]; then
    builtin cd -- "$cwd"
  fi
  rm -f -- "$tmp"
}

# fzf: cracked greys. Base scheme 16 makes any element not listed here follow
# the terminal palette instead of fzf's fixed 256-color defaults.
() {
  local -a c=(
    16 'fg:-1' 'bg:-1'
    'hl:#ffffff:bold:underline' 'fg+:#ffffff:bold' 'bg+:#2a2a2a' 'hl+:#ffffff:bold:underline'
    'gutter:#1a1a1a' 'query:#ffffff:regular' 'disabled:#808080' 'info:#585858'
    'border:#2a2a2a' 'separator:#2a2a2a' 'scrollbar:#585858' 'label:#808080'
    'prompt:#e0e0e0:bold' 'pointer:#ffffff:bold' 'marker:#ffffff:bold' 'spinner:#b8b8b8'
    'header:#808080'
  )
  local opt="--colors=${(j:,:)c}"
  [[ ${FZF_DEFAULT_OPTS-} == *"$opt"* ]] || export FZF_DEFAULT_OPTS="${FZF_DEFAUlT_OPTS:+$FZF_DEFAULT_OPTS }$opt"
}

# fzf-tab ignores FZF_DEFAULT_OPTS unless asked to use it.
zstyle ':fzf-tab:*' use-fzf-default-opts yes

(( $+commands[fzf] )) && source <(fzf --zsh)

function swin() {
  aerospace list-windows --all | fzf | cut -d '|' -f1 | xargs aerospace focus --window-id
}


function hwin() {
  hyprspace list-windows --all | fzf | cut -d '|' -f1 | xargs hyprspace focus --window-id
}

function vnote() {
  vi `notes_dir`
}

eval "$(atuin init zsh)"
eval "$(zoxide init zsh)"

typeset -gi _prompt_newline=0
_crack_precmd_newline() {
  (( _prompt_newline )) && print ''
  _prompt_newline=1
}
autoload -Uz add-zsh-hook
add-zsh-hook precmd _crack_precmd_newline
alias clear='_prompt_newline=0; command clear'

PROMPT=$'%B%F{#ffffff}%~%f%b %(?.%B%F{#444444}\uf0e7.%B%F{#444444}\u2716)%f%b '
