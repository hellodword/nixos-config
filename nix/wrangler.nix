{ pkgs }:
import ./tool-sandbox.nix { inherit pkgs; } {
  name = "wrangler";
  package = pkgs.wrangler;
  runtime = [ pkgs.nodejs ];
  network = true;
  project = false;
  roCwdMarkers = [
    "wrangler.json"
    "wrangler.jsonc"
    "wrangler.toml"
  ];
  roCwdWritableSubdirs = [ ".wrangler" ];
  rwPaths = [
    {
      source = "$PROJECT/.wrangler";
      target = "$HOME/.config/.wrangler";
      create = true;
    }
  ];
  extraEnvironment = {
    WRANGLER_SEND_METRICS = "false";
    WRANGLER_LOG_PATH = "$LOGS";
    WRANGLER_CACHE_DIR = "$CACHE";
    MINIFLARE_CACHE_DIR = "$CACHE/miniflare";
  };
}
