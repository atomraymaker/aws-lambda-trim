{
  description = "Development environment for aws-lambda-trim";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "aarch64-darwin" "x86_64-darwin" ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in {
      devShells = forAllSystems (system:
        let
          pkgs = import nixpkgs { inherit system; };
          python = pkgs.python312.withPackages (ps: [
            ps.packaging
            ps.pip
            ps.pytest
            ps.build
            ps.twine
          ]);
        in {
          default = pkgs.mkShell {
            packages = [ python ];
          };
        });
    };
}
