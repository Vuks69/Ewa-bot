{
  description = "Ewa-bot: native Nix build of the photoepilepsy-scanning Discord bot + NixOS deployment module.";

  inputs = {
    # Roll with the rest of the fleet. nixos-config pins nixpkgs to nixos-26.05 but
    # pulls nixpkgs-unstable as an override; importing nixpkgs-unstable here keeps
    # the Python interpreter (3.14) and package set in lockstep with that override.
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    inputs:
    let
      nixpkgs = inputs.nixpkgs;
      lib = nixpkgs.lib;
      version = "0.1.0";
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems =
        f:
        nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      commit =
        if
          (builtins.hasAttr "self" inputs) && inputs.self != null && (builtins.hasAttr "rev" inputs.self)
        then
          inputs.self.rev
        else
          "dev";

      # First-party ewa-bot source only. The native build resolves dependencies
      # from the nixpkgs Python package set (not from uv.lock), so the git/venv/lock
      # noise is excluded from the build. See AGENTS.md "Tooling & setup".
      ewaSrc =
        let
          repo = ./.;
        in
        lib.fileset.toSource {
          root = repo;
          fileset = lib.fileset.unions [
            (lib.fileset.fromSource (repo + "/pyproject.toml"))
            (lib.fileset.fromSource (repo + "/README.md"))
            (lib.fileset.fromSource (repo + "/ewa_bot"))
          ];
        };

      # epilepsy-warning is not on PyPI; it is installed from a pinned GitHub commit
      # (pyproject's [tool.uv.sources] rev). Package it natively so the app can depend
      # on it like any other module. Regenerate the hash with the vendorHash trick.
      epilepsyWarning =
        pkgs:
        let
          ps = pkgs.python314Packages;
          epwSrc = pkgs.fetchgit {
            url = "https://github.com/Vuks69/epilepsy-warning";
            rev = "61ac7c109e5b8558a88b9dee168fbe8c08190ebf";
            # Regenerate after changing the rev: set to lib.fakeHash, nix build, copy the
            # value the build reports. A wrong hash fails the build instead of fetching.
            sha256 = "sha256-mJs/xLjgLApxHCKnS/DPgKPE694u1FekQWhFt2/5jUo=";
          };
        in
        ps.buildPythonPackage {
          pname = "epilepsy-warning";
          version = "0.3.0";
          inherit epwSrc;
          src = epwSrc;
          # epilepsy-warning ships its own pyproject (hatchling) with no build-system
          # declared in the attrs; pyproject=true lets nixpkgs read the format from it,
          # and build-system pins the backend so it is available during the wheel build.
          pyproject = true;
          build-system =
            with ps;
            [ hatchling ];
          dependencies =
            with ps;
            [
              imageio
              imageio-ffmpeg
              numpy
              pillow
            ];
          pythonImportsCheck = [ "epilepsy_warning" ];
          meta = {
            description = "Standards-explicit detection of flashing and saturated-red content in GIFs and videos";
            inherit version;
          };
        };

      # The bot as a single installable Python application (the `ewa` entry point).
      ewaBot =
        pkgs:
        let
          ps = pkgs.python314Packages;
        in
        ps.buildPythonApplication {
          pname = "ewa-bot";
          version = "${version}+${commit}";
          inherit ewaSrc;
          src = ewaSrc;
          # ewa-bot declares no [build-system]; setuptools builds the app in place.
          pyproject = true;
          build-system =
            with ps;
            [ setuptools ];
          dependencies =
            with ps;
            [
              discordpy
              aiohttp
              (epilepsyWarning pkgs)
            ];
          # The app runs its own asyncio loop; some tests hit the network/golden media,
          # so skip doCheck. pythonImportsCheck still proves the entry import chain.
          doCheck = false;
          pythonImportsCheck = [ "ewa_bot" ];
          meta = {
            description = "Minimalistic Discord bot that scans messages for photoepilepsy-triggering media using epilepsy-warning";
            inherit version;
            # The console-script entry point (see pyproject.toml `[project.scripts]`), so
            # `lib.getExe ewa` in the systemd unit resolves without the deprecated
            # "does not have meta.mainProgram" evaluation warning.
            mainProgram = "ewa";
          };
        };

      # Native NixOS deployment: a systemd service for the very same derivation as
      # packages.default. DISCORD_TOKEN is read from a root-owned EnvironmentFile
      # (never into the store), DATA_DIR lives in a persistent StateDirectory so it
      # survives rebuilds, and telemetry is opt-in. Mirrors pen-bot's module.
      ewaBotModule =
        {
          config,
          pkgs,
          lib,
          ...
        }:
        let
          cfg = config.services."ewa-bot";
          ewa = ewaBot pkgs;
        in
        {
          options.services."ewa-bot" = {
            enable = lib.mkEnableOption "Ewa Bot photoepilepsy-scanning Discord service";

            botTokenFile = lib.mkOption {
              type = lib.types.str;
              default = "";
              description = ''
                Absolute path to a root-owned file containing the Discord bot token in
                systemd `EnvironmentFile` format (a single line `DISCORD_TOKEN=<token>`).
                systemd reads it as root at activation time; the token never enters the
                world-readable Nix store. Required when the service is enabled.
              '';
              example = "/etc/secrets/ewa-bot/token-env";
            };

            guildID = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = ''
                Optional guild ID to sync slash commands to (instant) instead of
                registering globally (slow to propagate). Leave null for global.
              '';
            };

            telemetry = lib.mkOption {
              type = lib.types.bool;
              default = false;
              description = "Enable telemetry (append-only JSONL logs under DATA_DIR).";
            };
          };

          config =
            let
              # GUILD_ID is only meaningful when set: sync to one guild instead of global.
              guildOpts =
                if cfg.guildID == null then [ ] else [ "GUILD_ID=${cfg.guildID}" ];
            in
            {
              systemd.services."ewa-bot" = lib.mkIf cfg.enable (
                lib.mkAssert (cfg.botTokenFile != "") ''
                  services."ewa-bot".botTokenFile is required when the service is
                  enabled. Point it at a root-owned file containing the Discord bot token
                  in `EnvironmentFile` format (a single line `DISCORD_TOKEN=<token>`).
                ''
                {
                  description = "Ewa Bot photoepilepsy-scanning Discord service";

                  wants = [ "network-online.target" ];
                  after = [
                    "network-online.target"
                    "local-fs.target"
                  ];
                  wantedBy = [ "multi-user.target" ];

                  serviceConfig = {
                    ExecStart = lib.getExe ewa;

                    Environment = [
                      # Persisted config JSON + telemetry JSONL live here, in the
                      # DynamicUser's writable StateDirectory, surviving rebuilds.
                      "DATA_DIR=/var/lib/ewa-bot"
                      "TELEMETRY_ENABLED=${if cfg.telemetry then "true" else "false"}"
                    ]
                    ++ guildOpts;

                    # The bot reads DISCORD_TOKEN at runtime. systemd reads the file as
                    # root at activation, so the token never enters the store: pass the
                    # path, never the file contents.
                    EnvironmentFile = lib.optionals (cfg.botTokenFile != "") [ cfg.botTokenFile ];

                    DynamicUser = true;
                    StateDirectory = "ewa-bot";
                    StateDirectoryMode = "0750";

                    Restart = "on-failure";
                    RestartSec = "5s";

                    # Sandboxing. DynamicUser already confines the service to an ephemeral,
                    # unprivileged namespace; these flags tighten it. Mirror pen-bot's set.
                    PrivateTmp = true;
                    ProtectSystem = "strict";
                    ProtectHome = true;
                    NoNewPrivileges = true;
                    ProtectKernelModules = true;
                    ProtectKernelTunables = true;
                    ProtectKernelLogs = true;
                    ProtectControlGroups = true;
                    ProtectClock = true;
                    ProtectHostname = true;
                    ProtectProc = "invisible";
                    ProcSubset = "pid";
                    RestrictNamespaces = true;
                    RestrictRealtime = true;
                    RestrictSUIDSGID = true;
                    LockPersonality = true;
                    MemoryDenyWriteExecute = true;
                    # discord.py is a network client (gateway + CDN over IPv4/IPv6); keep
                    # only the sockets a client needs plus the local sockets used.
                    RestrictAddressFamilies = [
                      "AF_INET"
                      "AF_INET6"
                      "AF_UNIX"
                      "AF_NETLINK"
                    ];
                    SystemCallArchitectures = "native";
                    CapabilityBoundingSet = "";
                  };
                }
              );
            };
        };
    in
    {
      devShells =
        forAllSystems
        (
          pkgs:
          {
            default = pkgs.mkShell {
              # Local runs resolve deps from uv.lock (see AGENTS.md "Tooling & setup"),
              # so this dev shell carries the same interpreter and toolchain as production.
              packages =
                with pkgs;
                [
                  python314
                  uv
                  just
                  ruff
                  mypy
                  nixfmt
                ];
            };
          }
        );

      packages =
        forAllSystems
        (
          pkgs:
          {
            default = ewaBot pkgs;
            epilepsy-warning = epilepsyWarning pkgs;
          }
        );

      nixosModules = {
        default = ewaBotModule;
      };
    };
}
