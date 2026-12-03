{ lib }:
let
  policy = import ../../lib/network-policy.nix { inherit lib; };
in
{
  combined = policy {
    lockdown = false;
    mixedPort = 18080;
  };
  fakeip = policy {
    lockdown = false;
    fakeIP = true;
    mixedPort = 18080;
  };

}
