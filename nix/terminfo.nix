{ pkgs }:
pkgs.runCommand "sandbox-terminfo"
  {
    allowedReferences = [ ];
    databases = map (terminal: terminal.terminfo) (
      with pkgs;
      [
        alacritty
        contour
        foot
        ghostty
        kitty
        rio
        rxvt-unicode-unwrapped
        st
        wezterm
      ]
    );
  }
  ''
    mkdir -p "$out/share/terminfo"
    for database in $databases; do
      cp -rL --no-preserve=mode "$database/share/terminfo/." "$out/share/terminfo/"
    done
  ''
