let
  contract = builtins.fromJSON (builtins.readFile ../scripts/network/mullvad_contract.json);
  inherit (contract) peer;
  baseInput = [
    ''iifname "lo" accept''
    "meta nfproto ipv4 udp sport 67 udp dport 68 accept"
    "ip6 saddr fe80::/10 ip6 daddr fe80::/10 udp sport 547 udp dport 546 accept"
    "ip6 hoplimit 255 icmpv6 type { nd-router-advert, nd-neighbor-solicit, nd-neighbor-advert, nd-redirect } accept"
    "ip6 saddr { ::, fe80::/10 } icmpv6 type { mld-listener-query, mld-listener-report, mld-listener-done, mld2-listener-report } accept"
  ];
  baseOutput = [
    ''oifname "lo" accept''
    "meta nfproto ipv4 udp sport 68 udp dport 67 accept"
    "ip6 saddr fe80::/10 ip6 daddr { fe80::/10, ff02::1:2, ff05::1:3 } udp sport 546 udp dport 547 accept"
    "ip6 hoplimit 255 icmpv6 type { nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert } accept"
    "ip6 saddr { ::, fe80::/10 } icmpv6 type { mld-listener-query, mld-listener-report, mld-listener-done, mld2-listener-report } accept"
  ];
  formatChain =
    indent: policy: name: rules:
    let
      body = builtins.concatStringsSep "" (map (r: "\n${indent}  ${r}") rules);
    in
    "${indent}chain ${name} {\n${indent}  type filter hook ${name} priority 5; policy ${policy};${body}\n${indent}}";
  formatTable =
    policy: input: output: forward:
    let
      chains = builtins.concatStringsSep "\n" [
        (formatChain "  " policy "input" input)
        (formatChain "  " policy "output" output)
        (formatChain "  " policy "forward" forward)
      ];
    in
    "table inet site_boot_veto\ndelete table inet site_boot_veto\ntable inet site_boot_veto {\n${chains}\n}\n";
in
contract
// {
  bootVetoRulesets =
    {
      tailscale ? false,
      tailscaleInterface ? "tailscale0",
    }:
    let
      tsIf = builtins.toJSON tailscaleInterface;
      tunnel = builtins.toJSON contract.interface;
      lockInput =
        baseInput
        ++ [
          "meta mark & 0xff0000 == 0x80000 accept"
          "meta mark { ${contract.mark}, 0x6c6f636c } accept"
          "ct mark ${contract.ctMark} accept"
          "iifname ${tunnel} ip saddr ${peer.gatewayIPv4} ip daddr ${peer.clientIPv4} icmp type echo-reply accept"
          "iifname ${tunnel} ip6 saddr ${peer.gatewayIPv6} ip6 daddr ${peer.clientIPv6} icmpv6 type echo-reply accept"
        ]
        ++ (
          if tailscale then
            [
              "iifname ${tsIf} ip saddr 100.64.0.0/10 accept"
              "iifname ${tsIf} ip6 saddr fd7a:115c:a1e0::/48 accept"
            ]
          else
            [ ]
        );
      lockOutput =
        baseOutput
        ++ [
          "meta mark & 0xff0000 == 0x80000 accept"
          "meta mark { ${contract.mark}, 0x6c6f636c } accept"
          "ct state established,related ct mark ${contract.ctMark} accept"
          "oifname ${tunnel} ip saddr ${peer.clientIPv4} ip daddr ${peer.gatewayIPv4} icmp type echo-request accept"
          "oifname ${tunnel} ip6 saddr ${peer.clientIPv6} ip6 daddr ${peer.gatewayIPv6} icmpv6 type echo-request accept"
        ]
        ++ (
          if tailscale then
            [
              "oifname ${tsIf} ip daddr 100.64.0.0/10 accept"
              "oifname ${tsIf} ip6 daddr fd7a:115c:a1e0::/48 accept"
            ]
          else
            [ ]
        );
      lockForward = [
        "ip6 hoplimit 255 icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert } icmpv6 code 0 accept"
        "ct mark ${contract.ctMark} accept"
      ];
    in
    {
      closedChains =
        builtins.concatStringsSep "\n" [
          (formatChain "" "drop" "input" baseInput)
          (formatChain "" "drop" "output" baseOutput)
          (formatChain "" "drop" "forward" [ ])
        ]
        + "\n";
      closed = formatTable "drop" baseInput baseOutput [ ];
      lock = formatTable "drop" lockInput lockOutput lockForward;
      protect = formatTable "accept" [ ] [ ] [ ];
    };
}
