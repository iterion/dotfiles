{config, lib, pkgs, ...}: let
  homeDir = config.home.homeDirectory;
  workspaceRoot = "${homeDir}/Work";
  stateDir = "${homeDir}/.local/state/work-router";
  routerHome = "${stateDir}/router";
  routerConfig = {
    repo_roots = ["${homeDir}/Development"];
    repos.dotfiles = "${homeDir}/dotfiles";
    aliases = {
      frontend = "modeling-app";
      backend = "api";
      infrastructure = "infra";
    };
    repo_hints = {
      api = "Backend API, accounts, projects, billing, and persistence.";
      modeling-app = "Modeling application, editor, desktop app, and frontend.";
      engine = "Geometry and CAD engine.";
      infra = "Infrastructure configuration and Terraform. Cloud changes remain manual.";
      website = "Public website and marketing pages.";
      cli = "Zoo command-line application.";
      dotfiles = "Personal Nix, Home Manager, shell, Codex, and Rex configuration.";
    };
    workspace_root = workspaceRoot;
    state_dir = stateDir;
    router_home = routerHome;
    base_revision = "trunk()";
    worker_ratio = 65;
  };
  toml = pkgs.formats.toml {};
  work = pkgs.writeShellApplication {
    name = "work";
    runtimeInputs = [config.programs.jujutsu.package];
    text = ''
      exec ${lib.getExe pkgs.python3} ${./work-router/work.py} "$@"
    '';
  };
in {
  home.packages = [work];
  xdg.configFile."work-router/config.json".text = builtins.toJSON routerConfig;
  home.file = {
    ".codex/router.config.toml" = {
      source = toml.generate "codex-router-config" {
        projects.${routerHome}.trust_level = "trusted";
        sandbox_workspace_write.writable_roots = [workspaceRoot stateDir];
      };
      force = true;
    };
    ".agents/skills/route-work" = {
      source = ./codex/skills/route-work;
      recursive = true;
      force = true;
    };
    ".local/state/work-router/router/AGENTS.md".text = ''
      You are my work-routing agent. Use the route-work skill to select a local
      repository, prepare a useful handoff, and launch a separate Codex worker
      through the work command. Stay available here for the next task.

      This directory is the router's home, not a code checkout. Implementation
      belongs in the task workspace. Read the repository catalog with
      `work repos --json`, and inspect `work list --live --json` before deciding
      whether an existing task should be resumed.
    '';
  };
}
