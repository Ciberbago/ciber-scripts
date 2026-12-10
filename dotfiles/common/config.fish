if status is-interactive
    # Commands to run in interactive sessions can go here
    echo ""
    fastfetch --config paleofetch.jsonc --logo arch2
    set fish_greeting ""
end

[ -s "$HOME/.jabba/jabba.fish" ]; and source "$HOME/.jabba/jabba.fish"