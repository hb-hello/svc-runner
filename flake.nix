{
  description = "svc-runner: start/stop named commands as transient systemd user units";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (s: f nixpkgs.legacyPackages.${s});
    in
    {
      packages = forAll (pkgs: rec {
        svc-runner = pkgs.python3Packages.buildPythonApplication {
          pname = "svc-runner";
          version = "0.1.0";
          pyproject = true;
          src = ./.;
          build-system = [ pkgs.python3Packages.setuptools ];
          meta = {
            description = "Start/stop named commands as transient systemd user units";
            license = pkgs.lib.licenses.mit;
            mainProgram = "svc";
            platforms = pkgs.lib.platforms.linux;
          };
        };
        default = svc-runner;
      });
    };
}
